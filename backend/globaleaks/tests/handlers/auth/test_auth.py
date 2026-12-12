from twisted.internet.defer import inlineCallbacks

from globaleaks import db, models
from globaleaks.handlers import auth
from globaleaks.handlers.base import BaseHandler
from globaleaks.handlers.user import UserInstance
from globaleaks.handlers.whistleblower.wbtip import WBTipInstance
from globaleaks.orm import transact
from globaleaks.rest import errors
from globaleaks.sessions import Sessions
from globaleaks.state import State
from globaleaks.tests import helpers


@transact
def count_audit_entries(session, type):
    return session.query(models.AuditLog).filter(models.AuditLog.type == type).count()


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


class TestAuthentication(helpers.TestHandlerWithPopulatedDB):
    _handler = auth.AuthenticationHandler

    # since all logins for roles admin, receiver and custodian happen
    # in the same way, the following tests are performed on the admin user.

    @inlineCallbacks
    def test_successful_login(self):
        handler = self.request({
            'tid': 1,
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': '',
        })
        response = yield handler.post()
        self.assertTrue('id' in response)

    @inlineCallbacks
    def test_successful_multitenant_login_switch(self):
        handler = self.request({
            'tid': 1,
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
            'tid': 1,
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
        self.assertRaises(errors.InvalidAuthentication, Sessions.new, 2, parent.user_id, 1, 'admin', parent=parent.id)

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
    def test_switch_to_the_root_tenant_refused(self):
        handler = self.request({
            'tid': 1,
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
            'tid': 1,
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        })

        parent_id = (yield handler.post())['id']
        sessions = len(Sessions)

        def refresh_tenant_cache(tid=None):
            del Sessions[Sessions.get(parent_id).id]
            return refresh(tid)

        refresh = db.refresh_tenant_cache
        self.patch(db, 'refresh_tenant_cache', refresh_tenant_cache)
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
    def test_accept_login_in_https(self):
        handler = self.request({
            'tid': 1,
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
            'tid': 1,
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': ''
        })
        State.tenants[1].cache['https_admin'] = False
        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_invalid_login_wrong_password(self):
        handler = self.request({
            'tid': 1,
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
            'tid': 1,
            'username': 'admin',
            'password': 'INVALIDPASSWORD',
            'authcode': '',
        })

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

        self.assertEqual((yield count_audit_entries('login_failure')), 1)

    @inlineCallbacks
    def test_invalid_login_on_another_tenant_is_recorded_in_its_audit_log(self):
        # A login on the tenant 2 requested through the root tenant
        for username in ('admin', 'unexistent'):
            handler = self.request({
                'tid': 2,
                'username': username,
                'password': 'INVALIDPASSWORD',
                'authcode': '',
            })

            yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

        self.assertEqual((yield count_tenant_audit_entries(2, 'login_failure')), 2)

    @inlineCallbacks
    def test_invalid_login_of_unexistent_user_is_recorded_in_the_audit_log(self):
        handler = self.request({
            'tid': 1,
            'username': 'unexistent',
            'password': 'INVALIDPASSWORD',
            'authcode': '',
        })

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

        self.assertEqual((yield count_audit_entries('login_failure')), 1)

    @inlineCallbacks
    def test_single_session_per_user(self):
        handler = self.request({
            'tid': 1,
            'username': 'admin',
            'password': helpers.VALID_KEY,
            'authcode': '',
        })

        r1 = yield handler.post()

        handler = self.request({
            'tid': 1,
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
            'tid': 1,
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
            'tid': 1,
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
            'tid': 1,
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
            'tid': 1,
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
            'tid': 1,
            'username': 'admin',
            'password': helpers.VALID_PASSWORD,
            'authcode': '',
        })
        response = yield handler.post()
        self.assertTrue('id' in response)


class TestReceiptAuth(helpers.TestHandlerWithPopulatedDB):
    _handler = auth.ReceiptAuthHandler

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
            'receipt': self.dummySubmission['receipt']
        })
        handler.request.client_using_tor = True
        response = yield handler.post()
        self.assertTrue('id' in response)

    @inlineCallbacks
    def test_accept_whistleblower_login_in_https(self):
        yield self.perform_full_submission_actions()
        handler = self.request({'receipt': self.dummySubmission['receipt']})
        State.tenants[1].cache['https_whistleblower'] = True
        response = yield handler.post()
        self.assertTrue('id' in response)

    @inlineCallbacks
    def test_deny_whistleblower_login_in_https(self):
        yield self.perform_full_submission_actions()
        handler = self.request({'receipt': self.dummySubmission['receipt']})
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
            'receipt': self.dummySubmission['receipt']
        })

        handler.request.client_using_tor = True
        response = yield handler.post()
        first_id = response['id']

        wbtip_handler = self.request(headers={'x-session': first_id},
                                     handler_cls=WBTipInstance)
        yield wbtip_handler.get()

        handler = self.request({
            'receipt': self.dummySubmission['receipt']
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


class TestSessionHandler(helpers.TestHandlerWithPopulatedDB):
    @inlineCallbacks
    def test_successful_admin_session_setup_renewal_and_logout(self):
        # since all logins for roles admin, receiver and custodian happen
        # in the same way, the following tests are performed on the admin user.
        self._handler = auth.AuthenticationHandler

        # Login
        handler = self.request({
            'tid': 1,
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
            'receipt': self.dummySubmission['receipt']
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
        session = Sessions.new(1, self.dummyReceiver_1['id'], 1, 'receiver')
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
        session = Sessions.new(1, self.dummyReceiver_1['id'], 1, 'receiver')

        handler = self.request({'authtoken': session.id})
        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)

        # The presented session must remain intact: not rotated, its DPoP binding
        # unchanged.
        self.assertIsNotNone(Sessions.get(session.id))

    @inlineCallbacks
    def test_session_use_enforces_tenant_connection_policy(self):
        # Every authenticated request must honour the session-owning tenant's
        # connection policy, not only the login/redemption step.
        session = Sessions.new(1, self.dummyReceiver_1['id'], 1, 'receiver')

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
        session = Sessions.new(2, self.dummyReceiver_1['id'], 2, 'receiver')
        session.properties['authtoken'] = True

        State.tenants[1].cache['https_receiver'] = True
        State.tenants[2].cache['https_receiver'] = False

        handler = self.request({
            'authtoken': session.id,
        })

        yield self.assertFailure(handler.post(), errors.InvalidAuthentication)
