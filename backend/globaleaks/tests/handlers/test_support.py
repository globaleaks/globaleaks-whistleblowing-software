from nacl.encoding import Base64Encoder
from twisted.internet.defer import inlineCallbacks

from globaleaks import models
from globaleaks.handlers import support
from globaleaks.handlers.admin.notification import db_get_notification
from globaleaks.handlers.admin.tenant import create_and_initialize
from globaleaks.handlers.admin.user import create_user, db_update_user
from globaleaks.handlers.user.keys import db_share_site_keys
from globaleaks.models.config import ConfigFactory
from globaleaks.orm import allow_key_change, transact, tw
from globaleaks.rest import errors
from globaleaks.sessions import Session
from globaleaks.tests import helpers
from globaleaks.utils.crypto import GCE


@transact
def queued_mails(session):
    return [(mail.subject, mail.body) for mail in session.query(models.Mail).order_by(models.Mail.creation_date)]


class TestSupport(helpers.TestHandlerWithPopulatedDB):
    """
    The support keys implement the same hierarchy of the escrow keys:
    """
    _handler = support.SupportHandler

    # the archived database fixture does not carry the support schema yet
    initialize_test_database_using_archived_db = False

    @inlineCallbacks
    def setUp(self):
        # The test suite mocks key generation with a single fixed keypair:
        # the hierarchy is only meaningful when every key is distinct.
        GCE.generate_keypair = helpers.GCE_orig_generate_keypair

        yield helpers.TestHandlerWithPopulatedDB.setUp(self)

        self.root_admin = yield self.get_administrator(1)
        self.tenant_admin = yield self.get_administrator(2)

    def tearDown(self):
        GCE.generate_keypair = helpers.mock_gce_generate_keypair

        return helpers.TestHandlerWithPopulatedDB.tearDown(self)

    #
    # Helpers
    #

    @staticmethod
    def user_cc(user):
        """
        Return the private key of a user created with the test password
        """
        return GCE.symmetric_decrypt(helpers.USER_KEY, Base64Encoder.decode(user.crypto_prv_key))

    @transact
    def get_administrator(self, session, tid):
        """
        Return an administrator of the tenant along with its own private key
        """
        user = session.query(models.User) \
                      .filter(models.User.tid == tid,
                              models.User.role == 'admin') \
                      .first()

        return {'id': user.id, 'cc': self.user_cc(user)}

    @transact
    def drop_user_keypair(self, session, user_id):
        """
        Bring the account back to the state of one that has not completed its
        """
        user = session.query(models.User).filter(models.User.id == user_id).one()
        with allow_key_change(session):
            user.crypto_pub_key = ''
            user.crypto_prv_key = ''

    @transact
    def bind_idp_identity(self, session, user_id, subject):
        """
        Bind an identity of the identity provider to the account, as the login
        """
        user = session.query(models.User).filter(models.User.id == user_id).one()
        user.idp_id = subject

    @transact
    def get_support_public_key(self, session, tid):
        return support.get_support_config(session, tid, 'crypto_support_pub_key')

    @transact
    def get_user_support_key(self, session, tid, user_id):
        """
        Return the support key held by the user, unwrapped with its own key
        """
        user = session.query(models.User).filter(models.User.id == user_id).one()

        return support.decrypt_private_key(self.user_cc(user),
                                           user.crypto_support_prv_key,
                                           support.get_support_config(session, tid, 'crypto_support_pub_key'))

    @transact
    def get_user_cc(self, session, user_id):
        """
        Return the private key of the account, as its own session holds it
        """
        return self.user_cc(session.query(models.User).filter(models.User.id == user_id).one())

    @transact
    def get_users_holding_key(self, session, tid):
        """
        Return the users whose stored support key opens the key of the tenant
        """
        support_public_key = support.get_support_config(session, tid, 'crypto_support_pub_key')

        ret = []
        for user in session.query(models.User).filter(models.User.crypto_support_prv_key != ''):
            if support.decrypt_private_key(self.user_cc(user), user.crypto_support_prv_key, support_public_key) is not None:
                ret.append((user.tid, user.role))

        return sorted(ret)

    @transact
    def get_tenant_wrapped_key(self, session, tid, root_support_private_key):
        """
        Unwrap the tenant support key stored in the tenant configuration
        """
        return support.decrypt_private_key(root_support_private_key,
                                           support.get_support_config(session, tid, 'crypto_support_prv_key'),
                                           support.get_support_config(session, tid, 'crypto_support_pub_key'))

    @transact
    def get_storage(self, session, support_request_id):
        support_request = session.query(models.SupportRequest) \
                                 .filter(models.SupportRequest.id == support_request_id).one()

        message = session.query(models.SupportMessage) \
                         .filter(models.SupportMessage.support_request_id == support_request.id).one()

        return {
            'crypto_prv_key': support_request.crypto_prv_key,
            'root_crypto_prv_key': support_request.root_crypto_prv_key,
            'crypto_author_prv_key': support_request.crypto_author_prv_key,
            'mail_address': support_request.mail_address,
            'content': message.content,
            'mails': [mail.body for mail in session.query(models.Mail)]
        }

    def admin_session(self, tid=1, admin=None):
        """
        Session of an administrator of the tenant tid
        """
        admin = admin if admin is not None else self.root_admin

        return Session(tid, admin['id'], tid, 'admin', 'admin', admin['cc'],
                       permissions={p: True for p in models.admin_permissions})

    def root_management_session(self, tid):
        """
        Session of a root administrator managing the secondary tenant tid
        """
        return Session(tid, self.root_admin['id'], 1, 'admin', 'admin', self.root_admin['cc'],
                       permissions={p: True for p in models.admin_permissions})

    def new_user_desc(self, role, username):
        desc = self.get_dummy_user(role, username)
        desc.pop('id')
        return desc

    #
    # 1. The support key of a tenant is granted to the administrator created by the wizard
    #
    @inlineCallbacks
    def test_wizard_administrator_holds_the_tenant_support_key(self):
        support_public_key = yield self.get_support_public_key(2)
        support_private_key = yield self.get_user_support_key(2, self.tenant_admin['id'])

        self.assertTrue(support_public_key)
        self.assertIsNotNone(support_private_key)
        self.assertTrue(support.private_key_matches_public(support_private_key, support_public_key))

    #
    # 2. The support key is handed over to every administrator created afterwards
    #
    @inlineCallbacks
    def test_support_key_is_granted_to_every_new_administrator(self):
        root_support_private_key = yield self.get_user_support_key(1, self.root_admin['id'])

        new_admin = yield create_user(1, self.admin_session(), self.new_user_desc('admin', 'admin2'), 'en')
        new_receiver = yield create_user(1, self.admin_session(), self.new_user_desc('receiver', 'receiver3'), 'en')

        admin_key = yield self.get_user_support_key(1, new_admin['id'])
        receiver_key = yield self.get_user_support_key(1, new_receiver['id'])

        self.assertEqual(admin_key, root_support_private_key)
        self.assertIsNone(receiver_key)

    @transact
    def drop_user_support_key(self, session, user_id):
        session.query(models.User).filter(models.User.id == user_id).one().crypto_support_prv_key = ''

    @transact
    def share_site_keys(self, session, tid, user_id, cc):
        user = session.query(models.User).filter(models.User.id == user_id).one()
        db_share_site_keys(session, tid, user, cc)

    @inlineCallbacks
    def test_support_key_is_handed_over_by_any_administrator_holding_it(self):
        # As at the login or at the change of the password of an administrator holding the key
        root_support_private_key = yield self.get_user_support_key(1, self.root_admin['id'])

        new_admin = yield create_user(1, self.admin_session(), self.new_user_desc('admin', 'admin2'), 'en')
        yield self.drop_user_support_key(new_admin['id'])
        self.assertIsNone((yield self.get_user_support_key(1, new_admin['id'])))

        yield self.share_site_keys(1, self.root_admin['id'], self.root_admin['cc'])

        self.assertEqual((yield self.get_user_support_key(1, new_admin['id'])), root_support_private_key)

    #
    # 3. The key of a secondary tenant is created with the tenant and wrapped to the root key
    #
    @inlineCallbacks
    def test_secondary_tenant_key_is_wrapped_to_the_root_key(self):
        root_support_private_key = yield self.get_user_support_key(1, self.root_admin['id'])

        tenant = yield create_and_initialize({'name': 'tenant-4', 'active': True, 'subdomain': 'tenant4', 'profile': 'default'})

        support_public_key = yield self.get_support_public_key(tenant['id'])
        support_private_key = yield self.get_tenant_wrapped_key(tenant['id'], root_support_private_key)

        self.assertTrue(support_public_key)
        self.assertIsNotNone(support_private_key)
        self.assertTrue(support.private_key_matches_public(support_private_key, support_public_key))

    #
    # 4. A root administrator reads the requests of every tenant
    #
    @inlineCallbacks
    def test_root_administrator_reads_the_requests_of_every_tenant(self):
        yield support.create_support_request(1, None, 'root@example.org', 'Root request')
        yield support.create_support_request(2, None, 'tenant2@example.org', 'Tenant 2 request')
        yield support.create_support_request(3, None, 'tenant3@example.org', 'Tenant 3 request')

        support_requests = yield support.get_admin_support_requests(1, self.admin_session())

        self.assertEqual(len(support_requests), 3)
        self.assertEqual(sorted(support_request['messages'][0]['content'] for support_request in support_requests),
                         ['Root request', 'Tenant 2 request', 'Tenant 3 request'])

    #
    # 5. The key of a secondary tenant is granted to its administrators, whoever creates them
    #
    @inlineCallbacks
    def test_secondary_tenant_key_is_granted_to_its_administrators(self):
        support_private_key = yield self.get_user_support_key(2, self.tenant_admin['id'])

        created_by_root = yield create_user(2, self.root_management_session(2), self.new_user_desc('admin', 'admin4'), 'en')
        created_by_tenant = yield create_user(2, self.admin_session(2, self.tenant_admin), self.new_user_desc('admin', 'admin5'), 'en')

        key_created_by_root = yield self.get_user_support_key(2, created_by_root['id'])
        key_created_by_tenant = yield self.get_user_support_key(2, created_by_tenant['id'])

        self.assertEqual(key_created_by_root, support_private_key)
        self.assertEqual(key_created_by_tenant, support_private_key)

    #
    # 6. The key of a secondary tenant is never handed over to the users of the root tenant
    #
    @inlineCallbacks
    def test_secondary_tenant_key_is_never_granted_to_root_tenant_users(self):
        yield create_user(2, self.root_management_session(2), self.new_user_desc('admin', 'admin6'), 'en')
        yield create_user(1, self.admin_session(), self.new_user_desc('admin', 'admin7'), 'en')

        holders = yield self.get_users_holding_key(2)

        self.assertTrue(holders)
        self.assertEqual([tid for tid, _ in holders], [2] * len(holders))

    #
    # 7. The key of a secondary tenant is held by the administrators of that tenant only
    #
    @inlineCallbacks
    def test_secondary_tenant_key_is_held_by_its_administrators_only(self):
        demoted = yield create_user(2, self.admin_session(2, self.tenant_admin), self.new_user_desc('admin', 'admin8'), 'en')

        holders = yield self.get_users_holding_key(2)
        self.assertEqual(sorted(holders), [(2, 'admin'), (2, 'admin')])

        request = dict(demoted)
        request['role'] = 'receiver'
        request['roles'] = ['receiver']
        yield tw(db_update_user, 2, self.admin_session(2, self.tenant_admin), demoted['id'], request, 'en')

        holders = yield self.get_users_holding_key(2)
        self.assertEqual(holders, [(2, 'admin')])

    #
    # 8. The key of a secondary tenant opens the requests of that tenant only
    #
    @inlineCallbacks
    def test_secondary_tenant_administrator_reads_its_own_requests_only(self):
        yield support.create_support_request(1, None, 'root@example.org', 'Root request')
        other, _ = yield support.create_support_request(3, None, 'tenant3@example.org', 'Tenant 3 request')
        yield support.create_support_request(2, None, 'tenant2@example.org', 'Tenant 2 request')

        tenant_session = self.admin_session(2, self.tenant_admin)

        support_requests = yield support.get_admin_support_requests(2, tenant_session)
        self.assertEqual([support_request['tid'] for support_request in support_requests], [2])
        self.assertEqual(support_requests[0]['messages'][0]['content'], 'Tenant 2 request')

        yield self.assertFailure(support.get_admin_support_requests(2, tenant_session, tenant_id=1),
                                 errors.ForbiddenOperation)

        yield self.assertFailure(support.update_support_request_status(2, tenant_session, other['id'], 'opened'),
                                 errors.ResourceNotFound)

    #
    # 9. The key opens the requests: what it does not open is not listed either
    #
    @inlineCallbacks
    def test_a_request_that_cannot_be_decrypted_is_not_listed(self):
        demoted = yield create_user(2, self.admin_session(2, self.tenant_admin), self.new_user_desc('admin', 'admin9'), 'en')
        cc = yield self.get_user_cc(demoted['id'])
        demoted_session = Session(2, demoted['id'], 2, 'admin9', 'admin', cc,
                                  permissions={p: True for p in models.admin_permissions})

        yield support.create_support_request(2, None, 'tenant2@example.org', 'Tenant 2 request')

        support_requests = yield support.get_admin_support_requests(2, demoted_session)
        self.assertEqual([support_request['messages'][0]['content'] for support_request in support_requests],
                         ['Tenant 2 request'])

        request = dict(demoted)
        request['role'] = 'receiver'
        request['roles'] = ['receiver']
        yield tw(db_update_user, 2, self.admin_session(2, self.tenant_admin), demoted['id'], request, 'en')

        support_requests = yield support.get_admin_support_requests(2, demoted_session)
        self.assertEqual(support_requests, [])

    #
    # The request and its messages are stored encrypted and the notification is content free
    #
    @inlineCallbacks
    def test_anonymous_request_is_stored_encrypted(self):
        handler = self.request({'mail_address': 'user@example.org', 'text': 'Anonymous request'})
        created = yield handler.post()

        storage = yield self.get_storage(created['id'])

        self.assertEqual(created['status'], 'new')
        self.assertTrue(storage['crypto_prv_key'])
        self.assertTrue(storage['root_crypto_prv_key'])
        self.assertEqual(storage['crypto_author_prv_key'], '')
        self.assertNotIn('user@example.org', storage['mail_address'])
        self.assertNotIn('Anonymous request', storage['content'])
        self.assertTrue(storage['mails'])
        self.assertTrue(all('Anonymous request' not in body for body in storage['mails']))

        support_requests = yield support.get_admin_support_requests(1, self.admin_session())
        self.assertEqual(support_requests[0]['mail_address'], 'user@example.org')
        self.assertEqual(support_requests[0]['messages'][0]['content'], 'Anonymous request')

    #
    # The length of a message is bounded so that the public endpoint cannot
    # be used to fill the database
    #
    @inlineCallbacks
    def test_post_rejects_a_message_too_long(self):
        request = {
            'mail_address': 'user@example.org',
            'text': 'x' * (support.MAX_SUPPORT_MESSAGE_LENGTH + 1)
        }

        handler = self.request(request)
        yield self.assertFailure(handler.post(), errors.InputValidationError)

    @inlineCallbacks
    def test_the_notices_take_subject_and_body_from_the_templates(self):
        # A support notice is a notification like the others: its subject and its body
        # come from the templates of the site, where they are translated and customized,
        # not from words written in the code
        user_session = Session(1, self.dummy_receiver_1['id'], 1, 'receiver1', 'receiver', helpers.USER_PRV_KEY)

        yield support.create_support_request(1, user_session, '', 'User message')
        yield self.state.schedule_support_reply_email(1, 'someone@example.org')

        templates = yield tw(db_get_notification, 1, 'en')
        mails = yield queued_mails()

        # the notices queued in the same second carry no order: each is told by its subject
        self.assertIn((templates['support_reply_mail_title'], templates['support_reply_mail_template']), mails)
        for subject, body in mails:
            self.assertIn(subject, [templates['support_request_mail_title'], templates['support_reply_mail_title']])
            if subject == templates['support_request_mail_title']:
                self.assertTrue(body.startswith(templates['support_request_mail_template']))

    #
    # An authenticated requester and the administrators share the thread
    #
    @inlineCallbacks
    def test_authenticated_support_conversation(self):
        user_session = Session(1, self.dummy_receiver_1['id'], 1, 'receiver1', 'receiver', helpers.USER_PRV_KEY)

        created, _ = yield support.create_support_request(1, user_session, '', 'User message')
        yield support.create_admin_support_message(1, self.admin_session(), created['id'], 'Admin reply')
        yield support.create_user_support_message(1, user_session, created['id'], 'User follow-up')

        support_requests = yield support.get_user_support_requests(1, user_session)

        self.assertEqual([message['content'] for message in support_requests[0]['messages']],
                         ['User message', 'Admin reply', 'User follow-up'])
        self.assertEqual(support_requests[0]['author_username'], 'receiver1')

    #
    # An account that has authenticated on the identity provider and has still
    # to set its password holds a session that identifies it but no key on the
    # account itself: it is exactly the step from which support is asked, and
    # its request is recorded as its own all the same
    #
    @inlineCallbacks
    def test_request_of_an_account_still_completing_its_access(self):
        user_id = self.dummy_receiver_1['id']
        yield self.drop_user_keypair(user_id)

        # the session is keyed on the keypair the account adopts when it sets
        # its password, as the login via the identity provider issues it
        session_private_key, _ = GCE.generate_keypair()
        user_session = Session(1, user_id, 1, 'receiver1', 'receiver', session_private_key)

        yield support.create_support_request(1, user_session, '', 'I lost my password')

        support_requests = yield support.get_admin_support_requests(1, self.admin_session())

        self.assertEqual(support_requests[0]['author_username'], 'receiver1')
        self.assertEqual([message['content'] for message in support_requests[0]['messages']],
                         ['I lost my password'])

        # and the thread is readable by its author as soon as the access is complete
        support_requests = yield support.get_user_support_requests(1, user_session)

        self.assertEqual([message['content'] for message in support_requests[0]['messages']],
                         ['I lost my password'])

    #
    # An user that has authenticated on the identity provider and is being
    # asked for the password that decrypts its keys holds no session, but the
    # identity it presents is bound to its account and identifies it
    #
    @inlineCallbacks
    def test_request_of_an_identity_bound_to_an_account(self):
        user_id = self.dummy_receiver_1['id']
        yield self.bind_idp_identity(user_id, 'idp-subject-receiver1')

        handler = self.request({'text': 'I lost my password'})
        handler.request.oidc_token = {'sub': 'idp-subject-receiver1'}
        yield handler.post()

        support_requests = yield support.get_admin_support_requests(1, self.admin_session())

        self.assertEqual(support_requests[0]['author_username'], 'receiver1')
        self.assertEqual([message['content'] for message in support_requests[0]['messages']],
                         ['I lost my password'])

        # and the account reads it back once it has completed its login
        user_session = Session(1, user_id, 1, 'receiver1', 'receiver', helpers.USER_PRV_KEY)
        support_requests = yield support.get_user_support_requests(1, user_session)

        self.assertEqual([message['content'] for message in support_requests[0]['messages']],
                         ['I lost my password'])

    #
    # An identity bound to no account identifies no requester
    #
    @inlineCallbacks
    def test_request_of_an_identity_bound_to_no_account(self):
        handler = self.request({'text': 'Who am I'})
        handler.request.oidc_token = {'sub': 'unknown-subject'}

        yield self.assertFailure(handler.post(), errors.ForbiddenOperation)

    #
    # Requests are numbered progressively within the tenant they belong to
    #
    @inlineCallbacks
    def test_requests_are_numbered_progressively_by_tenant(self):
        yield support.create_support_request(1, None, 'root@example.org', 'Root request 1')
        yield support.create_support_request(2, None, 'tenant2@example.org', 'Tenant 2 request 1')
        yield support.create_support_request(1, None, 'root@example.org', 'Root request 2')
        yield support.create_support_request(2, None, 'tenant2@example.org', 'Tenant 2 request 2')

        support_requests = yield support.get_admin_support_requests(1, self.admin_session())

        self.assertEqual(sorted((support_request['tid'], support_request['progressive'])
                                for support_request in support_requests),
                         [(1, 1), (1, 2), (2, 1), (2, 2)])
        self.assertTrue(all(support_request['tenant_name'] for support_request in support_requests))


