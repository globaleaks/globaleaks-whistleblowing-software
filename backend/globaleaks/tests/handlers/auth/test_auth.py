import sqlite3
import threading

from unittest import mock

from twisted.internet.defer import CancelledError, inlineCallbacks

from globaleaks import models
from globaleaks.handlers import auth
from globaleaks.settings import Settings
from globaleaks.handlers.base import BaseHandler
from globaleaks.handlers.user import UserInstance
from globaleaks.models.config import ConfigFactory
from globaleaks.handlers.whistleblower.wbtip import WBTipInstance
from globaleaks.orm import transact
from globaleaks.rest import errors
from globaleaks.sessions import Sessions
from globaleaks.state import State
from globaleaks.tests import helpers
from globaleaks.utils.crypto import GCE
from globaleaks.utils.utility import deferred_sleep


@transact
def count_audit_entries(session, type):
    return session.query(models.AuditLog).filter(models.AuditLog.type == type).count()


@transact
def add_profile_role(session, username, role):
    user = session.query(models.User).filter(models.User.tid == 1, models.User.username == username).one()
    session.add(models.UserProfileRole({'profile_id': user.profile_id, 'role': role}))


@transact
def get_idp_id(session, username):
    return session.query(models.User).filter(models.User.tid == 1, models.User.username == username).one().idp_id


@transact
def set_idp_id(session, username, idp_id, enabled=True):
    user = session.query(models.User).filter(models.User.tid == 1, models.User.username == username).one()
    user.idp_id = idp_id
    user.enabled = enabled


@transact
def set_config_variable(session, var_name, value):
    ConfigFactory(session, 1).set_val(var_name, value)


@transact
def get_user_desc(session, username):
    user = session.query(models.User).filter(models.User.tid == 1, models.User.username == username).one()

    return {
        'id': user.id,
        'hash': user.hash,
        'role': user.role,
        'idp_id': user.idp_id,
        'mail_address': user.mail_address,
        'password_change_needed': user.password_change_needed
    }


@transact
def set_two_factor_secret(session, username, secret):
    session.query(models.User).filter(models.User.tid == 1,
                                      models.User.username == username).one().two_factor_secret = secret


@transact
def count_tenant_audit_entries(session, tid, type):
    return session.query(models.AuditLog).filter(models.AuditLog.tid == tid, models.AuditLog.type == type).count()


class TestAuthTypeHandler(helpers.TestHandlerWithPopulatedDB):
    _handler = auth.AuthTypeHandler

    # since all logins happen in the same way,
    # the following tests are performed on the recipient user.

    @inlineCallbacks
    def test_whistleblower_request(self):
        handler = self.request({
            'username': '',
        })

        response = yield handler.post()
        self.assertTrue('type' in response)
        self.assertEqual(response['type'], 'key')
        self.assertTrue('salt' in response)
        self.assertEqual(response['salt'], helpers.VALID_SALT)

    @inlineCallbacks
    def test_receiver_request(self):
        handler = self.request({
            'username': 'receiver1',
        })

        response = yield handler.post()
        self.assertTrue('type' in response)
        self.assertEqual(response['type'], 'key')
        self.assertTrue('salt' in response)
        self.assertEqual(response['salt'], helpers.VALID_SALT)


    def test_malformed_request(self):
        for body in [{}, {'username': 1}, ['receiver1']]:
            handler = self.request(body)
            self.assertRaises(errors.InputValidationError, handler.post)

class TestAuthTypeHandlerWithServersideHashing(helpers.TestHandlerWithPopulatedDB):
    _handler = auth.AuthTypeHandler
    clientside_hashing = False

    # since all logins for roles admin, receiver and custodian happen
    # in the same way, the following tests are performed on the recipient user.

    @inlineCallbacks
    def test_whistleblower_request(self):
        handler = self.request({
            'username': '',
        })

        response = yield handler.post()
        self.assertTrue('type' in response)
        self.assertEqual(response['type'], 'key')
        self.assertTrue('salt' in response)
        self.assertEqual(response['salt'], helpers.VALID_SALT)

    @inlineCallbacks
    def test_receiver_request(self):
        handler = self.request({
            'username': 'receiver1',
        })

        response = yield handler.post()
        self.assertTrue('type' in response)
        self.assertEqual(response['type'], 'password')


@transact
def user_bound_to(session, idp_id):
    user = session.query(models.User).filter(models.User.tid == 1, models.User.idp_id == idp_id).one_or_none()
    if user is None:
        return None

    return {'username': user.username, 'name': user.name, 'mail_address': user.mail_address,
            'role': user.role, 'hash': user.hash}


