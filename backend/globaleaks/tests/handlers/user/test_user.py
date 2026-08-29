import base64
import os
import time

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.twofactor.totp import TOTP
from cryptography.hazmat.primitives.hashes import SHA1

from nacl.encoding import Base32Encoder, Base64Encoder

from twisted.internet.defer import DeferredList, inlineCallbacks, CancelledError, Deferred

from globaleaks import models
from globaleaks.handlers import user
from globaleaks.handlers.user import operation
from globaleaks.handlers.user.operation import UserOperationHandler
from globaleaks.handlers.base import BaseHandler
from globaleaks.models.config import ConfigFactory
from globaleaks.orm import tw
from globaleaks.rest import errors
from globaleaks.sessions import Sessions
from globaleaks.tests import helpers
from globaleaks.utils.crypto import generateRandomPassword, GCE, sha256


class TestUserInstance(helpers.TestHandlerWithPopulatedDB):
    _handler = user.UserInstance

    @inlineCallbacks
    def test_get(self):
        handler = self.request(user_id=self.dummyReceiver_1['id'], role='receiver')

        yield handler.get()

    @inlineCallbacks
    def test_change_name(self):
        handler = self.request(user_id=self.dummyReceiver_1['id'], role='receiver')

        response = yield handler.get()
        response['name'] = "Test Name"
        handler = self.request(response, user_id=self.dummyReceiver_1['id'], role='receiver',
                               permissions={'can_manage_settings': True})

        response = yield handler.put()
        self.assertEqual(response['name'], 'Test Name')

    @inlineCallbacks
    def test_change_name_without_permission(self):
        handler = self.request(user_id=self.dummyReceiver_1['id'], role='receiver')

        response = yield handler.get()
        name = response['name']
        response['name'] = "Test Name"
        handler = self.request(response, user_id=self.dummyReceiver_1['id'], role='receiver')

        response = yield handler.put()
        self.assertEqual(response['name'], name)

    @inlineCallbacks
    def test_role_is_not_self_assignable(self):
        handler = self.request(user_id=self.dummyReceiver_1['id'], role='receiver')

        response = yield handler.get()

        response['role'] = 'admin'
        handler = self.request(response, user_id=self.dummyReceiver_1['id'], role='receiver',
                               permissions={'can_manage_settings': True})

        response = yield handler.put()
        self.assertEqual(response['role'], 'receiver')

    @inlineCallbacks
    def test_start_email_change_process(self):
        handler = self.request(user_id=self.dummyReceiver_1['id'], role='receiver')

        response = yield handler.get()

        email = "change1@test.com"
        response['mail_address'] = email
        handler = self.request(response, user_id=self.dummyReceiver_1['id'], role='receiver')
        response = yield handler.put()

        self.assertNotEqual(response['mail_address'], email)
        self.assertEqual(response['change_email_address'], email)

        email = "change2@test.com"
        response['mail_address'] = email
        handler = self.request(response, user_id=self.dummyReceiver_1['id'], role='receiver')
        response = yield handler.put()

        self.assertEqual(response['change_email_address'], email)


