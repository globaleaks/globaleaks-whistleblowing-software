from twisted.internet.defer import inlineCallbacks

from globaleaks import __version__
from globaleaks.handlers.admin import node
from globaleaks.models.config import db_get_config_variable, db_set_config_variable
from globaleaks.orm import tw
from globaleaks.rest.errors import InputValidationError
from globaleaks.state import State
from globaleaks.tests import helpers


class FakeBackupJob:
    name = "Backup"
    interval = 24 * 3600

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

    @inlineCallbacks
    def test_get(self):
        handler = self.request(role='admin')
        response = yield handler.get()

        self.assertTrue(response['version'], __version__)

    @inlineCallbacks
    def test_put_update_node(self):
        self.dummyNode['custom_support_url'] = 'https://globaleaks.org'

        handler = self.request(self.dummyNode, role='admin')
        response = yield handler.put()
        self.assertTrue(isinstance(response, dict))
        self.assertTrue(response['version'], __version__)
        self.assertEqual(response['custom_support_url'], 'https://globaleaks.org')

    @inlineCallbacks
    def test_the_primary_color_is_the_one_of_the_official_palette_by_default(self):
        handler = self.request(role='admin')
        response = yield handler.get()

        self.assertEqual(response['primary_color'], '#0978CF')

    @inlineCallbacks
    def test_the_primary_color_is_saved_in_uppercase(self):
        self.dummyNode['primary_color'] = '#2e7d32'

        handler = self.request(self.dummyNode, role='admin')
        response = yield handler.put()
        self.assertEqual(response['primary_color'], '#2E7D32')

    @inlineCallbacks
    def test_the_primary_color_is_a_hex_triplet(self):
        for value in ['2E7D32', '#2E7D3', '#2E7D321', '#GGGGGG', 'red', '', '#2E7D32;color:red']:
            self.dummyNode['primary_color'] = value
            handler = self.request(self.dummyNode, role='admin')
            yield self.assertFailure(handler.put(), InputValidationError)

    @inlineCallbacks
    def test_put_update_node_invalid_lang(self):
        self.dummyNode['languages_enabled'] = ["en", "shit"]
        handler = self.request(self.dummyNode, role='admin')

        yield self.assertFailure(handler.put(), InputValidationError)

    @inlineCallbacks
    def test_put_update_node_languages(self):
        # this tests start setting en as the only enabled language and
        # ends keeping enabled only french.
        self.dummyNode['languages_enabled'] = ["en"]
        self.dummyNode['default_language'] = "en"
        handler = self.request(self.dummyNode, role='admin')
        yield handler.put()

        self.dummyNode['languages_enabled'] = ["fr"]
        self.dummyNode['default_language'] = "fr"
        handler = self.request(self.dummyNode, role='admin')
        yield handler.put()

    @inlineCallbacks
    def test_put_backup_enabled_reschedules_and_stops_job(self):
        job = FakeBackupJob()
        State.jobs = [job]
        State.jobs_status["Backup"] = {"status": "stopped", "execution_time": 0}

        self.dummyNode['backup_enabled'] = True
        handler = self.request(self.dummyNode, role='admin')
        yield handler.put()
        self.assertTrue(job.scheduled)
        self.assertTrue(job.running)
        self.assertEqual(State.jobs_status["Backup"]["status"], "running")

        self.dummyNode['backup_enabled'] = False
        handler = self.request(self.dummyNode, role='admin')
        yield handler.put()
        self.assertFalse(job.running)
        self.assertEqual(State.jobs_status["Backup"]["status"], "stopped")

    @inlineCallbacks
    def test_put_backup_ignored_on_secondary_tenant(self):
        self.dummyNode['backup_enabled'] = True

        handler = self.request(self.dummyNode, role='admin', tid=2)
        response = yield handler.put()

        self.assertFalse(response['backup_enabled'])

    @inlineCallbacks
    def test_update_ignored_fields(self):
        self.dummyNode['version'] = 'xxx'

        handler = self.request(self.dummyNode, role='admin')

        resp = yield handler.put()

        self.assertNotEqual('version', resp['version'])

    @inlineCallbacks
    def test_put_changes_the_mode_and_the_signup_only_on_the_root_tenant(self):
        # The mode of a secondary tenant is changed only through the management
        # of the tenants, and the signup is a setting of the root tenant
        initial = {'mode': 'demo', 'enable_signup': False, 'rootdomain': ''}
        sent = {'mode': 'default', 'enable_signup': True, 'rootdomain': 'example.org'}

        for tid in (1, 2):
            for var, value in initial.items():
                yield tw(db_set_config_variable, tid, var, value)

            self.dummyNode.update(sent, maximum_filesize=100)
            yield self.request(self.dummyNode, tid=tid, role='admin').put()

            for var in initial:
                self.assertEqual((yield tw(db_get_config_variable, tid, var)), sent[var] if tid == 1 else initial[var])

            self.assertEqual((yield tw(db_get_config_variable, tid, 'maximum_filesize')), 100)

    @inlineCallbacks
    def test_get_derives_what_is_possible_from_the_root_tenant(self):
        for root_value in (False, True):
            for var in ('reachable_via_web', 'encryption'):
                yield tw(db_set_config_variable, 1, var, root_value)
                yield tw(db_set_config_variable, 2, var, not root_value)

            response = yield tw(node.db_admin_serialize_node, 2, 'en')
            self.assertEqual(response['https_possible'], root_value)
            self.assertEqual(response['encryption_possible'], root_value)