class TestAuthentication(helpers.TestHandlerWithPopulatedDB):
    _handler = auth.AuthenticationHandler

    # since all logins for roles admin, receiver and custodian happen
    # in the same way, the following tests are performed on the admin user.

    @inlineCallbacks
    def test_successful_login(self):
        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': '',
        })
        response = yield handler.post()
        self.assertTrue('id' in response)

    @transact
    def replace_escrow_copy(self, session, username):
        user = session.query(models.User).filter(models.User.tid == 1, models.User.username == username).one()
        user.crypto_escrow_prv_key = GCE.asymmetric_encrypt_b64(user.crypto_pub_key, helpers.GCE_orig_generate_keypair()[0])

    @inlineCallbacks
    def test_login_verifies_the_escrow_key(self):
        request = {'username': 'admin', 'password': helpers.VALID_KEY, 'authcode': ''}

        response = yield self.request(request).post()
        self.assertTrue(Sessions.get(response['id']).ek)

        # A copy not matching the escrow public key does not grant the escrow access
        yield self.replace_escrow_copy('admin')
        response = yield self.request(request).post()
        self.assertFalse(Sessions.get(response['id']).ek)

    @inlineCallbacks
    def test_successful_multitenant_login_switch(self):
        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        })

        response = yield handler.post()

        auth_switch_handler = self.request({},
                                           headers={'x-session': response['id']},
                                           handler_cls=auth.TenantAuthSwitchHandler)

        response = yield auth_switch_handler.get(2)
        self.assertTrue('redirect' in response)

    @inlineCallbacks
    def switch_tenant(self):
        """
        Login on the root tenant and open a session on the tenant 2

        :return: A tuple (id of the session on the root tenant, id of the session on the tenant 2)
        """
        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        })

        parent_id = (yield handler.post())['id']

        handler = self.request({}, headers={'x-session': parent_id}, handler_cls=auth.TenantAuthSwitchHandler)
        child_id = (yield handler.get(2))['redirect'].split('token=')[1]

        self.assertEqual(Sessions.get(child_id).tid, 2)

        return parent_id, child_id

    @inlineCallbacks
    def test_switched_session_ends_with_its_parent(self):
        # Logout or revocation of the session on the root tenant
        for end in (lambda parent_id: Sessions.__delitem__(Sessions.get(parent_id).id),
                    lambda parent_id: Sessions.revoke(1, Sessions.get(parent_id).user_id)):
            parent_id, child_id = yield self.switch_tenant()
            end(parent_id)
            self.assertIsNone(Sessions.get(parent_id))
            self.assertIsNone(Sessions.get(child_id))

        # Also after the login with the token of the redirect, regenerating the session
        parent_id, child_id = yield self.switch_tenant()
        child = Sessions.regenerate(Sessions.get(child_id))
        self.assertIsNone(Sessions.get(child_id))
        self.assertIsNotNone(Sessions.get(child.id))
        del Sessions[Sessions.get(parent_id).id]
        self.assertIsNone(Sessions.get(child.id))

        # A session is not opened, nor regenerated, from a session ended
        # meanwhile (e.g. revoked by another thread): it would not end with it
        parent_id, child_id = yield self.switch_tenant()
        child = Sessions.get(child_id)
        parent = Sessions.get(parent_id)
        dict.__delitem__(Sessions, parent.id)
        self.assertRaises(errors.InvalidAuthentication, Sessions.regenerate, child)
        self.assertRaises(errors.InvalidAuthentication, Sessions.new, 2, parent.user_id, 1, 'admin', 'admin', parent=parent.id)

        # The end of the session on the tenant 2 leaves the other
        parent_id, child_id = yield self.switch_tenant()
        del Sessions[Sessions.get(child_id).id]
        self.assertIsNotNone(Sessions.get(parent_id))

    @inlineCallbacks
    def test_failed_confirmations_end_the_parent_session(self):
        """
        The failed confirmations exhausting the budget of a session opened on
        another tenant end the session it has been opened from, which would
        open new sessions with a new budget
        """
        parent_id, child_id = yield self.switch_tenant()

        handler = self.request({}, tid=2, headers={'x-session': child_id, 'x-confirmation': b'MDAwMDAw'},
                               handler_cls=auth.SessionHandler)

        for _ in range(5):
            try:
                yield BaseHandler.real_check_confirmation(handler)
            except (errors.InvalidAuthentication, errors.InvalidTwoFactorAuthCode):
                pass
            else:
                self.fail('The confirmation is not refused')

        self.assertIsNone(Sessions.get(child_id))
        self.assertIsNone(Sessions.get(parent_id))

    @inlineCallbacks
    def test_failed_confirmations_are_counted_across_the_sessions_opened_again(self):
        """
        The budget of the failed confirmations is not renewed by opening again
        the session on the other tenant
        """
        parent_id, child_id = yield self.switch_tenant()

        for failures in [4, 1]:
            handler = self.request({}, tid=2, headers={'x-session': child_id, 'x-confirmation': b'MDAwMDAw'},
                                   handler_cls=auth.SessionHandler)

            for _ in range(failures):
                try:
                    yield BaseHandler.real_check_confirmation(handler)
                except (errors.InvalidAuthentication, errors.InvalidTwoFactorAuthCode):
                    pass

            handler = self.request({}, headers={'x-session': parent_id}, handler_cls=auth.TenantAuthSwitchHandler)
            if Sessions.get(parent_id) is not None:
                child_id = (yield handler.get(2))['redirect'].split('token=')[1]

        self.assertIsNone(Sessions.get(parent_id))

    @inlineCallbacks
    def test_login_reads_the_user_committed_meanwhile(self):
        # A user disabled while its login is running (its sessions revoked
        # before the commit) is not given a session read before it
        db_write_lock = auth.db_write_lock

        def disable_meanwhile(session):
            conn = sqlite3.connect(Settings.db_file_path)
            try:
                conn.execute("UPDATE user SET enabled = 0 WHERE username = 'admin' AND tid = 1")
                conn.commit()
            finally:
                conn.close()

            self.patch(auth, 'db_write_lock', db_write_lock)
            db_write_lock(session)

        self.patch(auth, 'db_write_lock', disable_meanwhile)

        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        })
        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_switch_to_the_root_tenant_refused(self):
        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        })

        parent_id = (yield handler.post())['id']

        handler = self.request({}, headers={'x-session': parent_id}, handler_cls=auth.TenantAuthSwitchHandler)
        yield self.assertFailure(handler.get(1), errors.InvalidAuthentication)
        self.assertIsNotNone(Sessions.get(parent_id))

    @inlineCallbacks
    def test_switch_refused_if_the_session_ends_meanwhile(self):
        """
        A session ending while the tenant to switch to is loaded does not
        open a session that would not end with it
        """
        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        })

        parent_id = (yield handler.post())['id']
        sessions = len(Sessions)

        def refresh_tenant_cache(tid=None):
            del Sessions[Sessions.get(parent_id).id]
            return refresh(tid)

        refresh = auth.refresh_tenant_cache
        self.patch(auth, 'refresh_tenant_cache', refresh_tenant_cache)
        self.patch(State.tenants[2].cache, 'uuid', '')

        handler = self.request({}, headers={'x-session': parent_id}, handler_cls=auth.TenantAuthSwitchHandler)
        yield self.assertFailure(handler.get(2), errors.InvalidAuthentication)
        self.assertEqual(len(Sessions), sessions - 1)

    @inlineCallbacks
    def test_switched_session_keeps_its_parent_alive(self):
        parent_id, child_id = yield self.switch_tenant()

        # The activity of the session on the tenant 2 keeps alive the session
        # it has been opened from
        for _ in range(3):
            self.test_reactor.advance(Sessions.timeout - 1)
            Sessions.reset_timeout(Sessions.get(child_id))

        self.assertIsNotNone(Sessions.get(parent_id))
        self.assertIsNotNone(Sessions.get(child_id))

        # Both expire once inactive
        self.test_reactor.advance(Sessions.timeout + 1)
        self.assertIsNone(Sessions.get(parent_id))
        self.assertIsNone(Sessions.get(child_id))

        # The expiration of the session on the root tenant ends the other
        parent_id, child_id = yield self.switch_tenant()
        Sessions.reset_timeout(Sessions.get(parent_id))
        self.test_reactor.advance(Sessions.timeout - 1)
        Sessions.get(child_id).expireCall.reset(Sessions.timeout)
        self.test_reactor.advance(2)
        self.assertIsNone(Sessions.get(parent_id))
        self.assertIsNone(Sessions.get(child_id))

    @inlineCallbacks
    def test_the_switch_names_a_site_whose_cache_is_not_loaded_yet(self):
        handler = self.request({
            'tid': 1,
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        })

        response = yield handler.post()

        # The answer to the creation of a site returns before the reload of the
        # state: until then the site is in the database and not in the cache,
        # and the address handed back would name no site at all
        del State.tenants[2]

        auth_switch_handler = self.request({},
                                           headers={'x-session': response['id']},
                                           handler_cls=auth.TenantAuthSwitchHandler)

        response = yield auth_switch_handler.get(2)

        self.assertTrue(State.tenants[2].cache.uuid)
        self.assertIn(f'/t/{State.tenants[2].cache.uuid}/', response['redirect'])


    @inlineCallbacks
    def test_accept_login_in_https(self):
        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        })
        State.tenants[1].cache['https_admin'] = True
        response = yield handler.post()
        self.assertTrue('id' in response)

    @inlineCallbacks
    def test_deny_login_in_https(self):
        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        })
        State.tenants[1].cache['https_admin'] = False
        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_invalid_login_wrong_password(self):
        handler = self.request({
            'username': 'admin',
            'password': 'INVALIDPASSWORD',
            'authcode': '',
        })

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_invalid_login_is_recorded_in_the_audit_log(self):
        # db_login_failure logs and then raises; the raise reaches the @transact
        # wrapper, so the entry must survive the resulting rollback.
        handler = self.request({
            'username': 'admin',
            'password': 'INVALIDPASSWORD',
            'authcode': '',
        })

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

        self.assertEqual((yield count_audit_entries('login_failure')), 1)

    @inlineCallbacks
    def test_login_is_performed_on_the_tenant_of_the_request_only(self):
        # A tenant named by the request is ignored: nothing is attempted on
        # it, nor written in its audit log
        for username in ('admin', 'unexistent'):
            handler = self.request({
                'tid': 2,
                'username': username,
                'password': 'INVALIDPASSWORD',
                'authcode': '',
            })

            yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

        self.assertEqual((yield count_tenant_audit_entries(1, 'login_failure')), 2)
        self.assertEqual((yield count_tenant_audit_entries(2, 'login_failure')), 0)

    @inlineCallbacks
    def test_invalid_login_of_unexistent_user_is_recorded_in_the_audit_log(self):
        handler = self.request({
            'username': 'unexistent',
            'password': 'INVALIDPASSWORD',
            'authcode': '',
        })

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

        self.assertEqual((yield count_audit_entries('login_failure')), 1)

    @inlineCallbacks
    def test_single_session_per_user(self):
        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': '',
        })

        r1 = yield handler.post()

        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': '',
        })

        r2 = yield handler.post()

        self.assertTrue(Sessions.get(r1['id']) is None)
        self.assertTrue(Sessions.get(r2['id']) is not None)

    @inlineCallbacks
    def test_session_is_revoked(self):
        auth_handler = self.request({
            'username': 'receiver1',
            'password': helpers.VALID_KEY,
            'authcode': '',
        })

        r1 = yield auth_handler.post()

        user_handler = self.request({}, headers={'x-session': r1['id']},
                                        handler_cls=UserInstance)

        # The first_session is valid and the request should work
        yield user_handler.get()

        # The second authentication invalidates the first session
        auth_handler = self.request({
            'username': 'receiver1',
            'password': helpers.VALID_KEY,
            'authcode': '',
        })

        r2 = yield auth_handler.post()

        user_handler = self.request({}, headers={'x-session': r1['id']},
                                        handler_cls=UserInstance)

        # The first_session should now deny access to authenticated resources
        yield self.assertRaises(errors.NotAuthenticated, user_handler.get)

        # The second_session should have no problems.
        user_handler = self.request({}, headers={'x-session': r2['id']},
                                        handler_cls=UserInstance)

        yield user_handler.get()

    @inlineCallbacks
    def test_login_reject_on_ip_filtering(self):
        State.tenants[1].cache['ip_filter_admin_enable'] = True
        State.tenants[1].cache['ip_filter_admin'] = '192.168.2.0/24'

        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        }, client_addr=b'192.168.1.1')
        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_login_success_on_ip_filtering(self):
        State.tenants[1].cache['ip_filter_admin_enable'] = True
        State.tenants[1].cache['ip_filter_admin'] = '192.168.2.0/24'

        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        }, client_addr=b'192.168.2.1')
        response = yield handler.post()
        self.assertTrue('id' in response)