class TestUser2FAEnrollment(helpers.TestHandlerWithPopulatedDB):
    _handler = user.operation.UserOperationHandler

    @inlineCallbacks
    def test_2fa(self):
        totp_secret = 'B6IZ6BEH6BMWDBZ2ND7PGAQN2GIBVOVX'

        # Attempt enrolling for 2FA with an invalid token
        data_request = {
            'operation': 'enable_2fa',
            'args': {
                'secret': totp_secret,
                'token': 'invalid_token'
            }
        }

        handler = self.request(data_request, role='receiver')

        yield self.assertFailure(handler.put(), errors.InvalidTwoFactorAuthCode)

        # Attempt enrolling for 2FA with a valid token
        totp = TOTP(Base32Encoder.decode(totp_secret), 6, SHA1(), 30, default_backend())  # noqa: S303 - SHA1 mandated by the TOTP standard (RFC 6238)
        current_token = totp.generate(time.time()).decode()

        data_request = {
            'operation': 'enable_2fa',
            'args': {
                'secret': totp_secret,
                'token': current_token
            }
        }

        handler = self.request(data_request, role='receiver')

        yield handler.put()

        self.state.TwoFactorTokens.clear()

        data_request = {
            'operation': 'disable_2fa',
            'args': {}
        }

        current_token = totp.generate(time.time()).decode()

        handler = self.request(data_request, role='receiver', headers={'x-confirmation': current_token})

        yield handler.put()

    @inlineCallbacks
    def test_2fa_enable_fails_if_already_enabled(self):
        totp_secret = 'B6IZ6BEH6BMWDBZ2ND7PGAQN2GIBVOVX'

        totp = TOTP(Base32Encoder.decode(totp_secret), 6, SHA1(), 30, default_backend())  # noqa: S303 - SHA1 mandated by the TOTP standard (RFC 6238)

        # Enroll for 2FA with a valid token
        data_request = {
            'operation': 'enable_2fa',
            'args': {
                'secret': totp_secret,
                'token': totp.generate(time.time()).decode()
            }
        }

        handler = self.request(data_request, role='receiver')

        yield handler.put()

        self.state.TwoFactorTokens.clear()

        # Attempt enrolling for 2FA again must fail as 2FA is already enabled
        data_request = {
            'operation': 'enable_2fa',
            'args': {
                'secret': totp_secret,
                'token': totp.generate(time.time()).decode()
            }
        }

        handler = self.request(data_request, role='receiver')

        yield self.assertFailure(handler.put(), errors.ForbiddenOperation)


