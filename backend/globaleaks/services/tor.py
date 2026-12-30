# Implements configuration of Tor onion services
from collections import deque, namedtuple
from itertools import count

import txtorcon

from twisted.internet import reactor
from twisted.internet.defer import Deferred, DeferredList, inlineCallbacks
from twisted.internet.endpoints import UNIXClientEndpoint
from twisted.internet.error import ConnectError
from twisted.python.threadable import isInIOThread

from globaleaks.services.service import Service
from globaleaks.state import State
from globaleaks.utils.log import log
from globaleaks.utils.utility import deferred_sleep


__all__ = ['Tor']


ONION_SERVICES_PER_INSTANCE = 20
MAX_CONCURRENT_PUBLICATIONS = 5
PUBLICATION_TIMEOUT = 30
RELAUNCH_DELAY = 10
CONNECTION_ATTEMPTS = 60


OnionService = namedtuple('OnionService', ['tid', 'hostname', 'key'])


def run_in_reactor(f, *args):
    if isInIOThread():
        f(*args)
    else:
        reactor.callFromThread(f, *args)


@inlineCallbacks
def connect_to_control_socket(path):
    for attempt in range(1, CONNECTION_ATTEMPTS + 1):
        try:
            protocol = yield UNIXClientEndpoint(reactor, path).connect(txtorcon.TorProtocolFactory())
            return protocol
        except ConnectError:
            if attempt == CONNECTION_ATTEMPTS:
                raise

            yield deferred_sleep(0.5)


class TorInstance(Service):
    def __init__(self, index, pool):
        self.index = index
        self.pool = pool
        self.tor = None
        self.protocol = None
        self.print_startup_error = True
        self.services = {}
        self.leaving = {}
        self.queue = deque()
        self.publishing = set()

        Service.__init__(self)

    def launch(self):
        suffix = f'_{self.index}' if self.index else ''
        control_socket = State.settings.tor_control + suffix

        return txtorcon.launch(
            reactor,
            socks_port='unix:' + State.settings.socks_socket + suffix,
            control_port='unix:' + control_socket,
            connection_creator=lambda: self.connect(control_socket)
        )

    @inlineCallbacks
    def connect(self, control_socket):
        self.protocol = yield connect_to_control_socket(control_socket)

        if not self.running:
            self.terminate()

        return self.protocol

    def terminate(self):
        protocol = self.protocol
        d = Deferred()
        protocol.post_bootstrap.addBoth(lambda ret: (d.callback(None), ret)[1])
        d.addCallback(lambda _: protocol.queue_command('SIGNAL HALT'))
        d.addErrback(lambda failure: log.debug('Tor instance %d closed the connection: %s', self.index, failure.getErrorMessage()))
        return d

    @inlineCallbacks
    def operation(self):
        try:
            tor = yield self.launch()
        except Exception as e:
            self.protocol = None

            if self.running:
                if self.print_startup_error:
                    self.print_startup_error = False
                    log.err('Failed to initialize Tor instance %d; error: %s', self.index, e)

                yield deferred_sleep(RELAUNCH_DELAY)

            return

        if not self.running:
            return

        log.err('Successfully connected to Tor instance %d', self.index)

        self.print_startup_error = True
        self.tor = tor
        self.queue = deque(self.services.values())
        disconnected = tor.protocol.on_disconnect = Deferred()
        self.publish_next()

        try:
            yield disconnected
        except Exception as e:
            log.debug('Tor instance %d disconnected: %s', self.index, e)

        self.tor = self.protocol = None
        self.queue.clear()
        self.publishing.clear()
        self.leaving.clear()
        self.pool.stop_unused_instances()

        if self.running:
            log.err('Tor instance %d terminated; launching it again', self.index)
            yield deferred_sleep(RELAUNCH_DELAY)

    def stop(self):
        super().stop()
        return self.terminate() if self.protocol else None

    def add(self, service):
        leaving = self.leaving.pop(service.tid, None)
        self.services[service.tid] = service

        if leaving == service:
            return

        if leaving:
            self.withdraw(leaving)

        if self.tor:
            self.queue.append(service)
            self.publish_next()

    def remove(self, tid):
        self.release(tid)

        service = self.services.pop(tid, None)
        if service in self.queue:
            self.queue.remove(service)
        elif service:
            self.withdraw(service)

    def leave(self, tid):
        service = self.services.pop(tid)
        if service in self.queue:
            self.queue.remove(service)
        elif self.tor:
            self.leaving[tid] = service

    def release(self, tid):
        service = self.leaving.pop(tid, None)
        if service:
            self.withdraw(service)

    def withdraw(self, service):
        if self.tor:
            d = self.tor.protocol.queue_command('DEL_ONION ' + service.hostname.split('.')[0])
            d.addErrback(lambda failure: log.debug('Unable to withdraw the onion service %s: %s', service.hostname, failure.getErrorMessage()))

    def publish_next(self):
        while self.tor and self.queue and len(self.publishing) < MAX_CONCURRENT_PUBLICATIONS:
            self.publish(self.queue.popleft())

    def publish(self, service):
        tid, hostname, key = service
        tor = self.tor

        self.pool.release(self, tid)
        self.publishing.add(service)

        log.err('Setting up the onion service %s', hostname, tid=tid)

        def release():
            if self.tor is tor and service in self.publishing:
                self.publishing.remove(service)
                self.publish_next()

        timeout = reactor.callLater(PUBLICATION_TIMEOUT, release)

        def on_success(_):
            if self.tor is not tor:
                return

            if service in (self.services.get(tid), self.leaving.get(tid)):
                log.err('Initialization of onion-service %s completed.', hostname, tid=tid)
            else:
                self.withdraw(service)

        def on_failure(failure):
            if self.tor is tor:
                log.err('Unable to publish the onion service %s: %s', hostname, failure.getErrorMessage(), tid=tid)

        def on_end(_):
            if timeout.active():
                timeout.cancel()

            release()

        d = tor.create_onion_service(['80 localhost:8083'], private_key=key)
        d.addCallbacks(on_success, on_failure)
        d.addBoth(on_end)