class TestSupportEscalation(helpers.TestHandlerWithPopulatedDB):
    """
    A site decides how much of its own assistance the platform holding it is
    """
    _handler = support.SupportHandler
    initialize_test_database_using_archived_db = False

    @transact
    def set_escalation(self, session, tid, scope):
        ConfigFactory(session, tid).set_val('support_escalation', scope)

    @transact
    def escalates(self, session, tid, author_id):
        return support.db_escalates_to_root(session, tid, author_id)

    @transact
    def author_of_a_role(self, session, tid, role):
        user = session.query(models.User) \
                      .filter(models.User.tid == tid,
                              models.User.role == role).first()

        return user.id if user else None

    @inlineCallbacks
    def test_the_platform_handles_what_the_site_lets_it_handle(self):
        administrator = yield self.author_of_a_role(2, 'admin')
        recipient = yield self.author_of_a_role(2, 'receiver')

        cases = [
            ("all of it", 'all', administrator, True),
            ("all of it, whoever wrote", 'all', recipient, True),
            ("none of it", 'none', administrator, False),
            ("none of it, not even from an administrator", 'none', recipient, False),
            ("the requests of the administrators", 'admins', administrator, True),
            ("the requests of the administrators, and this is not one", 'admins', recipient, False),
            # an anonymous request identifies nobody, so it is not the request
            # of an administrator and stays with the site
            ("the requests of the administrators, and nobody signed this", 'admins', None, False)
        ]

        for reason, scope, author, expected in cases:
            yield self.set_escalation(2, scope)

            self.assertEqual((yield self.escalates(2, author)), expected,
                             "letting the platform handle {}, the request {} escalated".format(reason, "is not" if expected else "is"))

    @inlineCallbacks
    def test_the_platform_always_handles_its_own(self):
        # The scope is meaningless on the platform itself: there is nobody
        # above it for a request to escalate to
        author = yield self.author_of_a_role(1, 'admin')

        for scope in ['all', 'admins', 'none']:
            yield self.set_escalation(1, scope)

            self.assertFalse((yield self.escalates(1, author)))

    @inlineCallbacks
    def test_a_scope_the_platform_does_not_know_hands_over_everything(self):
        # A configuration that says something unreadable is read as the widest
        # scope: what is unclear is escalated rather than quietly withheld
        yield self.set_escalation(2, 'whatever')

        administrator = yield self.author_of_a_role(2, 'admin')

        self.assertTrue((yield self.escalates(2, administrator)))
