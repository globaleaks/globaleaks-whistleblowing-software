
from globaleaks import models
from globaleaks.handlers.admin import user as admin_user
from globaleaks.handlers.admin.operation import AdminOperationHandler
from globaleaks.handlers.base import BaseHandler
from globaleaks.jobs import delivery
from globaleaks.models.config import ConfigFactory, db_get_config_variable, db_set_config_variable
from globaleaks.orm import allow_key_change, tw, transact
from globaleaks.rest import errors
from globaleaks.sessions import Sessions
from globaleaks.tests import helpers

from twisted.internet import defer


@transact
def set_backup_config(session, tid, values):
    config = ConfigFactory(session, tid)
    for var_name, value in values.items():
        config.set_val(var_name, value)


@transact
def set_idp_id(session, user_id, idp_id):
    session.query(models.User).filter(models.User.id == user_id).one().idp_id = idp_id


@transact
def get_idp_id(session, user_id):
    return session.query(models.User).filter(models.User.id == user_id).one().idp_id


@transact
def get_backup_config(session, tid):
    config = ConfigFactory(session, tid)
    return {var_name: config.get_val(var_name)
            for var_name in ('backup_enabled', 'backup_time', 'backup_period', 'backup_retention')}


class TestAdminPasswordReset(helpers.TestHandlerWithPopulatedDB):
    _handler = AdminOperationHandler

class TestAdminResetSubmissions(helpers.TestHandlerWithPopulatedDB):
    _handler = AdminOperationHandler

    @defer.inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()
        yield delivery.Delivery().run()

    @defer.inlineCallbacks
    def test_put(self):
        yield self.test_model_count(models.InternalTip, 2)
        yield self.test_model_count(models.ReceiverTip, 4)
        yield self.test_model_count(models.InternalFile, 4)
        yield self.test_model_count(models.WhistleblowerFile, 8)
        yield self.test_model_count(models.Comment, 4)
        yield self.test_model_count(models.Mail, 0)

        data_request = {
            'operation': 'reset_submissions',
            'args': {}
        }

        handler = self.request(data_request, role='admin')

        yield handler.put()

        yield self.test_model_count(models.InternalTip, 0)
        yield self.test_model_count(models.ReceiverTip, 0)
        yield self.test_model_count(models.InternalFile, 0)
        yield self.test_model_count(models.WhistleblowerFile, 0)
        yield self.test_model_count(models.Comment, 0)
        yield self.test_model_count(models.Mail, 0)

    def test_put_on_secondary_tenant_is_forbidden(self):
        # Resetting the submissions is restricted to root tenant administrators
        # (or root administrators acting through a management session).
        data_request = {
            'operation': 'reset_submissions',
            'args': {}
        }

        handler = self.request(data_request, role='admin', tid=2)

        return self.assertFailure(handler.put(), errors.ForbiddenOperation)

    def test_put_on_secondary_tenant_with_management_session(self):
        # A root administrator operating on a secondary tenant through a
        # management session is allowed to reset its submissions.
        data_request = {
            'operation': 'reset_submissions',
            'args': {}
        }

        handler = self.request(data_request, role='admin', tid=2,
                               properties={'management_session': True})

        return handler.put()