class Tor:
    state = State

    def __init__(self):
        self.indexes = count()
        self.instances = []
        self.create_instance()
        self.load_all_onion_services()

    def create_instance(self):
        instance = TorInstance(next(self.indexes), self)
        self.instances.append(instance)
        return instance

    def stop(self):
        instances, self.instances = self.instances, []
        deferreds = [instance.stop() for instance in instances]
        return DeferredList([d for d in deferreds if d], consumeErrors=True)

    def release(self, publisher, tid):
        for instance in self.instances:
            if instance is not publisher:
                instance.release(tid)

        self.stop_unused_instances()

    def stop_unused_instances(self):
        for instance in self.instances[1:]:
            if not instance.services and not instance.leaving:
                self.instances.remove(instance)
                instance.stop()

    def multiple_instances_enabled(self):
        return 1 in self.state.tenants and bool(self.state.tenants[1].cache.get('tor_multiple_instances', False))

    def assign(self, service, multiple):
        if not multiple:
            return self.instances[0]

        free = [i for i in self.instances if len(i.services) < ONION_SERVICES_PER_INSTANCE]
        if not free:
            return self.create_instance()

        return next((i for i in free if service.tid in i.leaving), free[0])

    def load_onion_service(self, tid, hostname, key):
        if tid in self.state.tenants and self.state.tenants[tid].cache.get('onionservice_enable', False):
            run_in_reactor(self._load_onion_service, OnionService(tid, hostname, key), self.multiple_instances_enabled())

    def _load_onion_service(self, service, multiple):
        if not self.instances:
            return

        instance = next((i for i in self.instances if service.tid in i.services), None)
        if instance is None:
            self.assign(service, multiple).add(service)
        elif instance.services[service.tid].key != service.key:
            for i in self.instances:
                i.remove(service.tid)

            instance.add(service)

    def unload_onion_service(self, tid):
        run_in_reactor(self._unload_onion_service, tid)

    def _unload_onion_service(self, tid):
        for instance in self.instances:
            instance.remove(tid)

        self.stop_unused_instances()

    def load_all_onion_services(self):
        services = {}
        for tid, tenant in sorted(self.state.tenants.items(), key=lambda item: item[0]):
            cache = tenant.cache
            if cache.get('onionservice_enable', False) and cache.get('tor_onion_key', ''):
                services[tid] = OnionService(tid, cache.onionservice, cache.tor_onion_key)

        run_in_reactor(self._load_all_onion_services, services, self.multiple_instances_enabled())

    def _load_all_onion_services(self, services, multiple):
        for instance in self.instances:
            for tid in (instance.services.keys() | instance.leaving.keys()) - services.keys():
                instance.remove(tid)

        for index, instance in enumerate(list(self.instances)):
            limit = ONION_SERVICES_PER_INSTANCE if multiple else 0
            if multiple or index:
                for tid in sorted(instance.services)[limit:]:
                    instance.leave(tid)
                    self.assign(services[tid], multiple).add(services[tid])

        for service in services.values():
            self._load_onion_service(service, multiple)

        self.stop_unused_instances()
