from unittest.mock import patch

from cryptography import x509
from cryptography.x509.oid import NameOID
from twisted.internet.defer import inlineCallbacks

from globaleaks.handlers.admin import https
from globaleaks.models import config
from globaleaks.orm import tw
from globaleaks.rest import errors
from globaleaks.state import State
from globaleaks.tests import helpers
from globaleaks.utils import letsencrypt
from globaleaks.utils.letsencrypt import ChallTok


@inlineCallbacks
def set_init_params():
    hostname = '127.0.0.1:9999'
    yield tw(config.db_set_config_variable, 1, 'hostname', hostname)
    State.tenants[1].cache.hostname = hostname


class TestFileHandler(helpers.TestHandler):
    _handler = https.FileHandler

    @inlineCallbacks
    def setUp(self):
        yield super(TestFileHandler, self).setUp()
        yield set_init_params()

    @inlineCallbacks
    def get_and_check(self, name, is_set):
        handler = self.request(role='admin', handler_cls=https.ConfigHandler)
        response = yield handler.get()
        self.assertEqual(response['files'][name]['set'], is_set)

    @inlineCallbacks
    def test_key_file_upload_invalid_key(self):
        n = 'key'

        yield self.get_and_check(n, False)

        # Try to upload an invalid key
        bad_key = 'donk donk donk donk donk donk'
        handler = self.request({'name': 'key', 'content': bad_key}, role='admin')
        yield self.assertFailure(handler.post(n), errors.InputValidationError)

    @inlineCallbacks
    def test_key_file_upload_valid_key(self):
        n = 'key'

        yield self.get_and_check(n, False)

        # Upload a valid key
        good_key = helpers.HTTPS_DATA['key']
        handler = self.request({'name': 'key', 'content': good_key}, role='admin')

        yield handler.post(n)

        yield self.get_and_check(n, True)

    @inlineCallbacks
    def test_key_generate_and_delete(self):
        n = 'key'

        yield self.get_and_check(n, False)

        handler = self.request({'name': 'key'}, role='admin')

        # Test key generation
        yield handler.put(n)

        yield self.get_and_check(n, True)

        # Try delete actions
        yield handler.delete(n)

        yield self.get_and_check(n, False)

    @inlineCallbacks
    def test_files_in_use_are_neither_removed_nor_replaced(self):
        # With the HTTPS enabled its files are not changed: a key replaced, or
        # a certificate or a chain, would leave it enabled on a configuration
        # that does not load at the next restart
        yield tw(https.db_load_https_key, 1, helpers.HTTPS_DATA['key'])
        yield tw(https.db_load_https_cert, 1, helpers.HTTPS_DATA['cert'])
        yield tw(https.db_load_https_chain, 1, helpers.HTTPS_DATA['chain'])
        yield self.request(role='admin', handler_cls=https.ConfigHandler).post()

        for name in ('key', 'cert', 'chain'):
            handler = self.request({'name': name, 'content': helpers.HTTPS_DATA[name]}, role='admin')
            yield self.assertFailure(handler.post(name), errors.ForbiddenOperation)
            yield self.assertFailure(handler.delete(name), errors.ForbiddenOperation)

        yield self.assertFailure(self.request({'name': 'key'}, role='admin').put('key'), errors.ForbiddenOperation)
        yield self.assertFailure(self.request(role='admin', handler_cls=https.AcmeHandler).post(), errors.ForbiddenOperation)

        config = yield tw(https.db_load_tls_config, 1)
        self.assertEqual(config['ssl_key'], helpers.HTTPS_DATA['key'])

    @inlineCallbacks
    def test_cert_file(self):
        n = 'cert'

        yield self.get_and_check(n, False)

        # Upload a valid key
        handler = self.request({'name': 'key', 'content': helpers.HTTPS_DATA['key']}, role='admin')
        yield handler.post('key')

        # Test bad cert
        body = {'name': 'cert', 'content': 'bonk bonk bonk'}
        handler = self.request(body, role='admin')
        yield self.assertFailure(handler.post(n), errors.InputValidationError)

        # Upload a valid cert
        body = {'name': 'cert', 'content': helpers.HTTPS_DATA[n]}
        handler = self.request(body, role='admin')
        yield handler.post(n)

        yield self.get_and_check(n, True)

        handler = self.request(role='admin')

        # Finally delete the cert
        yield handler.delete(n)
        yield self.get_and_check(n, False)

    @inlineCallbacks
    def test_chain_file(self):
        n = 'chain'

        yield self.get_and_check(n, False)

        # Upload a valid key
        handler = self.request({'name': 'key', 'content': helpers.HTTPS_DATA['key']}, role='admin')
        yield handler.post('key')

        # Upload a valid chain
        handler = self.request({'name': 'cert', 'content': helpers.HTTPS_DATA['cert']}, role='admin')
        yield handler.post('cert')

        State.tenants[1].cache.hostname = '127.0.0.1'

        body = {'name': 'chain', 'content': helpers.HTTPS_DATA[n]}
        handler = self.request(body, role='admin')

        yield handler.post(n)
        yield self.get_and_check(n, True)

        handler = self.request(role='admin')

        yield handler.delete(n)
        yield self.get_and_check(n, False)


