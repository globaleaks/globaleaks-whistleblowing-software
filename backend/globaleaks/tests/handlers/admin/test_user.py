import sqlite3

from nacl.encoding import Base64Encoder
from twisted.internet.defer import inlineCallbacks

from globaleaks import models
from globaleaks.handlers.admin import operation, user
from globaleaks.handlers.admin.context import db_associate_context_profiles
from globaleaks.handlers.admin.user_profile import db_create_user_profile, sync_contexts
from globaleaks.handlers.base import BaseHandler
from globaleaks.handlers.recipient import rtip
from globaleaks.handlers.user import serialize_user
from globaleaks.handlers.user.keys import db_share_site_keys
from globaleaks.models.config import db_set_config_variable
from globaleaks.orm import transact
from globaleaks.handlers.user import reset_password
from globaleaks.rest import errors
from globaleaks.sessions import Sessions
from globaleaks.settings import Settings
from globaleaks.tests import helpers
from globaleaks.utils.crypto import GCE


class TestSessionRevocationOnUpdate(helpers.TestInstanceHandler):
    _handler = user.UserInstance
    _test_desc = {
        'model': models.User,
        'create': user.create_user,
        'data': {
            'role': 'receiver',
            'name': 'Mario Rossi',
            'mail_address': 'receiver@theguardian.com',
            'language': 'en'
        }
    }

    def get_dummy_request(self):
        data = helpers.TestInstanceHandler.get_dummy_request(self)
        return data

    @inlineCallbacks
    def test_update_revokes_target_user_session(self):
        data = self.get_dummy_request()
        data = yield self._test_desc['create'](1, self.session, data, 'en')

        for k, v in self._test_desc['data'].items():
            data[k] = v

        # The target user holds an active session that must be revoked
        Sessions.new(1, data['id'], 1, 'receiver1', 'receiver')

        handler = self.request(data, role='admin')
        yield handler.put(data['id'])

        self.assertFalse(any(s.user_id == data['id'] for s in Sessions.values()))

    @inlineCallbacks
    def test_update_revokes_the_session_of_a_login_holding_the_lock(self):
        # A login holding the lock gives its session before the update can
        # write: the update waits for it and revokes the session after
        data = self.get_dummy_request()
        data = yield self._test_desc['create'](1, self.session, data, 'en')

        for k, v in self._test_desc['data'].items():
            data[k] = v

        db_write_lock = user.db_write_lock
        logins = []

        def login_meanwhile(session):
            Sessions.new(1, data['id'], 1, 'receiver', 'receiver')
            logins.append(data['id'])
            db_write_lock(session)

        self.patch(user, 'db_write_lock', login_meanwhile)

        handler = self.request(data, role='admin')
        yield handler.put(data['id'])

        self.assertEqual(logins, [data['id']])
        self.assertFalse(any(s.user_id == data['id'] for s in Sessions.values()))

    @inlineCallbacks
    def test_update_preserves_operator_own_session(self):
        data = self.get_dummy_request()
        data = yield self._test_desc['create'](1, self.session, data, 'en')

        for k, v in self._test_desc['data'].items():
            data[k] = v

        # An administrator editing their own record must stay logged in
        handler = self.request(data, role='admin', user_id=data['id'])
        yield handler.put(data['id'])

        self.assertTrue(any(s.user_id == data['id'] for s in Sessions.values()))

    @inlineCallbacks
    def test_delete_revokes_target_user_session(self):
        data = self.get_dummy_request()
        data = yield self._test_desc['create'](1, self.session, data, 'en')

        # The deleted user holds an active session that must be revoked
        Sessions.new(1, data['id'], 1, 'receiver1', 'receiver')

        handler = self.request(None, role='admin')
        yield handler.delete(data['id'])

        self.assertFalse(any(s.user_id == data['id'] for s in Sessions.values()))


class TestAdminCollection(helpers.TestCollectionHandler):
    _handler = user.UsersCollection
    _test_desc = {
        'model': models.User,
        'create': user.create_user,
        'data': {
            'role': 'admin',
            'name': 'Mario Rossi',
            'mail_address': 'admin@theguardian.com',
            'language': 'en',
            'send_activation_link': True
        }
    }

    def get_dummy_request(self):
        data = helpers.TestCollectionHandler.get_dummy_request(self)
        data['role'] = self._test_desc['data']['role']
        data['roles'] = [self._test_desc['data']['role']]
        return data