class TestUserOperations(helpers.TestHandlerWithPopulatedDB):
    _handler = UserOperationHandler

    def _test_operation_handler(self, operation, args=None, properties=None, headers=None):
        data_request = {
            'operation': operation,
            'args': args if args is not None else {}
        }

        handler = self.request(data_request, role='receiver', properties=properties, headers=headers,
                               uri=b'https://globaleaks.org/api/user/operations')
        return handler.put()

    @inlineCallbacks
    def test_the_confirmations_sent_together_are_verified_within_the_budget(self):
        # A row of wrong confirmations sent together by a session is verified
        # one at a time: past the fifth the session is ended and no other is
        # verified
        from globaleaks.handlers import base

        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        checks = []
        db_confirmation_check = base.db_confirmation_check

        def counted_db_confirmation_check(*args, **kwargs):
            checks.append(1)
            return db_confirmation_check(*args, **kwargs)

        self.patch(base, 'db_confirmation_check', counted_db_confirmation_check)

        wrong = base64.b64encode(base64.b64encode(b'x' * 32).decode().encode('utf-16-le')).decode()

        session = Sessions.new(1, self.dummy_receiver_1['id'], 1, 'receiver', 'receiver', helpers.USER_PRV_KEY, False,
                               dpop_jkt=helpers.DPOP_JKT)

        requests = []
        for _ in range(20):
            handler = self.request({'operation': 'get_recovery_key', 'args': {}},
                                   headers={b'x-session': session.id, 'x-confirmation': wrong},
                                   uri=b'https://globaleaks.org/api/user/operations')
            requests.append(self.assertFailure(handler.put(), errors.InvalidAuthentication))

        yield DeferredList(requests)

        self.assertEqual(len(checks), 5)
        self.assertIsNone(Sessions.get(session.id))
        self.assertFalse(base.confirmation_locks)

    @inlineCallbacks
    def test_user_change_password(self):
        # A voluntary password change requires the current credential; reusing
        # it as the new password is rejected.
        yield self.assertFailure(self._test_operation_handler('change_password',
                                                              {'current_password': helpers.VALID_KEY,
                                                               'new_password': helpers.VALID_KEY}),
                                 errors.PasswordReuseError)

        NEW_KEY = GCE.derive_key(generateRandomPassword(20), helpers.VALID_SALT)

        yield self._test_operation_handler('change_password',
                                           {'current_password': helpers.VALID_KEY,
                                            'new_password': NEW_KEY})

    @inlineCallbacks
    def test_user_change_password_requires_current_credential(self):
        # A voluntary password change with a missing or wrong current credential
        # must be rejected (CWE-620).
        NEW_KEY = GCE.derive_key(generateRandomPassword(20), helpers.VALID_SALT)

        yield self.assertFailure(self._test_operation_handler('change_password',
                                                              {'new_password': NEW_KEY}),
                                 errors.InvalidAuthentication)

        WRONG_KEY = GCE.derive_key(generateRandomPassword(20), helpers.VALID_SALT)
        yield self.assertFailure(self._test_operation_handler('change_password',
                                                              {'current_password': WRONG_KEY,
                                                               'new_password': NEW_KEY}),
                                 errors.InvalidAuthentication)

    @inlineCallbacks
    def test_the_password_does_not_restore_the_budget_of_the_two_factor_codes(self):
        # A change of the recovery key, confirmed with the password, restores
        # the budget of a user without the two factor authentication only
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        def encode(secret):
            return base64.b64encode(secret.encode('utf-16-le')).decode()

        def set_two_factor_secret(session, secret):
            session.query(models.User).filter(models.User.id == self.dummyReceiver_1['id']).one().two_factor_secret = secret

        for secret, wrong, error in (('', base64.b64encode(b'x' * 32).decode(), errors.InvalidAuthentication),
                                     ('GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ', 'abcdef', errors.InvalidTwoFactorAuthCode)):
            yield tw(set_two_factor_secret, secret)

            session = Sessions.new(1, self.dummy_receiver_1['id'], 1, 'receiver', 'receiver', helpers.USER_PRV_KEY, False,
                                   dpop_jkt=helpers.DPOP_JKT)

            def put(operation, confirmation, session=session):
                return self.request({'operation': operation, 'args': {}},
                                    headers={b'x-session': session.id, 'x-confirmation': encode(confirmation)},
                                    uri=b'https://globaleaks.org/api/user/operations').put()

            for _ in range(4):
                yield self.assertFailure(put('get_recovery_key', wrong), error)

            yield put('change_recovery_key', helpers.VALID_KEY)

            yield self.assertFailure(put('get_recovery_key', wrong), error)
            self.assertEqual(Sessions.get(session.id) is None, bool(secret))

    @inlineCallbacks
    def test_user_change_password_without_encryption_keeps_the_key_of_the_user(self):
        # The key of a user is encrypted with the new password also on a
        # tenant without encryption
        yield tw(lambda session: ConfigFactory(session, 1).set_val('encryption', False))

        new_key = GCE.derive_key(generateRandomPassword(20), helpers.VALID_SALT)
        yield self._test_operation_handler('change_password',
                                           {'current_password': helpers.VALID_KEY,
                                            'new_password': new_key})

        def get_keys(session):
            user = session.query(models.User).filter(models.User.id == self.dummyReceiver_1['id']).one()
            return user.crypto_prv_key, user.crypto_pub_key

        crypto_prv_key, crypto_pub_key = yield tw(get_keys)
        self.assertTrue(GCE.check_public_key(GCE.symmetric_decrypt_b64(new_key, crypto_prv_key), crypto_pub_key))

    @inlineCallbacks
    def test_user_change_password_wrong_current_passwords_within_the_budget(self):
        # The wrong current passwords are counted with the wrong confirmations,
        # also if the client disconnects, and at the fifth the session is ended;
        # the right one, refused as the new password, does not restore the budget
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        session = Sessions.new(1, self.dummy_receiver_1['id'], 1, 'receiver', 'receiver', helpers.USER_PRV_KEY, False,
                               dpop_jkt=helpers.DPOP_JKT)

        wrong_key = base64.b64encode(b'x' * 32).decode()

        def put(operation, args, confirmation=''):
            return self.request({'operation': operation, 'args': args},
                                headers={b'x-session': session.id, 'x-confirmation': confirmation},
                                uri=b'https://globaleaks.org/api/user/operations').put()

        def change_password(key):
            return put('change_password', {'current_password': key, 'new_password': key})

        wrong_confirmation = base64.b64encode(wrong_key.encode('utf-16-le')).decode()
        yield self.assertFailure(put('get_recovery_key', {}, wrong_confirmation), errors.InvalidAuthentication)

        for _ in range(2):
            yield self.assertFailure(change_password(wrong_key), errors.InvalidAuthentication)

        yield self.assertFailure(change_password(helpers.VALID_KEY), errors.PasswordReuseError)

        # The client disconnecting before the answer
        d = change_password(wrong_key)
        d.cancel()
        yield self.assertFailure(d, CancelledError)

        self.assertIsNotNone(Sessions.get(session.id))

        # Verified after the one left by the client, the two exhaust the budget
        yield self.assertFailure(change_password(wrong_key), errors.InvalidAuthentication)
        self.assertIsNone(Sessions.get(session.id))

    @inlineCallbacks
    def test_user_change_password_refuses_invalid_keys(self):
        # Missing, not a string, not base64, not the 32 bytes of a key
        for args in ({},
                     {'current_password': helpers.VALID_KEY},
                     {'current_password': helpers.VALID_KEY, 'new_password': 5},
                     {'current_password': helpers.VALID_KEY, 'new_password': '!!!'},
                     {'current_password': helpers.VALID_KEY, 'new_password': ''},
                     {'current_password': helpers.VALID_KEY, 'new_password': 'YWJj'},
                     {'current_password': 5, 'new_password': helpers.VALID_KEY},
                     {'current_password': '!!!', 'new_password': helpers.VALID_KEY}):
            yield self.assertFailure(self._test_operation_handler('change_password', args),
                                     errors.InputValidationError)

    @inlineCallbacks
    def test_user_change_password_completed_after_the_client_disconnects(self):
        # The client disconnecting cancels the handler and not the transaction:
        # once committed, the change is followed by the session as well
        committed, enqueued = Deferred(), []
        self.patch(operation, 'change_password', lambda *args: committed)
        self.patch(operation, 'enqueue_user', lambda *args, **kwargs: enqueued.append(args))

        handler = self.request({'operation': 'change_password', 'args': {'new_password': helpers.VALID_KEY}},
                               role='receiver', properties={'password_change_needed': True},
                               uri=b'https://globaleaks.org/api/user/operations')
        d = handler.put()
        d.cancel()
        yield self.assertFailure(d, CancelledError)

        committed.callback(b'upgraded key')

        self.assertEqual(handler.session.cc, b'upgraded key')
        self.assertNotIn('password_change_needed', handler.session.properties)
        self.assertEqual(enqueued, [(handler.session.user_tid, handler.session.user_id, b'upgraded key')])

    @inlineCallbacks
    def test_user_change_password_forced_skips_confirmation(self):
        # When a password change is forced (first login or password reset) the
        # session is flagged and the current credential is not required, as the
        # user may be recovering access through a reset token.
        NEW_KEY = GCE.derive_key(generateRandomPassword(20), helpers.VALID_SALT)

        yield self._test_operation_handler('change_password',
                                           {'new_password': NEW_KEY},
                                           properties={'password_change_needed': True})

    def test_user_get_recovery_key(self):
        return self._test_operation_handler('get_recovery_key')

    @inlineCallbacks
    def test_user_change_recovery_key(self):
        # The new recovery key restores the key of the user, the previous one not anymore
        def recovery_key(session):
            u = session.query(models.User).filter(models.User.id == self.dummyReceiver_1['id']).one()
            return u.crypto_bkp_key, u.crypto_rec_key, u.clicked_recovery_key

        def decode(key):
            return Base32Encoder.decode(key + b'=' * (-len(key) % 8))

        old_bkp_key, old_rec_key, _ = yield tw(recovery_key)
        old_key = GCE.asymmetric_decrypt_b64(helpers.USER_PRV_KEY, old_rec_key)

        new_key = decode((yield self._test_operation_handler('change_recovery_key')))
        self.assertNotEqual(new_key, old_key)

        bkp_key, rec_key, clicked_recovery_key = yield tw(recovery_key)
        self.assertTrue(clicked_recovery_key)
        self.assertEqual(GCE.asymmetric_decrypt_b64(helpers.USER_PRV_KEY, rec_key), new_key)
        self.assertEqual(GCE.symmetric_decrypt(new_key, Base64Encoder.decode(bkp_key)), helpers.USER_PRV_KEY)
        self.assertRaises(Exception, GCE.symmetric_decrypt, old_key, Base64Encoder.decode(bkp_key))

        # Viewing the recovery key does not change it
        self.assertEqual(decode((yield self._test_operation_handler('get_recovery_key'))), new_key)

    @inlineCallbacks
    def test_user_change_recovery_key_requires_the_password(self):
        # The change is confirmed with the password, also by a user having
        # the two factor authentication enabled
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        totp_secret = 'B6IZ6BEH6BMWDBZ2ND7PGAQN2GIBVOVX'

        def enable_2fa(session):
            session.query(models.User).filter(models.User.id == self.dummyReceiver_1['id']).update(
                {'two_factor_secret': totp_secret}, synchronize_session=False)

        yield tw(enable_2fa)

        totp = TOTP(Base32Encoder.decode(totp_secret), 6, SHA1(), 30, default_backend())  # noqa: S303 - SHA1 mandated by the TOTP standard (RFC 6238)
        token = base64.b64encode(totp.generate(time.time()).decode().encode('utf-16-le')).decode()

        yield self.assertFailure(self._test_operation_handler('change_recovery_key',
                                                              headers={'x-confirmation': token}),
                                 errors.InvalidAuthentication)

        yield self._test_operation_handler('change_recovery_key',
                                           headers={'x-confirmation': helpers.VALID_CONFIRMATION})

    def test_user_get_usernames(self):
        return self._test_operation_handler('get_users_names')

    def test_user_accepted_privacy_policy(self):
        return self._test_operation_handler('accepted_privacy_policy')

    @inlineCallbacks
    def test_reset_link_kept_when_the_password_change_fails(self):
        # Consumed only once the change is committed: a change refused (e.g.
        # reusing the current password) leaves the link to the user
        reset_token = 'b' * 64
        self.write_reset_token(reset_token, self.dummyReceiver_1['id'])
        token_path = os.path.join(self.state.settings.ramdisk_path, sha256(reset_token).decode())

        handler = self.request({'operation': 'change_password', 'args': {'new_password': helpers.VALID_KEY}},
                               role='receiver', properties={'reset_token': reset_token},
                               uri=b'https://globaleaks.org/api/user/operations')
        yield self.assertFailure(handler.put(), errors.PasswordReuseError)

        self.assertEqual(handler.session.properties.get('reset_token'), reset_token)
        self.assertTrue(os.path.exists(token_path))

    @inlineCallbacks
    def test_reset_link_kept_when_the_transaction_fails(self):
        # The change passes every check and fails at its end (the record of the
        # change): the transaction is rolled back and the link is left to the
        # user, to set the password again
        reset_token = 'c' * 64
        self.write_reset_token(reset_token, self.dummyReceiver_1['id'])
        token_path = os.path.join(self.state.settings.ramdisk_path, sha256(reset_token).decode())

        def fail(*args, **kwargs):
            raise RuntimeError('the change is not committed')

        self.patch(operation, 'db_log', fail)

        new_key = GCE.derive_key(generateRandomPassword(20), helpers.VALID_SALT)
        handler = self.request({'operation': 'change_password', 'args': {'new_password': new_key}},
                               role='receiver', properties={'reset_token': reset_token},
                               uri=b'https://globaleaks.org/api/user/operations')
        yield self.assertFailure(handler.put(), RuntimeError)

        self.assertEqual(handler.session.properties.get('reset_token'), reset_token)
        self.assertTrue(os.path.exists(token_path))

    @inlineCallbacks
    def test_reset_token_session_restricted_to_change_password(self):
        reset_token = 'a' * 64
        properties = {'reset_token': reset_token}

        # An operation other than the password change is not dispatched
        handler = self.request({'operation': 'get_users_names', 'args': {}},
                               role='receiver', properties=properties,
                               uri=b'https://globaleaks.org/api/user/operations')
        self.assertIsNone((yield handler.put()))

        # The password change itself remains available
        self.write_reset_token(reset_token, self.dummyReceiver_1['id'])

        new_key = GCE.derive_key(generateRandomPassword(20), helpers.VALID_SALT)
        handler = self.request({'operation': 'change_password', 'args': {'new_password': new_key}},
                               role='receiver', properties=properties,
                               uri=b'https://globaleaks.org/api/user/operations')
        yield handler.put()