class TestAuthenticationWithServersideHashing(helpers.TestHandlerWithPopulatedDB):
    _handler = auth.AuthenticationHandler
    clientside_hashing = False

    @inlineCallbacks
    def test_successful_login(self):
        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_PASSWORD,
            'authcode': '',
        })
        response = yield handler.post()
        self.assertTrue('id' in response)

    @inlineCallbacks
    def test_login_refused_by_its_network_derives_no_key(self):
        State.tenants[1].cache['ip_filter_admin_enable'] = True
        State.tenants[1].cache['ip_filter_admin'] = '192.168.2.0/24'

        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_PASSWORD,
            'authcode': '',
        }, client_addr=b'192.168.1.1')

        with mock.patch.object(GCE, 'calculate_key_and_hash') as kdf:
            yield self.assertFailure(handler.post(), errors.InvalidAuthentication)
            kdf.assert_not_called()

    @inlineCallbacks
    def test_login_refused_while_too_many_keys_are_being_derived(self):
        request = {
            'username': 'admin',
            'password': helpers.VALID_PASSWORD,
            'authcode': '',
        }

        # As many logins as the ones allowed are waiting for their key
        self.patch(auth, 'legacy_kdf_pending', auth.LEGACY_KDF_MAX_PENDING)

        with mock.patch.object(GCE, 'calculate_key_and_hash') as kdf:
            yield self.assertFailure(self.request(request).post(), errors.ForbiddenOperation)
            kdf.assert_not_called()

        # One less: the login waits for its turn and the key is derived
        # out of the threads of the transactions
        self.patch(auth, 'legacy_kdf_pending', auth.LEGACY_KDF_MAX_PENDING - 1)

        threads = []
        real = GCE.calculate_key_and_hash

        def calculate_key_and_hash(*args):
            threads.append(threading.current_thread().name)
            return real(*args)

        with mock.patch.object(GCE, 'calculate_key_and_hash', calculate_key_and_hash):
            response = yield self.request(request).post()

        self.assertTrue('id' in response)
        self.assertEqual(len(threads), 1)
        self.assertIn('legacy_kdf', threads[0])
        self.assertEqual(auth.legacy_kdf_pending, auth.LEGACY_KDF_MAX_PENDING - 1)
        self.patch(auth, 'legacy_kdf_pending', 0)

        # The refusal is not the failure of a login
        self.assertEqual((yield count_audit_entries('login_failure')), 0)

    @inlineCallbacks
    def test_logins_given_up_while_waiting_count_until_their_turn_and_derive_no_key(self):
        """
        The login of a client that closes its connection is cancelled (see
        rest.api): counted as over at once, such logins left their
        derivations queued without any limit
        """
        started, gate, derived = threading.Event(), threading.Event(), []

        def calculate_key_and_hash(secret, salt):
            derived.append(secret)
            started.set()
            gate.wait(20)
            return b'key', 'hash'

        self.patch(GCE, 'calculate_key_and_hash', calculate_key_and_hash)
        self.patch(auth, 'legacy_kdf_pending', 0)

        try:
            for i in range(auth.LEGACY_KDF_MAX_PENDING):
                d = auth.legacy_calculate_key_and_hash('secret%d' % i, 'salt')
                d.addErrback(lambda failure: failure.trap(CancelledError))

                if i == 0:
                    # the first derivation is running when its login is given up
                    self.assertTrue(started.wait(20))

                d.cancel()

            # the logins given up still wait for their turn
            self.assertEqual(auth.legacy_kdf_pending, auth.LEGACY_KDF_MAX_PENDING)
            yield self.assertFailure(auth.legacy_calculate_key_and_hash('secret', 'salt'), errors.ForbiddenOperation)
        finally:
            gate.set()

        for _ in range(400):
            if auth.legacy_kdf_pending == 0:
                break

            yield deferred_sleep(0.05)

        self.assertEqual(auth.legacy_kdf_pending, 0)

        # only the key whose derivation had started has been derived
        self.assertEqual(derived, ['secret0'])