class TestAdminOperations(helpers.TestHandlerWithPopulatedDB):
    _handler = AdminOperationHandler

    def _test_operation_handler(self, operation, args=None, tid=1, properties=None, headers=None):
        data_request = {
            'operation': operation,
            'args': args if args is not None else {}
        }

        handler = self.request(data_request, role='admin', tid=tid, properties=properties, headers=headers)

        return handler.put()

    def test_admin_set_hostname(self):
        return self._test_operation_handler('set_hostname',
                                           {'value': 'www.nsa.gov'})

    @defer.inlineCallbacks
    def test_admin_set_hostname_refused_while_https_is_enabled(self):
        def enable_https(session):
            ConfigFactory(session, 1).set_val('https_enabled', True)

        yield tw(enable_https)
        yield self.assertFailure(self._test_operation_handler('set_hostname', {'value': 'www.nsa.gov'}),
                                 errors.ForbiddenOperation)
        self.assertNotEqual((yield tw(db_get_config_variable, 1, 'hostname')), 'www.nsa.gov')

    def test_admin_set_hostname_invalid_because_used(self):
        return self.assertFailure(self._test_operation_handler('set_hostname',
                                                               {'value': 'www.gov.il'}),
                                  errors.InputValidationError),

    def test_admin_set_hostname_invalid_because_subdomain_of_other_tenant(self):
        # The hostname derived from the subdomain of tenant 2 is reserved
        return self.assertFailure(self._test_operation_handler('set_hostname',
                                                               {'value': 'tenant-2.example.org'}),
                                  errors.InputValidationError)

    @defer.inlineCallbacks
    def test_admin_set_hostname_valid_subdomain_of_root_tenant_hostname(self):
        yield self._test_operation_handler('set_hostname',
                                           {'value': 'sub.www.state.gov'},
                                           tid=2,
                                           properties={'management_session': True})

        value = yield tw(db_get_config_variable, 2, 'hostname')
        self.assertEqual(value, 'sub.www.state.gov')

    def test_admin_set_hostname_invalid_because_onion(self):
        return self.assertFailure(self._test_operation_handler('set_hostname',
                                                               {'value': 'vlltmarak3cn67bu32gq356azn2gkjl5seytdhotpa5uhofejlbeemqd.onion'}),
                                  errors.InputValidationError)

    def test_admin_set_hostname_invalid_because_localhost(self):
        return self.assertFailure(self._test_operation_handler('set_hostname',
                                                               {'value': 'localhost'}),
                                  errors.InputValidationError)

    def test_admin_test_mail(self):
        return self._test_operation_handler('test_mail')

    def test_admin_set_user_password(self):
        # Setting a user's password is a sensitive operation that requires the
        # operator to confirm with their own credential (password or 2FA).
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        confirmation = helpers.VALID_CONFIRMATION

        return self._test_operation_handler('set_user_password',
                                           {'user_id': self.dummyReceiver_1['id'],
                                            'password': helpers.VALID_KEY},
                                           headers={'x-confirmation': confirmation})

    @defer.inlineCallbacks
    def test_admin_set_user_password_refuses_what_is_not_a_key(self):
        # Not a key derived by the client: refused, and not an error
        for password in ['', 'YWJj', 5]:
            yield self.assertFailure(self._test_operation_handler('set_user_password',
                                                                  {'user_id': self.dummyReceiver_1['id'],
                                                                   'password': password}),
                                     errors.InputValidationError)

    def test_admin_set_user_password_requires_confirmation(self):
        # Without a valid confirmation of the operator's credential the
        # operation must be rejected.
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        return self.assertFailure(self._test_operation_handler('set_user_password',
                                                               {'user_id': self.dummyReceiver_1['id'],
                                                                'password': helpers.VALID_KEY}),
                                  errors.InvalidAuthentication)

    def test_admin_disable_2fa(self):
        return self._test_operation_handler('disable_2fa',
                                           {'value': self.dummyReceiver_1['id']})

    def test_admin_send_password_reset_email(self):
        # Issuing a password reset link is a sensitive operation that requires
        # the operator to confirm with their own credential (password or 2FA).
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        confirmation = helpers.VALID_CONFIRMATION

        return self._test_operation_handler('send_password_reset_email',
                                           {'value': self.dummyReceiver_1['id']},
                                           headers={'x-confirmation': confirmation})

    def test_admin_send_password_reset_email_requires_confirmation(self):
        # Without a valid confirmation of the operator's credential the
        # operation must be rejected.
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        return self.assertFailure(self._test_operation_handler('send_password_reset_email',
                                                               {'value': self.dummyReceiver_1['id']}),
                                  errors.InvalidAuthentication)

    def test_admin_send_password_reset_email_skips_confirmation_in_management_session(self):
        # A root administrator operating on a secondary tenant through a
        # management session is exempted from step-up confirmation when issuing
        # a password reset link: the operation succeeds without any
        # x-confirmation header.
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        return self._test_operation_handler('send_password_reset_email',
                                           {'value': self.dummyReceiver_1['id']},
                                           tid=2,
                                           properties={'management_session': True})

    @defer.inlineCallbacks
    def test_admin_reset_idp_binding(self):
        yield set_idp_id(self.dummyReceiver_1['id'], 'subject1')

        yield self._test_operation_handler('reset_idp_binding',
                                           {'value': self.dummyReceiver_1['id']})

        # The account is bound again on its next authentication
        idp_id = yield get_idp_id(self.dummyReceiver_1['id'])
        self.assertEqual(idp_id, '')

    def test_admin_enable_encryption(self):
        return self._test_operation_handler('enable_encryption')

    @defer.inlineCallbacks
    def test_admin_enable_encryption_on_a_secondary_tenant_requires_the_one_of_the_root_tenant(self):
        def set_encryption(session, tid, value):
            ConfigFactory(session, tid).set_val('encryption', value)

        yield tw(set_encryption, 1, False)
        yield tw(set_encryption, 2, False)
        yield self.assertFailure(self._test_operation_handler('enable_encryption', tid=2), errors.ForbiddenOperation)
        self.assertFalse((yield tw(db_get_config_variable, 2, 'encryption')))

        yield tw(set_encryption, 1, True)
        yield self._test_operation_handler('enable_encryption', tid=2)
        self.assertTrue((yield tw(db_get_config_variable, 2, 'encryption')))

    @defer.inlineCallbacks
    def disable_the_escrow_of_the_secondary_tenants(self):
        # The escrow of the root tenant is disabled only after theirs
        for tid in (2, 3):
            yield self._test_operation_handler('toggle_escrow', tid=tid)

    @defer.inlineCallbacks
    def test_admin_toggle_escrow(self):
        # double toggle is needed to test disabling and enabling
        yield self.disable_the_escrow_of_the_secondary_tenants()
        yield self._test_operation_handler('toggle_escrow')
        yield self._test_operation_handler('toggle_escrow')

    @defer.inlineCallbacks
    def test_admin_toggle_escrow_requires_the_escrow_key(self):
        # An operator not holding the escrow key cannot disable it
        escrow = yield tw(db_get_config_variable, 1, 'crypto_escrow_pub_key')
        if not escrow:
            yield self._test_operation_handler('toggle_escrow')

        handler = self.request({'operation': 'toggle_escrow', 'args': {}}, role='admin')
        handler.session.ek = False
        yield self.assertFailure(handler.put(), errors.ForbiddenOperation)

    @defer.inlineCallbacks
    def test_admin_toggle_escrow_requires_the_current_key(self):
        # The escrow backup is not written with a key of the session not
        # matching the key of the user (e.g. upgraded by another session)
        escrow = yield tw(db_get_config_variable, 1, 'crypto_escrow_pub_key')
        if escrow:
            yield self.disable_the_escrow_of_the_secondary_tenants()
            yield self._test_operation_handler('toggle_escrow')

        handler = self.request({'operation': 'toggle_escrow', 'args': {}}, role='admin')
        handler.session.cc = helpers.GCE_orig_generate_keypair()[0]
        yield self.assertFailure(handler.put(), errors.ForbiddenOperation)
        self.assertEqual((yield tw(db_get_config_variable, 1, 'crypto_escrow_pub_key')), '')

    @defer.inlineCallbacks
    def test_admin_credentials_operations_require_the_escrow_key(self):
        # An operator not holding the escrow key cannot set the password of a
        # user having a key: also with the encryption disabled, as the user may
        # still have a key
        for encryption in [True, False]:
            self.state.tenants[1].cache.encryption = encryption
            handler = self.request({'operation': 'set_user_password',
                                    'args': {'user_id': self.dummyReceiver_1['id'], 'password': helpers.VALID_KEY}},
                                   role='admin', headers={'x-confirmation': helpers.VALID_CONFIRMATION})
            handler.session.ek = False
            yield self.assertFailure(handler.put(), errors.ForbiddenOperation)

    @defer.inlineCallbacks
    def test_password_reset_link_without_the_escrow_key(self):
        # The link is sent also by an operator not holding the escrow key, to a
        # user having a key: no temporary key is set and the user resets the
        # password with the recovery key
        handler = self.request({'operation': 'send_password_reset_email',
                                'args': {'value': self.dummyReceiver_1['id']}}, role='admin')
        handler.session.ek = False
        yield handler.put()

    @defer.inlineCallbacks
    def test_admin_credentials_operations_refused_without_a_recoverable_key(self):
        # Refused, and not failing, when the key of the user cannot be
        # recovered: its escrow backup is missing, or the session of the
        # operator holds a key that no longer opens its escrow key
        def clear_escrow_backups(session):
            with allow_key_change(session):
                session.query(models.User).filter(models.User.id == self.dummyReceiver_1['id']).update(
                    {'crypto_escrow_bkp1_key': '', 'crypto_escrow_bkp2_key': ''}, synchronize_session=False)

        operations = [('set_user_password', {'user_id': self.dummyReceiver_1['id'], 'password': helpers.VALID_KEY}),
                      ('send_password_reset_email', {'value': self.dummyReceiver_1['id']})]

        for operation, args in operations:
            handler = self.request({'operation': operation, 'args': args}, role='admin',
                                   headers={'x-confirmation': helpers.VALID_CONFIRMATION})
            handler.session.cc = helpers.GCE_orig_generate_keypair()[0]
            yield self.assertFailure(handler.put(), errors.ForbiddenOperation)

        yield tw(clear_escrow_backups)

        for operation, args in operations:
            handler = self.request({'operation': operation, 'args': args}, role='admin',
                                   headers={'x-confirmation': helpers.VALID_CONFIRMATION})
            yield self.assertFailure(handler.put(), errors.ForbiddenOperation)

    @transact
    def admin_of_the_tenant(self, session, tid):
        return session.query(models.User.id).filter(models.User.tid == tid, models.User.role == 'admin').first()[0]

    @defer.inlineCallbacks
    def test_admin_toggle_escrow_on_secondary_tenant_requires_the_root_escrow(self):
        # The escrow key of a secondary tenant is held also by the escrow key
        # of the root tenant: without it, it is not enabled, neither by an
        # operator of the root tenant nor by one of the tenant
        yield self.disable_the_escrow_of_the_secondary_tenants()
        yield self._test_operation_handler('toggle_escrow')
        self.assertEqual((yield tw(db_get_config_variable, 1, 'crypto_escrow_pub_key')), '')

        admin_id = yield self.admin_of_the_tenant(2)
        for user_id in (None, admin_id):
            handler = self.request({'operation': 'toggle_escrow', 'args': {}}, role='admin', tid=2, user_id=user_id)
            yield self.assertFailure(handler.put(), errors.ForbiddenOperation)
            self.assertEqual((yield tw(db_get_config_variable, 2, 'crypto_escrow_pub_key')), '')

        # Enabled on the root tenant, it is enabled and held through it
        yield self._test_operation_handler('toggle_escrow')
        handler = self.request({'operation': 'toggle_escrow', 'args': {}}, role='admin', tid=2, user_id=admin_id)
        yield handler.put()
        self.assertTrue((yield tw(db_get_config_variable, 2, 'crypto_escrow_prv_key')))

    @defer.inlineCallbacks
    def test_admin_disabling_the_root_escrow_is_refused_while_a_secondary_tenant_has_an_escrow(self):
        yield self._test_operation_handler('toggle_escrow', tid=2)

        # The tenant 3 still has its escrow
        yield self.assertFailure(self._test_operation_handler('toggle_escrow'), errors.ForbiddenOperation)
        self.assertTrue((yield tw(db_get_config_variable, 1, 'crypto_escrow_pub_key')))
        self.assertTrue((yield tw(db_get_config_variable, 3, 'crypto_escrow_prv_key')))

        yield self._test_operation_handler('toggle_escrow', tid=3)
        yield self._test_operation_handler('toggle_escrow')
        self.assertEqual((yield tw(db_get_config_variable, 1, 'crypto_escrow_pub_key')), '')

    @defer.inlineCallbacks
    def test_admin_of_the_root_tenant_keeps_a_holder_of_the_escrow_key_of_a_secondary_tenant(self):
        # The escrow key of the tenant 2 enabled by its own operators before
        # the one of the root tenant: only its users hold it
        def holders(session, root_copy=None):
            if root_copy is not None:
                ConfigFactory(session, 2).set_val('crypto_escrow_prv_key', root_copy)

            return [x for x, in session.query(models.User.id).filter(models.User.tid == 2,
                                                                     models.User.crypto_escrow_prv_key != '')]

        root_copy = yield tw(db_get_config_variable, 2, 'crypto_escrow_prv_key')
        self.assertTrue(root_copy)

        users = yield tw(holders, '')
        self.assertTrue(users)

        for user_id in users[:-1]:
            yield self._test_operation_handler('toggle_user_escrow', {'value': user_id}, tid=2)

        # The last holder is neither revoked nor deleted by an operator of the root tenant
        yield self.assertFailure(self._test_operation_handler('toggle_user_escrow', {'value': users[-1]}, tid=2),
                                 errors.ForbiddenOperation)

        session = Sessions.new(2, self.dummyAdmin['id'], 1, 'admin', helpers.USER_PRV_KEY, True)
        yield self.assertFailure(tw(admin_user.db_delete_user, 2, session, users[-1]), errors.ForbiddenOperation)

        self.assertEqual((yield tw(holders)), users[-1:])

        # Held also through the escrow key of the root tenant, it is revoked
        yield tw(holders, root_copy)
        yield self._test_operation_handler('toggle_user_escrow', {'value': users[-1]}, tid=2)
        self.assertEqual((yield tw(holders)), [])

    @defer.inlineCallbacks
    def test_admin_of_the_root_tenant_grants_no_escrow_key_it_does_not_hold(self):
        # The escrow key of the tenant 2 is not held by the root tenant: the
        # key of a user cannot be granted from it, and is refused
        def holder(session):
            return session.query(models.User.id).filter(models.User.tid == 2,
                                                        models.User.crypto_escrow_prv_key != '').first()[0]

        def forget_root_copy(session):
            ConfigFactory(session, 2).set_val('crypto_escrow_prv_key', '')

        user_id = yield tw(holder)
        yield self._test_operation_handler('toggle_user_escrow', {'value': user_id}, tid=2)

        yield tw(forget_root_copy)
        yield self.assertFailure(self._test_operation_handler('toggle_user_escrow', {'value': user_id}, tid=2),
                                 errors.ForbiddenOperation)

    @defer.inlineCallbacks
    def test_admin_toggle_escrow_on_secondary_tenant(self):
        # double toggle is needed to test disabling and enabling
        yield self._test_operation_handler('toggle_escrow', tid=2)
        yield self._test_operation_handler('toggle_escrow', tid=2)

        # The escrow key of the secondary tenant does not hold the key of the
        # operator of the root tenant enabling it: its holders would recover it
        def get_escrow(session):
            user = session.query(models.User).filter(models.User.id == self.dummyAdmin['id']).one()
            return user.tid, user.crypto_escrow_bkp2_key, db_get_config_variable(session, 2, 'crypto_escrow_pub_key')

        tid, bkp2_key, escrow_pub_key = yield tw(get_escrow)
        self.assertEqual(tid, 1)
        self.assertTrue(escrow_pub_key)
        self.assertEqual(bkp2_key, '')

    @defer.inlineCallbacks
    def test_admin_toggle_user_escrow_on_a_user(self):
        # double toggle is needed to test disabling and enabling
        yield self._test_operation_handler('toggle_user_escrow', {'value': self.dummyReceiver_1['id']})
        yield self._test_operation_handler('toggle_user_escrow', {'value': self.dummyReceiver_1['id']})

    def test_admin_toggle_user_escrow_prevents_auto_revocation(self):
        return self.assertFailure(self._test_operation_handler('toggle_user_escrow',
                                                               {'value': self.dummyAdmin['id']}),
                                  errors.InputValidationError)

    def test_admin_reset_templates(self):
        return self._test_operation_handler('reset_templates')

    def test_admin_reset_onion_private_key(self):
        return self._test_operation_handler('reset_onion_private_key')

    def test_admin_enable_user_permission_file_upload(self):
        return self._test_operation_handler('enable_user_permission_file_upload')

    @defer.inlineCallbacks
    def test_admin_reset_backups(self):
        yield set_backup_config(1, {
            'backup_enabled': True,
            'backup_time': '10:00',
            'backup_period': 12,
            'backup_retention': 30
        })

        yield self._test_operation_handler('reset_backups')

        config = yield get_backup_config(1)
        self.assertEqual(config, {
            'backup_enabled': False,
            'backup_time': '02:00',
            'backup_period': 24,
            'backup_retention': 7
        })

    def test_admin_reset_backups_forbidden_on_secondary_tenant(self):
        return self.assertFailure(self._test_operation_handler('reset_backups', tid=2),
                                  errors.ForbiddenOperation)


