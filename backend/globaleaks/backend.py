#   backend
#   *******
import sys
import traceback

from twisted.application import service
from twisted.internet import reactor, defer
from twisted.python.log import ILogObserver
from twisted.python.log import addObserver
from twisted.web import resource, server

from globaleaks.jobs import jobs_list
from globaleaks.jobs.job import JobsMonitor
from globaleaks.services import tor

from globaleaks.db import create_db, initialize_db, update_db, \
    sync_refresh_tenant_cache, sync_initialize_snimap
from globaleaks.rekeying import sync_check_cryptography
from globaleaks.rest.api import APIResourceWrapper
from globaleaks.sessions import Sessions
from globaleaks.settings import Settings
from globaleaks.state import State
from globaleaks.utils.brotli import BrotliEncoderFactory
from globaleaks.utils.log import log, open_log_file, log_formatter, LogObserver
from globaleaks.utils.sock import listen_tcp_on_sock, listen_tls_on_sock


def fail_startup(excep):
    log.err("ERROR: Cannot start GlobaLeaks. Please manually examine the exception.")
    log.err("EXCEPTION: %s", excep)
    log.debug('TRACE: %s', ''.join(traceback.format_exception(type(excep), excep, excep.__traceback__)))

    # Reported as a failure and not started again by systemd (RestartPreventExitStatus)
    State.exit_code = 78

    if reactor.running:
        reactor.stop()


class Request(server.Request):
    log_ip_and_ua = False


class Site(server.Site):
    requestFactory = Request

    def _openLogFile(self, path):
        return open_log_file(path, Settings.log_file_size, Settings.num_log_files)

    def acceptableProtocols(self):
        return [b"http/1.1"]   # limit supported protocols to http/1.1


class Service(service.Service):
    _shutdown = False

    def __init__(self):
        self.state = State
        self.arw = resource.EncodingResourceWrapper(APIResourceWrapper(), [BrotliEncoderFactory()])
        self.api_factory = Site(self.arw, logPath=Settings.accesslogfile, logFormatter=log_formatter)
        self.api_factory.displayTracebacks = False

    def start_jobs(self):
        for j in jobs_list:
            self.state.jobs.append(j())

        self.state.tor = tor.Tor()
        self.state.services.append(self.state.tor)

        self.state.jobs_monitor = JobsMonitor(self.state.jobs)

    def stop_jobs(self):
        deferred_list = []

        for j in self.state.jobs + self.state.services:
            deferred_list.append(defer.maybeDeferred(j.stop))

        if self.state.jobs_monitor is not None:
            deferred_list.append(self.state.jobs_monitor.stop())
            self.state.jobs_monitor = None

        return defer.DeferredList(deferred_list)

    def deferred_start(self):
        try:
            ret = update_db()

            if ret == -1 or self.state.settings.migrate_only:
                if ret == -1:
                    # A failed migration
                    State.exit_code = 78

                if reactor.running:
                    reactor.stop()
                return

            if ret == 0:
                create_db()
                initialize_db()

            # The limits on the callers protect a site in production; in development mode the callers
            # are the tests, which come faster than any threshold allows
            self.state.RateLimit.enabled = not self.state.settings.devel_mode

            # Not started without ML-KEM on a database holding hybrid keys
            sync_check_cryptography()

            # The keys of the reports kept by the sessions of a previous process
            Sessions.remove_all_tip_keys()

            for sock in self.state.http_socks:
                listen_tcp_on_sock(reactor, sock.fileno(), self.api_factory)

            for sock in self.state.https_socks:
                listen_tls_on_sock(reactor,
                                   fd=sock.fileno(),
                                   context_factory=self.state.snimap,
                                   factory=self.api_factory)

            sync_refresh_tenant_cache()
            sync_initialize_snimap()
            self.state.orm_tp.start()
            self.start_jobs()
            self.state.print_listening_interfaces()

        except Exception as excep:
            fail_startup(excep)

    def startService(self):
        reactor.callLater(0, self.deferred_start)

    @defer.inlineCallbacks
    def stopService(self):
        yield self.stop_jobs()
        yield self.state.orm_tp.stop()


try:
    application = service.Application('GlobaLeaks')

    logfile = open_log_file(Settings.logfile, Settings.log_file_size, Settings.num_log_files)

    if Settings.nodaemon:
        addObserver(LogObserver(logfile).emit)
    else:
         application.setComponent(ILogObserver, LogObserver(logfile).emit)

    Service().setServiceParent(application)
except Exception as excep:
    fail_startup(excep)
    # Exit with non-zero exit code to signal systemd/systemV
    sys.exit(55)