class TestAuthenticationWithIdp(helpers.TestHandlerWithPopulatedDB):
    _handler = auth.AuthenticationHandler

    def login_request(self, username, subject):
        handler = self.request({
            'tid': 1,
            'username': username,
            'password': helpers.VALID_KEY,
            'authcode': ''
        })

        handler.request.oidc_token = {'sub': subject} if subject else ''

        return handler

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)

        State.tenants[1].cache.idp = True

    @inlineCallbacks
    def test_login_without_a_token_is_refused(self):
        handler = self.login_request('admin', '')

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_login_without_a_subject_is_refused(self):
        handler = self.login_request('admin', 'subject')
        handler.request.oidc_token = {'name': 'no subject'}

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_login_binds_the_identity_to_the_account(self):
        response = yield self.login_request('admin', 'subject-1').post()

        self.assertIn('id', response)
        self.assertEqual((yield get_idp_id('admin')), 'subject-1')
        self.assertEqual((yield count_audit_entries('idp_identity_binding')), 1)

    @inlineCallbacks
    def test_a_bound_account_is_entered_by_its_identity_alone(self):
        yield set_idp_id('admin', 'subject-1')

        response = yield self.login_request('admin', 'subject-1').post()
        self.assertIn('id', response)

        handler = self.login_request('admin', 'subject-2')
        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)
        self.assertEqual((yield get_idp_id('admin')), 'subject-1')

    @inlineCallbacks
    def test_a_bound_identity_resolves_its_account_whatever_the_username(self):
        yield set_idp_id('admin', 'subject-1')

        response = yield self.login_request(self.dummy_receiver_1['username'], 'subject-1').post()

        self.assertEqual(response['username'], 'admin')
        self.assertEqual((yield get_idp_id(self.dummy_receiver_1['username'])), '')

    @inlineCallbacks
    def test_a_wrong_password_binds_nothing(self):
        handler = self.request({'tid': 1, 'username': 'admin', 'password': 'wrong', 'authcode': ''})
        handler.request.oidc_token = {'sub': 'subject-1'}

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)
        self.assertEqual((yield get_idp_id('admin')), '')


