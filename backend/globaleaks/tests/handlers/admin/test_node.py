from twisted.internet.defer import inlineCallbacks

from globaleaks import __version__, models
from globaleaks.handlers.admin import node, tenant
from globaleaks.models.config import db_get_config_variable, db_set_config_variable
from globaleaks.orm import transact, tw
from globaleaks.rest import errors, requests
from globaleaks.rest.errors import InputValidationError
from globaleaks.state import State
from globaleaks.tests import helpers
from globaleaks.utils.utility import datetime_now


class FakeBackupJob:
    name = "Backup"
    interval = 24 * 3600
    last_executions = []

    def __init__(self):
        self.running = False
        self.scheduled = False

    def get_delay(self):
        return 0

    def schedule(self):
        self.scheduled = True
        self.running = True
        State.jobs_status["Backup"] = {"status": "running", "execution_time": 0}

    def stop(self):
        self.running = False
        State.jobs_status["Backup"]["status"] = "stopped"


class TestNodeInstance(helpers.TestHandlerWithPopulatedDB):
    _handler = node.NodeInstance

    @transact
    def set_antivirus_file_state(self, session, enabled):
        db_set_config_variable(session, 1, 'antivirus_enabled', enabled)
        ifile = session.query(models.InternalFile).first()
        ifile.state = 'verified'
        ifile.verification_date = datetime_now()
        return ifile.id

    @transact
    def get_antivirus_file_state(self, session, file_id):
        ifile = session.query(models.InternalFile).filter_by(id=file_id).one()
        return ifile.state, ifile.verification_date

    @inlineCallbacks
    def test_get(self):
        handler = self.request(role='admin')
        response = yield handler.get()

        self.assertTrue(response['version'], __version__)

    @inlineCallbacks
    def test_a_recipient_with_the_settings_permission_reads_the_general_settings(self):
        handler = self.request(role='receiver', permissions={'can_manage_settings': True})
        response = yield handler.get()

        self.assertIn('name', response)

    @inlineCallbacks
    def test_a_recipient_with_the_settings_permission_writes_every_general_setting(self):
        permissions = {'can_manage_settings': True}
        settings = yield self.request(role='receiver', permissions=permissions).get()
        body = {k: 'changed' if k in settings else '' for k in requests.SiteSettingsDesc}

        response = yield self.request(body, role='receiver', permissions=permissions).put()

        for k in settings:
            if k in requests.SiteSettingsDesc:
                self.assertEqual(response[k], 'changed')

    def test_an_analyst_never_reaches_the_settings(self):
        handler = self.request(role='analyst', permissions={'can_manage_settings': True})

        return self.assertFailure(handler.get(), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_put_update_node(self):
        self.dummy_node['custom_support_url'] = 'https://globaleaks.org'

        handler = self.request(self.dummy_node, role='admin')
        response = yield handler.put()
        self.assertTrue(isinstance(response, dict))
        self.assertTrue(response['version'], __version__)
        self.assertEqual(response['custom_support_url'], 'https://globaleaks.org')

    @inlineCallbacks
    def test_the_answer_of_a_save_says_what_the_site_holds_from_then_on(self):
        """
        A save is what makes a site start holding a value of its own, and the answer says so: the
        interface offers the giving up of that value without asking for the configuration again.
        """
        handler = self.request(self.dummy_node, role='admin')
        response = yield handler.put()
        self.assertNotIn('custom_support_url', response['held_keys'])

        self.dummy_node['custom_support_url'] = 'https://globaleaks.org'
        handler = self.request(self.dummy_node, role='admin')
        response = yield handler.put()
        self.assertIn('custom_support_url', response['held_keys'])

    @inlineCallbacks
    def test_the_primary_color_is_the_one_of_the_official_palette_by_default(self):
        handler = self.request(role='admin')
        response = yield handler.get()

        self.assertEqual(response['primary_color'], '#0978CF')

    @inlineCallbacks
    def test_a_site_leaves_its_onion_service_to_the_network_settings(self):
        self.dummy_node['onionservice_enable'] = False
        handler = self.request(self.dummy_node, role='admin')
        yield handler.put()

        value = yield tw(db_get_config_variable, 1, 'onionservice_enable')
        self.assertTrue(value)

    @inlineCallbacks
    def test_only_the_first_site_enables_multiple_tor_instances(self):
        self.dummy_node['tor_multiple_instances'] = True

        handler = self.request(self.dummy_node, role='admin', tid=2)
        response = yield handler.put()
        self.assertFalse(response['tor_multiple_instances'])

        handler = self.request(self.dummy_node, role='admin')
        response = yield handler.put()
        self.assertTrue(response['tor_multiple_instances'])

    @inlineCallbacks
    def test_the_primary_color_is_saved_in_uppercase(self):
        self.dummy_node['primary_color'] = '#2e7d32'

        handler = self.request(self.dummy_node, role='admin')
        response = yield handler.put()
        self.assertEqual(response['primary_color'], '#2E7D32')

    @inlineCallbacks
    def test_the_primary_color_is_a_hex_triplet(self):
        for value in ['2E7D32', '#2E7D3', '#2E7D321', '#GGGGGG', 'red', '', '#2E7D32;color:red']:
            self.dummy_node['primary_color'] = value
            handler = self.request(self.dummy_node, role='admin')
            yield self.assertFailure(handler.put(), InputValidationError)

    @inlineCallbacks
    def test_put_update_node_access_code(self):
        self.dummy_node['enable_receipt_login'] = False

        handler = self.request(self.dummy_node, role='admin')
        response = yield handler.put()
        self.assertFalse(response['enable_receipt_login'])

        handler = self.request(role='admin')
        response = yield handler.get()
        self.assertFalse(response['enable_receipt_login'])

    @inlineCallbacks
    def test_put_update_node_invalid_lang(self):
        self.dummy_node['languages_enabled'] = ["en", "shit"]
        handler = self.request(self.dummy_node, role='admin')

        yield self.assertFailure(handler.put(), InputValidationError)

    @inlineCallbacks
    def test_put_update_node_languages(self):
        # this tests start setting en as the only enabled language and
        # ends keeping enabled only french: the users of the languages
        # removed take the default one, the protected users included
        helpers.set_protected_users(1, [self.dummy_receiver_1['id']])

        self.dummy_node['languages_enabled'] = ["en"]
        self.dummy_node['default_language'] = "en"
        handler = self.request(self.dummy_node, role='admin')
        yield handler.put()

        self.dummy_node['languages_enabled'] = ["fr"]
        self.dummy_node['default_language'] = "fr"
        handler = self.request(self.dummy_node, role='admin')
        yield handler.put()


    @inlineCallbacks
    def test_update_ignored_fields(self):
        self.dummy_node['version'] = 'xxx'

        handler = self.request(self.dummy_node, role='admin')

        resp = yield handler.put()

        self.assertNotEqual('version', resp['version'])

    @inlineCallbacks
    def test_get_derives_what_is_possible_from_the_root_tenant(self):
        for root_value in (False, True):
            for var in ('reachable_via_web', 'encryption'):
                yield tw(db_set_config_variable, 1, var, root_value)
                yield tw(db_set_config_variable, 2, var, not root_value)

            response = yield tw(node.db_admin_serialize_node, 2, 'en')
            self.assertEqual(response['https_possible'], root_value)
            self.assertEqual(response['encryption_possible'], root_value)

    @inlineCallbacks
    def test_the_identity_provider_of_the_primary_tenant_is_not_changed_while_enabled(self):
        yield tw(db_set_config_variable, 1, 'idp', True)
        yield tw(db_set_config_variable, 1, 'idp_issuer', 'https://idp.example.org')

        self.dummy_node.update({'idp': True, 'idp_issuer': 'https://other.example.org'})
        handler = self.request(self.dummy_node, role='admin')
        response = yield handler.put()
        self.assertEqual(response['idp_issuer'], 'https://idp.example.org')

        # disabled, it is configured again
        self.dummy_node.update({'idp': False, 'idp_issuer': ''})
        handler = self.request(self.dummy_node, role='admin')
        response = yield handler.put()
        self.assertFalse(response['idp'])
        self.assertEqual(response['idp_issuer'], '')

    @inlineCallbacks
    def test_the_identity_provider_of_another_tenant_is_changed_while_enabled(self):
        yield tw(db_set_config_variable, 2, 'idp', True)
        yield tw(db_set_config_variable, 2, 'idp_issuer', 'https://idp.example.org')

        self.dummy_node.update({'idp': True, 'idp_issuer': 'https://other.example.org'})
        handler = self.request(self.dummy_node, role='admin', tid=2)
        response = yield handler.put()
        self.assertEqual(response['idp_issuer'], 'https://other.example.org')


@transact
def languages_of(session, tid):
    return sorted(x[0] for x in session.query(models.EnabledLanguage.name)
                                       .filter(models.EnabledLanguage.tid == tid))


@transact
def update_node(session, tid, request):
    return node.db_update_node(session, tid, None, request, 'en')


class TestProfileLanguages(helpers.TestGLWithPopulatedDB):
    """
    A site naming a profile speaks the languages of the profile, and those alone
    """
    @inlineCallbacks
    def setUp(self):
        yield helpers.TestGLWithPopulatedDB.setUp(self)

        profile = yield tenant.create({'name': 'A profile',
                                       'active': True,
                                       'subdomain': '',
                                       'profile': 'default'}, is_profile=True)

        self.pid = profile['id']

        uuid = yield tw(db_get_config_variable, self.pid, 'uuid')
        yield tw(db_set_config_variable, 2, 'profile', uuid)

    @inlineCallbacks
    def test_a_site_naming_a_profile_does_not_change_its_languages(self):
        spoken = yield languages_of(2)

        yield update_node(2, {'languages_enabled': ['fr'], 'default_language': 'fr'})

        self.assertEqual((yield languages_of(2)), spoken)

    @inlineCallbacks
    def test_a_language_the_profile_adds_reaches_the_sites_naming_it(self):
        yield update_node(self.pid, {'languages_enabled': ['en', 'fr'], 'default_language': 'en'})

        self.assertEqual((yield languages_of(2)), ['en', 'fr'])

    @inlineCallbacks
    def test_a_language_the_profile_drops_leaves_the_sites_naming_it(self):
        yield update_node(self.pid, {'languages_enabled': ['en', 'fr'], 'default_language': 'en'})
        yield update_node(self.pid, {'languages_enabled': ['fr'], 'default_language': 'fr'})

        self.assertEqual((yield languages_of(2)), ['fr'])
        self.assertEqual((yield tw(db_get_config_variable, 2, 'default_language')), 'fr')

    @inlineCallbacks
    def test_a_site_naming_no_profile_changes_its_languages(self):
        yield tw(db_set_config_variable, 2, 'profile', 'default')

        yield update_node(2, {'languages_enabled': ['en', 'fr'], 'default_language': 'en'})

        self.assertEqual((yield languages_of(2)), ['en', 'fr'])