class TestActivationLink(helpers.TestHandlerWithPopulatedDB):
    _handler = user.UsersCollection

    @inlineCallbacks
    def test_the_key_of_the_activation_token_is_derived_before_taking_the_write_lock(self):
        # The derivation takes seconds, during which no other transaction could write
        locked = []

        def derive_tmp_key(token, salt):
            # Another connection can write only while the transaction has not written yet
            connection = sqlite3.connect(Settings.db_file_path, timeout=0)
            try:
                connection.execute('BEGIN IMMEDIATE')
                connection.rollback()
                locked.append(False)
            except sqlite3.OperationalError:
                locked.append(True)
            finally:
                connection.close()

            return operation.derive_tmp_key(token, salt)

        def db_generate_password_reset_token(session, u, token):
            tokens.append(token)
            return generate(session, u, token)

        tokens = []
        generate = user.db_generate_password_reset_token
        self.patch(user, 'derive_tmp_key', derive_tmp_key)
        self.patch(user, 'db_generate_password_reset_token', db_generate_password_reset_token)

        desc = self.get_dummy_user('receiver', 'activated')
        desc['password'] = ''
        desc['send_activation_link'] = True
        desc['profile'] = {}

        yield self.request(desc, role='admin').post()

        self.assertEqual(locked, [False])

        # The key derived in advance opens the key of the user at the activation
        result = yield reset_password.validate_password_reset(tokens[0], '', '')
        self.assertEqual(result['status'], 'success')