class TestAuthTypeHandlerWithIdpProvisioning(helpers.TestHandlerWithPopulatedDB):
    _handler = auth.AuthTypeHandler

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)

        State.tenants[1].cache.idp = True
        State.tenants[1].cache.idp_provisioning = True

        yield set_config_variable('default_user_profile', 'recipient')

    def authtype_request(self, claims):
        handler = self.request({'username': ''})
        handler.request.oidc_token = claims
        return handler

    @inlineCallbacks
    def test_an_unknown_identity_naming_a_free_username_is_provisioned(self):
        response = yield self.authtype_request({'sub': 'subject-1', 'preferred_username': 'newcomer'}).post()

        self.assertEqual(response, {'type': 'provisioning'})

    @inlineCallbacks
    def test_an_unknown_identity_naming_a_taken_username_binds_through_the_credentials(self):
        response = yield self.authtype_request({'sub': 'subject-1', 'preferred_username': 'admin'}).post()

        self.assertEqual(response, {'type': 'binding'})

    @inlineCallbacks
    def test_an_unknown_identity_binds_where_nothing_is_provisioned(self):
        State.tenants[1].cache.idp_provisioning = False

        response = yield self.authtype_request({'sub': 'subject-1', 'preferred_username': 'newcomer'}).post()

        self.assertEqual(response, {'type': 'binding'})

    @inlineCallbacks
    def test_a_bound_identity_is_asked_the_password_of_its_account(self):
        yield set_idp_id('admin', 'subject-1')

        response = yield self.authtype_request({'sub': 'subject-1'}).post()

        self.assertEqual(response['type'], 'key')
        self.assertEqual(response['username'], 'admin')

    @inlineCallbacks
    def test_a_provisioned_account_without_a_password_resumes_the_provisioning(self):
        claims = {'sub': 'subject-1', 'preferred_username': 'newcomer'}

        login = self.request({'tid': 1, 'username': '', 'password': '', 'authcode': ''},
                             handler_cls=auth.AuthenticationHandler)
        login.request.oidc_token = claims
        yield login.post()

        response = yield self.authtype_request(claims).post()

        self.assertEqual(response, {'type': 'provisioning'})