class TestTLSConfigs(helpers.TestGLWithPopulatedDB):
    @inlineCallbacks
    def test_configs_of_all_the_tenants(self):
        """
        The configurations loaded all together at the startup are the ones
        loaded tenant by tenant
        """
        yield tw(config.db_set_config_variable, 1, 'https_enabled', True)
        yield tw(config.db_set_config_variable, 1, 'hostname', 'www.globaleaks.org')

        configs = yield tw(https.db_load_tls_configs)

        self.assertEqual([c['tid'] for c in configs], sorted(State.tenants))
        self.assertTrue(len(configs) > 1)

        for c in configs:
            self.assertEqual(c, (yield tw(https.db_load_tls_config, c['tid'])))

        self.assertEqual(configs[0]['hostname'], 'www.globaleaks.org')
        self.assertEqual(configs[1]['hostname'], '127.0.0.1')


class TestConfigHandler(helpers.TestHandler):
    _handler = https.ConfigHandler

    @inlineCallbacks
    def test_all_methods(self):
        handler = self.request(role='admin')

        yield set_init_params()

        # Verify HTTPS is initially disabled
        response = yield handler.get()
        self.assertFalse(response['enabled'])

        # Simulate configuration
        yield tw(https.db_load_https_key, 1, helpers.HTTPS_DATA['key'])
        yield tw(https.db_load_https_cert, 1, helpers.HTTPS_DATA['cert'])
        yield tw(https.db_load_https_chain, 1, helpers.HTTPS_DATA['chain'])

        # Enable HTTPS
        yield handler.post()
        response = yield handler.get()
        self.assertTrue(response['enabled'])

        # Disable HTTPS
        yield handler.put()
        response = yield handler.get()
        self.assertFalse(response['enabled'])

        self.test_reactor.pump([50])

        yield handler.delete()

        response = yield handler.get()
        self.assertFalse(response['enabled'])
        self.test_reactor.pump([50])


class TestCSRHandler(helpers.TestHandler):
    _handler = https.CSRHandler

    @inlineCallbacks
    def test_post(self):
        yield set_init_params()
        yield tw(https.db_load_https_key, 1, helpers.HTTPS_DATA['key'])
        State.tenants[1].cache.hostname = 'notreal.ns.com'

        body = {
            'country': 'it',
            'province': 'regione',
            'city': 'citta',
            'company': 'azienda',
            'department': 'reparto',
            'email': 'indrizzio@email',
        }

        handler = self.request(body, role='admin')
        response = yield handler.post()

        csr = x509.load_pem_x509_csr(response if isinstance(response, bytes) else response.encode())

        def subject_value(oid):
            return csr.subject.get_attributes_for_oid(oid)[0].value

        self.assertEqual(subject_value(NameOID.COMMON_NAME), 'notreal.ns.com')
        self.assertEqual(subject_value(NameOID.COUNTRY_NAME), 'IT')
        self.assertEqual(subject_value(NameOID.LOCALITY_NAME), 'citta')