class TestAdminInstance(helpers.TestInstanceHandler):
    _handler = user.UserInstance
    _test_desc = {
        'model': models.User,
        'create': user.create_user,
        'data': {
            'role': 'admin',
            'mail_address': 'admin@theguardian.com',
            'language': 'en',
            'send_activation_link': True
        }
    }

    def get_dummy_request(self):
        data = helpers.TestInstanceHandler.get_dummy_request(self)
        data['role'] = self._test_desc['data']['role']
        data['roles'] = [self._test_desc['data']['role']]
        return data

    @inlineCallbacks
    def test_delete_requires_confirmation(self):
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        data = self.get_dummy_request()
        data = yield self._test_desc['create'](1, self.session, data, 'en')

        handler = self.request(None, role='admin')

        yield self.assertFailure(handler.delete(data['id']), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_delete_with_confirmation(self):
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        confirmation = helpers.VALID_CONFIRMATION

        data = self.get_dummy_request()
        data = yield self._test_desc['create'](1, self.session, data, 'en')

        handler = self.request(None, role='admin', headers={'x-confirmation': confirmation})

        yield handler.delete(data['id'])


class TestReceiverCollection(TestAdminCollection):
    _test_desc = {
        'model': models.User,
        'create': user.create_user,
        'data': {
            'role': 'receiver',
            'name': 'Mario Rossi',
            'mail_address': 'receiver@theguardian.com',
            'language': 'en',
            'send_activation_link': True
        }
    }


class TestReceiverInstance(TestAdminInstance):
    _test_desc = {
        'model': models.User,
        'create': user.create_user,
        'data': {
            'role': 'receiver',
            'name': 'Mario Rossi',
            'mail_address': 'receiver@theguardian.com',
            'language': 'en',
            'send_activation_link': True
        }
    }


class TestCustodianCollection(TestAdminCollection):
    _test_desc = {
        'model': models.User,
        'create': user.create_user,
        'data': {
            'role': 'custodian',
            'name': 'Mario Rossi',
            'mail_address': 'custodian@theguardian.com',
            'language': 'en',
            'send_activation_link': True
        }
    }


class TestCustodianInstance(TestAdminInstance):
    _test_desc = {
        'model': models.User,
        'create': user.create_user,
        'data': {
            'role': 'custodian',
            'mail_address': 'custodian@theguardian.com',
            'language': 'en'
        }
    }


class TestProtectedUserDeletion(helpers.TestHandlerWithPopulatedDB):
    # A freshly initialized database is required so that the protected_users
    # config row (added after the archived test database was generated) is
    # present and can be set.
    initialize_test_database_using_archived_db = False

    _handler = user.UserInstance

    @inlineCallbacks
    def test_delete_forbidden_for_protected_user(self):
        helpers.set_protected_users(1, [self.dummy_receiver_1['id']])

        handler = self.request(None, role='admin')

        yield self.assertFailure(handler.delete(self.dummy_receiver_1['id']),
                                 errors.ForbiddenOperation)

@transact
def get_profile_permissions(session, profile_id):
    return {p[0] for p in session.query(models.UserProfilePermission.permission)
                                 .filter(models.UserProfilePermission.profile_id == profile_id)}


@transact
def get_user_desc(session, username):
    u = session.query(models.User).filter(models.User.username == username).one()
    return u.id, u.profile_id, serialize_user(session, u, 'en')


@transact
def create_shared_profile(session):
    return db_create_user_profile(session, 1, {
        'name': 'Shared',
        'role': 'receiver',
        'roles': ['receiver'],
        'permissions': {'can_postpone_expiration': True}
    })['id']


@transact
def create_profile(session, tid, name, role, roles, permissions):
    return db_create_user_profile(session, tid, {
        'name': name,
        'role': role,
        'roles': roles,
        'permissions': permissions
    })['id']


class TestGrantEnforcement(helpers.TestHandlerWithPopulatedDB):
    """
    The operations on users and profiles are confined to the privilege of the
    """
    _handler = user.UsersCollection

    # An administrator confined to the sole management of the users
    scoped = {p: p == 'can_manage_users' for p in models.admin_permissions}

    def get_dummy_create_request(self, role):
        request = models.User().dict('en')
        request['role'] = role
        request['roles'] = [role]
        request['profile'] = {}
        request['name'] = 'Created User'
        request['mail_address'] = 'created@example.org'
        request['language'] = 'en'
        request['send_activation_link'] = False
        return request


class TestUserCloning(helpers.TestHandlerWithPopulatedDB):
    _handler = user.UserCloning

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()
        yield self.set_source_profile()

    @transact
    def set_source_profile(self, session):
        source = session.query(models.User).filter(models.User.id == self.dummy_receiver_1['id']).one()
        source.readonly = True
        source.forcefully_selected = True

        option = session.query(models.FieldOption) \
                        .filter(models.FieldOption.field_id == models.Field.id,
                                models.Field.tid == 1).first()
        option.trigger_receiver = [source.id]

    @transact
    def get_clone(self, session, user_id):
        clone = session.query(models.User).filter(models.User.id == user_id).one()
        source = session.query(models.User).filter(models.User.id == self.dummy_receiver_1['id']).one()

        def contexts(uid):
            return sorted(x[0] for x in session.query(models.ReceiverContext.context_id)
                                               .filter(models.ReceiverContext.receiver_id == uid))

        triggered = [o.id for o in session.query(models.FieldOption) if user_id in o.trigger_receiver]

        rtips = {}
        for rtip in session.query(models.ReceiverTip) \
                           .filter(models.ReceiverTip.receiver_id.in_([source.id, clone.id])):
            rtips.setdefault(rtip.receiver_id, {})[rtip.internaltip_id] = rtip.crypto_tip_prv_key

        return {
            'role': (clone.role, source.role),
            'shared_profile': source.profile_id != source.id,
            'profile_id': (clone.profile_id, source.profile_id),
            'permissions': (sorted(clone.permissions_list), sorted(source.permissions_list)),
            'settings': ([getattr(clone, k) for k in user.CLONED_USER_KEYS],
                         [getattr(source, k) for k in user.CLONED_USER_KEYS]),
            'contexts': (contexts(clone.id), contexts(source.id)),
            'triggered': triggered,
            'escrow_bkp1_key': clone.crypto_escrow_bkp1_key,
            'rtips': (rtips.get(clone.id, {}), rtips.get(source.id, {}))
        }

    @transact
    def bind_source_to_profile(self, session, keep_channel):
        """
        The source is created with a profile naming the channels it receives on, and then left
        on another channel only, or on none
        """
        source = session.query(models.User).filter(models.User.id == self.dummy_receiver_1['id']).one()

        profile_channels = [x[0] for x in session.query(models.ReceiverContext.context_id)
                                                 .filter(models.ReceiverContext.receiver_id == source.id)]

        profile = db_create_user_profile(session, 1, {'name': 'Profile1',
                                                      'role': 'receiver',
                                                      'roles': ['receiver'],
                                                      'contexts': profile_channels,
                                                      'permissions': {}})
        source.profile_id = profile['id']

        session.query(models.ReceiverContext).filter(models.ReceiverContext.receiver_id == source.id).delete()

        if not keep_channel:
            return None

        context = models.Context()
        context.tid = 1
        context.name = {'en': 'Channel3'}
        context.questionnaire_id = 'default'
        session.add(context)
        session.flush()

        session.add(models.ReceiverContext({'context_id': context.id, 'receiver_id': source.id, 'order': 0}))

        return context.id

    def clone_request(self, reports):
        return {
            'user_id': self.dummy_receiver_1['id'],
            'username': 'clone',
            'name': 'Clone',
            'mail_address': 'clone@example.org',
            'send_activation_link': False,
            'reports': reports
        }

    @inlineCallbacks
    def test_clone_takes_role_profile_channels_and_triggers(self):
        handler = self.request(self.clone_request(False), role='admin')
        response = yield handler.post()

        clone = yield self.get_clone(response['id'])
        self.assertEqual(response['name'], 'Clone')
        self.assertEqual(clone['role'][0], clone['role'][1])
        self.assertEqual(clone['permissions'][0], clone['permissions'][1])
        self.assertEqual(clone['settings'][0], clone['settings'][1])
        if clone['shared_profile']:
            self.assertEqual(clone['profile_id'][0], clone['profile_id'][1])
        else:
            self.assertEqual(clone['profile_id'][0], response['id'])
        self.assertTrue(clone['contexts'][1])
        self.assertEqual(clone['contexts'][0], clone['contexts'][1])
        self.assertEqual(len(clone['triggered']), 1)
        self.assertEqual(clone['rtips'][0], {})

    @inlineCallbacks
    def test_clone_takes_the_channels_of_the_source_and_not_of_its_profile(self):
        channel = yield self.bind_source_to_profile(True)

        handler = self.request(self.clone_request(False), role='admin')
        response = yield handler.post()

        clone = yield self.get_clone(response['id'])
        self.assertEqual(clone['profile_id'][0], clone['profile_id'][1])
        self.assertEqual(clone['contexts'], ([channel], [channel]))

    @inlineCallbacks
    def test_clone_of_a_source_on_no_channel_is_on_no_channel(self):
        yield self.bind_source_to_profile(False)

        handler = self.request(self.clone_request(False), role='admin')
        response = yield handler.post()

        clone = yield self.get_clone(response['id'])
        self.assertEqual(clone['contexts'], ([], []))

    @inlineCallbacks
    def test_clone_with_reports_reaches_the_reports_of_the_source(self):
        handler = self.request(self.clone_request(True), role='admin')
        response = yield handler.post()

        clone = yield self.get_clone(response['id'])
        clone_rtips, source_rtips = clone['rtips']
        self.assertTrue(source_rtips)
        self.assertEqual(set(clone_rtips), set(source_rtips))

        # The clone opens the reports with its own key, recovered here through the escrow
        clone_cc = GCE.asymmetric_decrypt(helpers.ESCROW_PRV_KEY, Base64Encoder.decode(clone['escrow_bkp1_key']))
        for itip_id, key in source_rtips.items():
            self.assertEqual(GCE.asymmetric_decrypt(clone_cc, Base64Encoder.decode(clone_rtips[itip_id])),
                             GCE.asymmetric_decrypt(helpers.USER_PRV_KEY, Base64Encoder.decode(key)))

    @inlineCallbacks
    def test_clone_with_reports_requires_escrow(self):
        handler = self.request(self.clone_request(True), role='admin')
        handler.session.ek = False
        yield self.assertFailure(handler.post(), errors.ForbiddenOperation)

        handler = self.request(self.clone_request(False), role='admin')
        handler.session.ek = False
        yield handler.post()


class TestProfileChannels(helpers.TestHandlerWithPopulatedDB):
    """
    The channels of a user profile are read only at the creation of an account
    """
    @transact
    def create_account_with_profile(self, session):
        context_id = session.query(models.Context.id).filter(models.Context.tid == 1).first()[0]

        profile = db_create_user_profile(session, 1, {'name': 'Profile1',
                                                      'role': 'receiver',
                                                      'roles': ['receiver'],
                                                      'contexts': [context_id],
                                                      'permissions': {}})

        account = user.db_create_user(session, 1, None, {
            'username': 'mario',
            'name': 'Mario',
            'description': '',
            'public_name': '',
            'role': 'receiver',
            'mail_address': 'mario@example.org',
            'profile_id': profile['id'],
            'send_activation_link': False,
            'language': 'en'
        }, 'en')

        return context_id, profile['id'], account.id

    @transact
    def channels_of(self, session, user_id):
        return [x[0] for x in session.query(models.ReceiverContext.context_id)
                                     .filter(models.ReceiverContext.receiver_id == user_id)]

    @transact
    def update_profile_channels(self, session, profile_id, contexts):
        profile = session.query(models.UserProfile).filter(models.UserProfile.id == profile_id).one()
        sync_contexts(session, profile, {'contexts': contexts})

    @transact
    def name_profile_on_channel(self, session, context_id):
        profile_id = db_create_user_profile(session, 1, {'name': 'Profile2',
                                                         'role': 'receiver',
                                                         'roles': ['receiver'],
                                                         'permissions': {}})['id']

        context = session.query(models.Context).filter(models.Context.id == context_id).one()
        db_associate_context_profiles(session, context, [profile_id])

        named = [x[0] for x in session.query(models.UserProfileContext.profile_id)
                                      .filter(models.UserProfileContext.context_id == context_id)]

        return profile_id, named

    @inlineCallbacks
    def test_an_account_starts_on_the_channels_of_its_profile(self):
        context_id, _, user_id = yield self.create_account_with_profile()

        channels = yield self.channels_of(user_id)
        self.assertEqual(channels, [context_id])

    @inlineCallbacks
    def test_a_change_of_the_profile_leaves_the_accounts_as_they_are(self):
        context_id, profile_id, user_id = yield self.create_account_with_profile()

        yield self.update_profile_channels(profile_id, [])

        channels = yield self.channels_of(user_id)
        self.assertEqual(channels, [context_id])

    @inlineCallbacks
    def test_a_channel_of_a_site_names_no_profile(self):
        context_id, _, _ = yield self.create_account_with_profile()

        profile_id, named = yield self.name_profile_on_channel(context_id)
        self.assertNotIn(profile_id, named)


class TestCustodianCloning(helpers.TestHandlerWithPopulatedDB):
    _handler = user.UserCloning

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()

        for rtip_desc in (yield self.get_rtips()):
            user_session = Sessions.new(1, rtip_desc['receiver_id'], 1, 'recipient', 'recipient', helpers.USER_PRV_KEY, '')
            yield rtip.create_identityaccessrequest(1, user_session, rtip_desc['id'], {'request_motivation': 'motivation'})

    @transact
    def get_requests(self, session, user_id):
        return {iarc.identityaccessrequest_id: iarc.crypto_tip_prv_key
                for iarc in session.query(models.IdentityAccessRequestCustodian)
                                   .filter(models.IdentityAccessRequestCustodian.custodian_id == user_id)}

    @transact
    def get_escrow_bkp1_key(self, session, user_id):
        return session.query(models.User.crypto_escrow_bkp1_key).filter(models.User.id == user_id).one()[0]

    @transact
    def login_custodian(self, session, user_id):
        custodian = session.query(models.User).filter(models.User.id == user_id).one()
        db_share_site_keys(session, 1, custodian, helpers.USER_PRV_KEY)

    def clone_request(self):
        return {
            'user_id': self.dummy_custodian['id'],
            'username': 'clone',
            'name': 'Clone',
            'mail_address': 'clone@example.org',
            'send_activation_link': False,
            'reports': False
        }

    @inlineCallbacks
    def assert_same_requests(self, clone_id, clone_cc):
        source_requests = yield self.get_requests(self.dummy_custodian['id'])
        clone_requests = yield self.get_requests(clone_id)
        self.assertTrue(source_requests)
        self.assertEqual(set(clone_requests), set(source_requests))

        for iar_id, key in source_requests.items():
            self.assertEqual(GCE.asymmetric_decrypt(clone_cc, Base64Encoder.decode(clone_requests[iar_id])),
                             GCE.asymmetric_decrypt(helpers.USER_PRV_KEY, Base64Encoder.decode(key)))

    @inlineCallbacks
    def test_clone_takes_the_requests_of_the_source_through_the_escrow(self):
        handler = self.request(self.clone_request(), role='admin')
        response = yield handler.post()

        bkp_key = yield self.get_escrow_bkp1_key(response['id'])
        clone_cc = GCE.asymmetric_decrypt(helpers.ESCROW_PRV_KEY, Base64Encoder.decode(bkp_key))
        yield self.assert_same_requests(response['id'], clone_cc)

    @inlineCallbacks
    def test_clone_takes_the_requests_at_the_login_of_another_custodian(self):
        handler = self.request(self.clone_request(), role='admin')
        handler.session.ek = False
        response = yield handler.post()

        self.assertEqual((yield self.get_requests(response['id'])), {})

        yield self.login_custodian(self.dummy_custodian['id'])

        bkp_key = yield self.get_escrow_bkp1_key(response['id'])
        clone_cc = GCE.asymmetric_decrypt(helpers.ESCROW_PRV_KEY, Base64Encoder.decode(bkp_key))
        yield self.assert_same_requests(response['id'], clone_cc)

    @inlineCallbacks
    def test_clone_takes_the_new_requests(self):
        handler = self.request(self.clone_request(), role='admin')
        handler.session.ek = False
        response = yield handler.post()

        # The reports requested in setUp hold a pending request, that keeps
        # another one from being issued: the new requests are on a new report
        requested = {rtip_desc['id'] for rtip_desc in (yield self.get_rtips())}
        yield self.perform_minimal_submission_actions()

        for rtip_desc in (yield self.get_rtips()):
            if rtip_desc['id'] in requested:
                continue

            requested.add(rtip_desc['id'])
            user_session = Sessions.new(1, rtip_desc['receiver_id'], 1, 'recipient', 'recipient', helpers.USER_PRV_KEY, '')
            yield rtip.create_identityaccessrequest(1, user_session, rtip_desc['id'], {'request_motivation': 'motivation'})

        self.assertTrue((yield self.get_requests(response['id'])))


class TestAnalystCloning(helpers.TestHandlerWithPopulatedDB):
    _handler = user.UserCloning

    @transact
    def get_stat_key(self, session, user_id):
        return session.query(models.User.crypto_global_stat_prv_key).filter(models.User.id == user_id).one()[0]

    @transact
    def get_escrow_bkp1_key(self, session, user_id):
        return session.query(models.User.crypto_escrow_bkp1_key).filter(models.User.id == user_id).one()[0]

    @transact
    def login(self, session, user_id):
        analyst = session.query(models.User).filter(models.User.id == user_id).one()
        db_share_site_keys(session, 1, analyst, helpers.USER_PRV_KEY)

    def clone_request(self):
        return {
            'user_id': self.dummy_analyst['id'],
            'username': 'clone',
            'name': 'Clone',
            'mail_address': 'clone@example.org',
            'send_activation_link': False,
            'reports': False
        }

    @transact
    def escrow_statistical_key(self, session):
        db_set_config_variable(session, 1, 'crypto_stat_prv_key',
                               Base64Encoder.encode(GCE.asymmetric_encrypt(helpers.ESCROW_PUB_KEY, helpers.STAT_PRV_KEY)))

    @inlineCallbacks
    def test_clone_takes_the_statistical_key_through_the_escrow(self):
        yield self.escrow_statistical_key()

        handler = self.request(self.clone_request(), role='admin')
        response = yield handler.post()

        self.assertTrue((yield self.get_stat_key(response['id'])))

    @inlineCallbacks
    def test_clone_takes_the_statistical_key_of_the_source_through_the_escrow(self):
        # The site keeps no escrow copy of the statistical key: the escrow opens that of the source
        handler = self.request(self.clone_request(), role='admin')
        response = yield handler.post()

        stat_key = yield self.get_stat_key(response['id'])
        bkp_key = yield self.get_escrow_bkp1_key(response['id'])
        clone_cc = GCE.asymmetric_decrypt(helpers.ESCROW_PRV_KEY, Base64Encoder.decode(bkp_key))
        self.assertEqual(GCE.asymmetric_decrypt(clone_cc, Base64Encoder.decode(stat_key)), helpers.STAT_PRV_KEY)

    @inlineCallbacks
    def test_clone_takes_the_statistical_key_at_the_login_of_another_analyst(self):
        handler = self.request(self.clone_request(), role='admin')
        handler.session.ek = False
        response = yield handler.post()

        self.assertFalse((yield self.get_stat_key(response['id'])))

        yield self.login(self.dummy_analyst['id'])

        self.assertTrue((yield self.get_stat_key(response['id'])))