class TestAuthenticationWithIdpProvisioning(helpers.TestHandlerWithPopulatedDB):
    _handler = auth.AuthenticationHandler

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)

        State.tenants[1].cache.idp = True
        State.tenants[1].cache.idp_provisioning = True

        yield set_config_variable('default_user_profile', 'recipient')

    def login_request(self, username, password, claims):
        handler = self.request({
            'tid': 1,
            'username': username,
            'password': password,
            'authcode': ''
        })

        handler.request.oidc_token = claims

        return handler

    @inlineCallbacks
    def test_an_unknown_identity_is_provisioned_an_account(self):
        claims = {'sub': 'subject-1', 'preferred_username': 'newcomer',
                  'email': 'newcomer@example.org', 'name': 'New Comer'}

        response = yield self.login_request('', '', claims).post()

        self.assertIn('id', response)
        user = yield user_bound_to('subject-1')
        self.assertEqual((user['username'], user['name'], user['mail_address'], user['role'], user['hash']),
                         ('newcomer', 'New Comer', 'newcomer@example.org', 'receiver', ''))
        self.assertEqual((yield count_audit_entries('idp_user_provisioning')), 1)

    @inlineCallbacks
    def test_the_username_falls_back_on_the_email_and_then_on_the_subject(self):
        yield self.login_request('', '', {'sub': 'subject-1', 'email': 'by-mail@example.org'}).post()
        yield self.login_request('', '', {'sub': 'subject-2'}).post()

        self.assertEqual((yield user_bound_to('subject-1'))['username'], 'by-mail@example.org')
        self.assertEqual((yield user_bound_to('subject-2'))['username'], 'subject-2')

    @inlineCallbacks
    def test_a_provisioned_account_is_entered_again_by_its_identity(self):
        claims = {'sub': 'subject-1', 'preferred_username': 'newcomer'}

        yield self.login_request('', '', claims).post()
        response = yield self.login_request('', '', claims).post()

        self.assertIn('id', response)
        self.assertEqual((yield count_audit_entries('idp_user_provisioning')), 1)

    @inlineCallbacks
    def test_an_identity_naming_a_taken_username_is_refused(self):
        handler = self.login_request('', '', {'sub': 'subject-1', 'preferred_username': 'admin'})

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)
        self.assertIsNone((yield user_bound_to('subject-1')))

    @inlineCallbacks
    def test_an_account_holding_a_password_is_not_entered_by_the_identity_alone(self):
        yield set_idp_id('admin', 'subject-1')

        handler = self.login_request('', '', {'sub': 'subject-1'})

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_nothing_is_provisioned_where_the_provisioning_is_off(self):
        State.tenants[1].cache.idp_provisioning = False

        handler = self.login_request('', '', {'sub': 'subject-1', 'preferred_username': 'newcomer'})

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)
        self.assertIsNone((yield user_bound_to('subject-1')))

    @inlineCallbacks
    def test_nothing_is_provisioned_where_the_site_creates_no_user_by_default(self):
        yield set_config_variable('default_user_profile', 'none')

        handler = self.login_request('', '', {'sub': 'subject-1', 'preferred_username': 'newcomer'})

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_a_token_without_a_subject_provisions_nothing(self):
        handler = self.login_request('', '', {'preferred_username': 'newcomer'})

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)