class TestAdminProtectedUsers(helpers.TestHandlerWithPopulatedDB):
    # A freshly initialized database is required so that the protected_users
    # config row (added after the archived test database was generated) is
    # present and can be set.
    initialize_test_database_using_archived_db = False

    _handler = AdminOperationHandler

    def _test_operation_handler(self, operation, args=None):
        data_request = {
            'operation': operation,
            'args': args if args is not None else {}
        }

        handler = self.request(data_request, role='admin')

        return handler.put()

    @defer.inlineCallbacks
    def test_set_user_password_forbidden_for_protected_user(self):
        # Setting the password of a protected user must be forbidden
        helpers.set_protected_users(1, [self.dummyReceiver_1['id']])

        yield self.assertFailure(self._test_operation_handler('set_user_password',
                                                             {'user_id': self.dummyReceiver_1['id'],
                                                              'password': helpers.VALID_KEY}),
                                 errors.ForbiddenOperation)

    @defer.inlineCallbacks
    def test_send_password_reset_email_forbidden_for_protected_user(self):
        # Issuing a password reset link to a protected user must be forbidden
        helpers.set_protected_users(1, [self.dummyReceiver_1['id']])

        yield self.assertFailure(self._test_operation_handler('send_password_reset_email',
                                                             {'value': self.dummyReceiver_1['id']}),
                                 errors.ForbiddenOperation)