class TestAcmeCertRequest(helpers.TestGLWithPopulatedDB):
    """
    The certificates of all the tenants are requested to the CA by one
    account, kept on the root tenant, and the exchange with the CA runs
    outside of the transactions.
    """
    issued = (helpers.HTTPS_DATA['cert'], helpers.HTTPS_DATA['chain'])

    @inlineCallbacks
    def setUp(self):
        yield super().setUp()

        self.tid = sorted(State.tenants)[1]

        yield tw(config.db_set_config_variable, self.tid, 'hostname', 'www.globaleaks.org')
        yield tw(config.db_set_config_variable, self.tid, 'https_key', helpers.HTTPS_DATA['key'])

    @inlineCallbacks
    def request(self, tid, **outcome):
        with patch.object(letsencrypt, 'request_new_certificate', **(outcome or {'return_value': self.issued})) as request:
            tls_config = yield https.acme_cert_request(tid)

        return request, tls_config

    @inlineCallbacks
    def test_the_account_is_one_for_all_the_tenants_and_kept_on_the_root_one(self):
        self.assertEqual((yield tw(config.db_get_config_variable, 1, 'acme_accnt_key')), '')

        first, _ = yield self.request(self.tid)

        account_key = yield tw(config.db_get_config_variable, 1, 'acme_accnt_key')
        self.assertIn('PRIVATE KEY', account_key)
        self.assertEqual((yield tw(config.db_get_config_variable, self.tid, 'acme_accnt_key')), '')

        yield tw(config.db_set_config_variable, 1, 'hostname', 'root.globaleaks.org')
        yield tw(config.db_set_config_variable, 1, 'https_key', helpers.HTTPS_DATA['key'])

        second, _ = yield self.request(self.tid)
        third, _ = yield self.request(1)

        self.assertEqual((yield tw(config.db_get_config_variable, 1, 'acme_accnt_key')), account_key)

        numbers = [r.call_args[0][1].private_numbers() for r in (first, second, third)]
        self.assertEqual(numbers[0], numbers[1])
        self.assertEqual(numbers[0], numbers[2])

    @inlineCallbacks
    def test_the_certificate_issued_is_stored_and_made_the_one_to_serve(self):
        request, tls_config = yield self.request(self.tid)

        self.assertEqual(request.call_args[0][0], 'www.globaleaks.org')
        self.assertEqual(request.call_args[0][2], helpers.HTTPS_DATA['key'])

        self.assertEqual((yield tw(config.db_get_config_variable, self.tid, 'https_cert')), self.issued[0])
        self.assertEqual((yield tw(config.db_get_config_variable, self.tid, 'https_chain')), self.issued[1])
        self.assertTrue((yield tw(config.db_get_config_variable, self.tid, 'acme')))
        self.assertEqual(State.tenants[self.tid].cache.https_cert, self.issued[0])
        self.assertEqual(tls_config, (yield tw(https.db_load_tls_config, self.tid)))

    @inlineCallbacks
    def test_only_a_certificate_issued_by_the_ca_is_said_replaced(self):
        yield tw(config.db_set_config_variable, self.tid, 'https_cert', helpers.HTTPS_DATA['cert'])

        request, _ = yield self.request(self.tid)
        self.assertIsNone(request.call_args[0][5])

        request, _ = yield self.request(self.tid)
        self.assertEqual(request.call_args[0][5], letsencrypt.certificate_id(helpers.HTTPS_DATA['cert']))

    @inlineCallbacks
    def test_the_exchange_with_the_ca_does_not_hold_the_database(self):
        written = []

        def exchange(*args):
            from twisted.internet import reactor
            from twisted.internet.threads import blockingCallFromThread
            from twisted.python.threadable import isInIOThread

            # in the tests the transactions run in the thread of the reactor:
            # an exchange run there would be run within one
            if isInIOThread():
                written.append(False)
            else:
                # a write from another thread would wait for the lock, were it
                # held: given up after a while, not to wait for good
                try:
                    blockingCallFromThread(reactor, lambda: tw(config.db_set_config_variable, 1, 'name', 'written meanwhile').addTimeout(5, reactor))
                    written.append(True)
                except Exception:
                    written.append(False)

            return self.issued

        yield self.request(self.tid, side_effect=exchange)

        self.assertEqual(written, [True])
        self.assertEqual((yield tw(config.db_get_config_variable, 1, 'name')), 'written meanwhile')

    @inlineCallbacks
    def test_a_certificate_issued_for_a_key_replaced_meanwhile_is_discarded(self):
        def exchange(*args):
            from twisted.internet import reactor
            from twisted.internet.threads import blockingCallFromThread
            blockingCallFromThread(reactor, tw, config.db_set_config_variable, self.tid, 'https_key', 'another key')
            return self.issued

        yield self.assertFailure(self.request(self.tid, side_effect=exchange), Exception)

        self.assertEqual((yield tw(config.db_get_config_variable, self.tid, 'https_cert')), '')
        self.assertFalse((yield tw(config.db_get_config_variable, self.tid, 'acme')))


class TestAcmeChallengeHandler(helpers.TestHandler):
    _handler = https.AcmeChallengeHandler

    @inlineCallbacks
    def test_get(self):
        # tmp_chall_dict pollutes scope
        tok = 'yT-RDI9dU7dJPxaTYOgY_YnYYByT4CVAVCC7W3zUDIw'
        v = '{}.5vh2ZRCJGmNUKEEBn-SN6esbMnSl1w8ZT0LDUwexTAM'.format(tok)
        ct = ChallTok(v)

        State.tenants[1].acme_tmp_chall_dict[tok] = ct

        handler = self.request()
        resp = yield handler.get(tok)

        self.assertEqual(resp, v)