class TestReceiptAuth(helpers.TestHandlerWithPopulatedDB):
    _handler = auth.ReceiptAuthHandler

    @inlineCallbacks
    def test_legacy_login_refused_while_too_many_keys_are_being_derived(self):
        yield self.perform_full_submission_actions()
        yield self.mock_whistleblower_legacy_receipt_mode()

        self.patch(auth, 'legacy_kdf_pending', auth.LEGACY_KDF_MAX_PENDING)

        with mock.patch.object(GCE, 'calculate_key_and_hash') as kdf:
            handler = self.request({'receipt': 'INVALIDRECEIPT'})
            yield self.assertFailure(handler.post(), errors.ForbiddenOperation)
            kdf.assert_not_called()

        # The refusal is not the failure of a login
        self.assertEqual((yield count_audit_entries('whistleblower_login_failure')), 0)

    @inlineCallbacks
    def test_invalid_whistleblower_login(self):
        handler = self.request({
            'receipt': 'INVALIDRECEIPT'
        })
        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_successful_whistleblower_login(self):
        yield self.perform_full_submission_actions()
        handler = self.request({
            'receipt': self.dummy_submission['receipt']
        })
        handler.request.client_using_tor = True
        response = yield handler.post()
        self.assertTrue('id' in response)

    @inlineCallbacks
    def test_accept_whistleblower_login_in_https(self):
        yield self.perform_full_submission_actions()
        handler = self.request({'receipt': self.dummy_submission['receipt']})
        State.tenants[1].cache['https_whistleblower'] = True
        response = yield handler.post()
        self.assertTrue('id' in response)

    @inlineCallbacks
    def test_deny_whistleblower_login_in_https(self):
        yield self.perform_full_submission_actions()
        handler = self.request({'receipt': self.dummy_submission['receipt']})
        State.tenants[1].cache['https_whistleblower'] = False
        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_single_session_per_whistleblower(self):
        """
        Asserts that the first_id is dropped from Sessions and requests
        using that session id are rejected
        """
        yield self.perform_full_submission_actions()

        handler = self.request({
            'receipt': self.dummy_submission['receipt']
        })

        handler.request.client_using_tor = True
        response = yield handler.post()
        first_id = response['id']

        wbtip_handler = self.request(headers={'x-session': first_id},
                                     handler_cls=WBTipInstance)
        yield wbtip_handler.get()

        handler = self.request({
            'receipt': self.dummy_submission['receipt']
        })

        response = yield handler.post()
        second_id = response['id']

        wbtip_handler = self.request(headers={'x-session': first_id},
                                     handler_cls=WBTipInstance)
        yield self.assertRaises(errors.NotAuthenticated, wbtip_handler.get)

        self.assertTrue(Sessions.get(first_id) is None)

        valid_session = Sessions.get(second_id)
        self.assertTrue(valid_session is not None)

        self.assertEqual(valid_session.role, 'whistleblower')

        wbtip_handler = self.request(headers={'x-session': second_id},
                                     handler_cls=WBTipInstance)
        yield wbtip_handler.get()


    @inlineCallbacks
    def test_empty_receipt_login_replaces_presented_session(self):
        """
        Asserts that a whistleblower session used to request a new
        submission session is consumed instead of accumulating
        """
        handler = self.request({'receipt': ''})
        handler.request.client_using_tor = True
        response = yield handler.post()
        first_id = response['id']

        handler = self.request({'receipt': ''}, headers={'x-session': first_id})
        handler.request.client_using_tor = True
        response = yield handler.post()
        second_id = response['id']

        self.assertNotEqual(first_id, second_id)
        self.assertTrue(Sessions.get(first_id) is None)
        self.assertTrue(Sessions.get(second_id) is not None)

    @inlineCallbacks
    def test_a_site_without_the_access_code_refuses_the_login_by_receipt(self):
        yield self.perform_full_submission_actions()
        State.tenants[1].cache['enable_receipt_login'] = False
        handler = self.request({'receipt': self.dummy_submission['receipt']})
        handler.request.client_using_tor = True
        yield self.assertFailure(handler.post(), errors.ForbiddenOperation)

    @inlineCallbacks
    def test_a_site_without_the_access_code_still_opens_a_submission(self):
        State.tenants[1].cache['enable_receipt_login'] = False
        handler = self.request({'receipt': ''})
        handler.request.client_using_tor = True
        response = yield handler.post()
        self.assertTrue('id' in response)


