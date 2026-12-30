from twisted.internet.defer import Deferred, fail, succeed
from twisted.internet.error import ConnectError
from twisted.internet.task import Clock
from twisted.trial import unittest

from globaleaks.services import tor
from globaleaks.state import State, TenantState


class FakeProtocol:
    def __init__(self):
        self.on_disconnect = None
        self.post_bootstrap = succeed(None)
        self.commands = []
        self.quitted = False

    def queue_command(self, command):
        if command == 'SIGNAL HALT':
            self.quitted = True
            if self.on_disconnect is not None:
                self.on_disconnect.callback(None)
        else:
            self.commands.append(command)

        return succeed('OK')


class FakeTor:
    def __init__(self):
        self.protocol = FakeProtocol()
        self.created = []

    def create_onion_service(self, ports, private_key):
        d = Deferred()
        self.created.append((private_key, d))
        return d

    def publish_all(self):
        for _, d in self.created:
            if not d.called:
                d.callback(None)


class TestTor(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.launched = []

        self.slow = False
        self.pending = []

        class Endpoint:
            def __init__(self, reactor, path):
                pass

            def connect(self, factory):
                return succeed(factory)

        def launch(*args, **kwargs):
            fake = FakeTor()
            self.launched.append((fake, kwargs))
            self.patch(tor.txtorcon, 'TorProtocolFactory', lambda: fake.protocol)
            kwargs['connection_creator']()

            d = Deferred()
            if self.slow:
                self.pending.append((d, fake))
            else:
                d.callback(fake)

            return d

        def deferred_sleep(seconds):
            d = Deferred()
            self.clock.callLater(seconds, d.callback, None)
            return d

        self.clock.callFromThread = lambda f, *args: f(*args)

        original = tor.TorInstance.start

        def start(instance, *args, **kwargs):
            instance.clock = self.clock
            return original(instance, *args, **kwargs)

        self.patch(tor.txtorcon, 'launch', launch)
        self.patch(tor, 'UNIXClientEndpoint', Endpoint)
        self.patch(tor, 'reactor', self.clock)
        self.patch(tor, 'deferred_sleep', deferred_sleep)
        self.patch(tor.TorInstance, 'start', start)
        self.patch(State, 'tenants', {})
        State.settings.eval_paths()

    def set_tenants(self, count, multiple):
        State.tenants.clear()
        for tid in range(1, count + 1):
            State.tenants[tid] = TenantState()
            State.tenants[tid].cache.update({
                'onionservice_enable': True,
                'onionservice': f'site{tid}.onion',
                'tor_onion_key': f'key{tid}',
                'tor_multiple_instances': multiple
            })

    def load(self, count, multiple):
        self.set_tenants(count, multiple)
        self.pool.load_all_onion_services()
        self.publish_all()

    def publish_all(self):
        for fake, _ in self.launched:
            fake.publish_all()

    def start(self, count, multiple):
        self.pool = tor.Tor()
        self.addCleanup(self.pool.stop)
        self.load(count, multiple)

    def sizes(self):
        return [len(instance.services) for instance in self.pool.instances]

    def test_a_single_instance_by_default(self):
        self.start(45, False)
        self.assertEqual(self.sizes(), [45])
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(len(self.launched[0][0].created), 45)

    def test_an_instance_every_twenty_services(self):
        for count, sizes in [(20, [20]), (21, [20, 1]), (45, [20, 20, 5])]:
            self.launched.clear()
            self.start(count, True)
            self.assertEqual(self.sizes(), sizes)
            self.assertEqual([len(fake.created) for fake, _ in self.launched], sizes)

    def test_every_instance_has_its_own_sockets(self):
        self.start(21, True)

        for name, path in [('socks_port', State.settings.socks_socket), ('control_port', State.settings.tor_control)]:
            self.assertEqual([kwargs[name] for _, kwargs in self.launched], ['unix:' + path, 'unix:' + path + '_1'])

    def test_instances_follow_the_number_of_sites(self):
        self.start(20, True)
        self.load(41, True)
        self.assertEqual(self.sizes(), [20, 20, 1])

        self.assertEqual(len(self.launched[0][0].created), 20)
        self.assertEqual(self.launched[0][0].protocol.commands, [])

        self.load(40, True)
        self.assertEqual(self.sizes(), [20, 20])
        self.assertTrue(self.launched[2][0].protocol.quitted)

    def test_a_freed_place_is_taken_before_starting_an_instance(self):
        self.start(40, True)
        self.pool.unload_onion_service(3)
        self.assertEqual(self.launched[0][0].protocol.commands, ['DEL_ONION site3'])
        self.pool.load_onion_service(3, 'new.onion', 'newkey')
        self.assertEqual(self.sizes(), [20, 20])
        self.assertIn(3, self.pool.instances[0].services)

    def test_the_setting_is_applied_without_a_restart(self):
        self.start(45, False)

        self.load(45, True)
        self.assertEqual(self.sizes(), [20, 20, 5])
        self.assertEqual(len(self.launched[0][0].protocol.commands), 25)
        self.assertFalse(self.launched[0][0].protocol.quitted)

        self.load(45, False)
        self.assertEqual(self.sizes(), [45])
        self.assertTrue(self.launched[1][0].protocol.quitted)
        self.assertTrue(self.launched[2][0].protocol.quitted)

    def test_a_disabled_onion_service_is_withdrawn(self):
        self.start(2, False)
        State.tenants[2].cache.onionservice_enable = False
        self.pool.load_all_onion_services()
        self.assertEqual(self.sizes(), [1])
        self.assertEqual(self.launched[0][0].protocol.commands, ['DEL_ONION site2'])

    def test_a_changed_key_replaces_the_service(self):
        self.start(1, False)
        State.tenants[1].cache.update({'onionservice': 'new.onion', 'tor_onion_key': 'newkey'})
        self.pool.load_all_onion_services()
        self.assertEqual(self.launched[0][0].protocol.commands, ['DEL_ONION site1'])
        self.assertEqual([key for key, _ in self.launched[0][0].created], ['key1', 'newkey'])

    def test_a_service_removed_while_published_is_withdrawn_at_the_end(self):
        self.pool = tor.Tor()
        self.addCleanup(self.pool.stop)
        self.set_tenants(1, False)
        self.pool.load_all_onion_services()
        self.pool.unload_onion_service(1)
        self.publish_all()
        self.assertEqual(self.launched[0][0].protocol.commands, ['DEL_ONION site1'] * 2)

    def test_the_publications_are_limited(self):
        self.pool = tor.Tor()
        self.addCleanup(self.pool.stop)
        self.set_tenants(12, False)
        self.pool.load_all_onion_services()
        fake = self.launched[0][0]
        self.assertEqual(len(fake.created), 5)

        fake.created[0][1].callback(None)
        self.assertEqual(len(fake.created), 6)
        self.clock.advance(tor.PUBLICATION_TIMEOUT)
        self.assertEqual(len(fake.created), 11)
        self.publish_all()
        self.assertEqual(len(fake.created), 12)

    def test_an_instance_terminated_is_launched_again_with_its_services(self):
        self.start(25, True)
        self.launched[1][0].protocol.on_disconnect.errback(RuntimeError('terminated'))
        self.assertEqual(len(self.launched), 2)

        self.clock.advance(tor.RELAUNCH_DELAY)
        self.clock.advance(0)
        self.publish_all()
        self.assertEqual(len(self.launched), 3)
        self.assertEqual(len(self.launched[2][0].created), 5)
        self.assertEqual(len(self.launched[0][0].created), 20)
        self.assertEqual(self.sizes(), [20, 5])

    def test_the_connection_to_the_control_socket_is_attempted_again(self):
        attempts = []

        class Endpoint:
            def __init__(self, reactor, path):
                pass

            def connect(self, factory):
                attempts.append(factory)
                return fail(ConnectError()) if len(attempts) < 3 else succeed('protocol')

        self.patch(tor, 'UNIXClientEndpoint', Endpoint)

        d = tor.connect_to_control_socket('/tor_control')
        self.assertNoResult(d)
        self.clock.advance(0.5)
        self.assertNoResult(d)
        self.clock.advance(0.5)
        self.assertEqual(self.successResultOf(d), 'protocol')

    def connect_pending(self):
        pending, self.pending = self.pending, []
        for d, fake in pending:
            d.callback(fake)

        self.publish_all()

    def test_the_services_configured_are_published_at_startup(self):
        self.set_tenants(25, True)
        self.pool = tor.Tor()
        self.addCleanup(self.pool.stop)
        self.publish_all()
        self.assertEqual([len(fake.created) for fake, _ in self.launched], [20, 5])

    def test_a_service_moved_is_published_until_the_other_instance_is_ready(self):
        self.start(25, False)
        first = self.launched[0][0].protocol

        self.slow = True
        self.load(25, True)
        self.assertEqual(self.sizes(), [20, 5])
        self.assertEqual(first.commands, [])

        self.connect_pending()
        self.assertEqual(sorted(first.commands), [f'DEL_ONION site{tid}' for tid in range(21, 26)])
        self.assertEqual(len(self.launched[1][0].created), 5)

    def test_a_move_given_up_leaves_the_services_where_they_are(self):
        self.start(25, False)

        self.slow = True
        self.load(25, True)
        self.load(25, False)
        self.assertEqual(self.sizes(), [25])
        self.assertEqual(self.launched[0][0].protocol.commands, [])
        self.assertEqual(len(self.launched[0][0].created), 25)

        self.assertTrue(self.launched[1][0].protocol.quitted)

        self.load(25, True)
        self.assertNotEqual(self.launched[1][1]['control_port'], self.launched[2][1]['control_port'])

    def test_an_instance_is_kept_until_its_services_are_published_by_the_first(self):
        self.start(25, True)

        self.slow = True
        self.launched[0][0].protocol.on_disconnect.callback(None)
        self.clock.advance(tor.RELAUNCH_DELAY)
        self.clock.advance(0)

        self.load(25, False)
        self.assertEqual(self.sizes(), [25, 0])
        self.assertFalse(self.launched[1][0].protocol.quitted)

        self.connect_pending()
        self.assertEqual(self.sizes(), [25])
        self.assertTrue(self.launched[1][0].protocol.quitted)

    def test_a_site_deleted_while_moved_is_withdrawn(self):
        self.start(21, False)

        self.slow = True
        self.load(21, True)
        self.load(20, True)
        self.assertEqual(self.launched[0][0].protocol.commands, ['DEL_ONION site21'])
        self.assertTrue(self.launched[1][0].protocol.quitted)

    def test_a_key_changed_while_moved_withdraws_the_previous_one(self):
        self.start(21, False)

        self.slow = True
        self.load(21, True)
        self.pool.load_onion_service(21, 'new.onion', 'newkey')
        self.assertEqual(self.launched[0][0].protocol.commands, ['DEL_ONION site21'])

        self.connect_pending()
        self.assertEqual([key for key, _ in self.launched[1][0].created], ['newkey'])