class TestSessionHandler(helpers.TestHandlerWithPopulatedDB):
    @inlineCallbacks
    def test_successful_admin_session_setup_renewal_and_logout(self):
        # since all logins for roles admin, receiver and custodian happen
        # in the same way, the following tests are performed on the admin user.
        self._handler = auth.AuthenticationHandler

        # Login
        handler = self.request({
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        })

        response = yield handler.post()
        self.assertTrue(handler.session is None)
        self.assertTrue('id' in response)

        self._handler = auth.SessionHandler

        session_id = response['id']
        session = Sessions.get(session_id)
        session.token.id = helpers.TOKEN
        session.token.salt = helpers.TOKEN_SALT

        # Wrong Session Renewal
        handler = self.request({'token': 'wrong_token:666'}, headers={'x-session': session_id})
        response = yield handler.post()
        self.assertEqual(response['token']['id'], helpers.TOKEN.decode())

        # Correct Session Renewal
        handler = self.request({'token': helpers.TOKEN_ANSWER.decode()}, headers={'x-session': session_id})
        response = yield handler.post()
        self.assertNotEqual(response['token']['id'], helpers.TOKEN.decode())

        # Logout
        handler = self.request({}, headers={'x-session': session_id})
        yield handler.delete()

        yield handler.delete()

    @inlineCallbacks
    def test_successful_whistleblower_logout(self):
        self._handler = auth.ReceiptAuthHandler

        yield self.perform_full_submission_actions()

        handler = self.request({
            'receipt': self.dummy_submission['receipt']
        })

        handler.request.client_using_tor = True

        response = yield handler.post()
        self.assertTrue(handler.session is None)
        self.assertTrue('id' in response)

        self._handler = auth.SessionHandler

        # Logout
        handler = self.request({}, headers={'x-session': response['id']})
        yield handler.delete()


class TestTokenAuth(helpers.TestHandlerWithPopulatedDB):
    _handler = auth.TokenAuthHandler

    # since all logins for roles admin, receiver and custodian happen
    # in the same way, the following tests are performed on the recipient user.

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        session = Sessions.new(1, self.dummy_receiver_1['id'], 1, self.dummy_receiver_1['username'], 'receiver')
        session.properties['authtoken'] = True
        self.authtoken = session.id

    @inlineCallbacks
    def test_successful_login(self):
        handler = self.request({
            'authtoken': self.authtoken,
        })

        response = yield handler.post()
        self.assertTrue('id' in response)

        # The redirect login is single-use: the adopted session becomes a primary
        # session that can no longer be adopted through tokenauth.
        adopted = Sessions.get(response['id'])
        self.assertFalse(adopted.properties.get('authtoken'))

    @inlineCallbacks
    def test_rejects_non_authtoken_session(self):
        # A primary session id (not issued for the redirect login flow) must not
        # be adoptable through tokenauth: this prevents a captured session id from
        # being bound to a client-supplied key without proof of possession.
        session = Sessions.new(1, self.dummy_receiver_1['id'], 1, self.dummy_receiver_1['username'], 'receiver')

        handler = self.request({'authtoken': session.id})
        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

        # The presented session must remain intact: not rotated, its DPoP binding
        # unchanged.
        self.assertIsNotNone(Sessions.get(session.id))

    @inlineCallbacks
    def test_session_use_enforces_tenant_connection_policy(self):
        # Every authenticated request must honour the session-owning tenant's
        # connection policy, not only the login/redemption step.
        session = Sessions.new(1, self.dummy_receiver_1['id'], 1, self.dummy_receiver_1['username'], 'receiver')

        State.tenants[1].cache['https_receiver'] = True
        user_handler = self.request({}, headers={'x-session': session.id},
                                        handler_cls=UserInstance)
        yield user_handler.get()

        State.tenants[1].cache['https_receiver'] = False
        user_handler = self.request({}, headers={'x-session': session.id},
                                        handler_cls=UserInstance)
        yield self.assertRaises(errors.InvalidAuthentication, user_handler.get)


    @inlineCallbacks
    def test_redemption_enforces_session_tenant_connection_policy(self):
        # A session bound to tenant 2 must be validated against tenant 2's
        # connection policy even when redeemed through a more permissive tenant.
        session = Sessions.new(2, self.dummy_receiver_1['id'], 2, self.dummy_receiver_1['username'], 'receiver')
        session.properties['authtoken'] = True

        State.tenants[1].cache['https_receiver'] = True
        State.tenants[2].cache['https_receiver'] = False

        handler = self.request({
            'authtoken': session.id,
        })

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)
