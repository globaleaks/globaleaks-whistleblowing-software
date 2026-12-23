from globaleaks.utils.socks import SOCKS5Agent

from twisted.internet import reactor
from twisted.internet.defer import Deferred, TimeoutError
from twisted.internet.endpoints import UNIXClientEndpoint
from twisted.internet.protocol import Protocol, connectionDone
from twisted.python.failure import Failure
from twisted.web.client import Agent, ResponseDone

# The time given to a request
PAGE_TIMEOUT = 60


def get_tor_agent(socks_socket):
    """
    An HTTP agent that uses SOCKS5 to proxy all requests through the socks_socket

    The SOCKS listener is exposed by the locally launched tor daemon as a
    unix-domain socket protected by filesystem permissions, so that no other
    local process can impersonate it by pre-binding a fixed TCP port.
    :param socks_socket: the path of the tor SOCKS unix-domain socket
    :return: an initialized agent using the specified socks config
    """
    tor_server_endpoint = UNIXClientEndpoint(reactor, socks_socket)

    return SOCKS5Agent(reactor, proxy_endpoint=tor_server_endpoint)


def get_web_agent():
    """An HTTP agent that connects to the web without using Tor
    :return: A simple initialized agent
    """
    return Agent(reactor, connectTimeout=5)


class BodyReader(Protocol):
    """
    A protocol collecting the body of a response, as readBody, that closes
    its connection when cancelled: readBody closes it by abortConnection, that
    the transport of a response has not, and cancelled leaves it open
    """
    def __init__(self, finished):
        self.finished = finished
        self.chunks = []

    def abort(self):
        # The transport of a response is its connection seen as a producer
        self.transport.stopProducing()

    def dataReceived(self, data):
        if self.chunks is not None:
            self.chunks.append(data)

    def connectionLost(self, reason=connectionDone):
        if self.chunks is None:
            return

        chunks, self.chunks = self.chunks, None

        # A response without a length ended by the closing of its connection
        # could be cut short: refused as by readBody (PartialDownloadError)
        if reason.check(ResponseDone):
            self.finished.callback(b''.join(chunks))
        else:
            self.finished.errback(reason)


def read_body(response):
    reader = None

    def cancel(_):
        reader.chunks = None
        reader.abort()

    finished = Deferred(cancel)
    reader = BodyReader(finished)
    response.deliverBody(reader)
    return finished


def get_page(agent, url):
    """Perform a get request to the specified url and return response content

    The request is given up after a timeout: the jobs fetching a page do not
    run again before the request has ended, and a server that accepts the
    connection and never answers would stop them for good.
    :param agent: An agent to be used to issue the request
    :param url: A url to be fetched
    :return: A content returned by the url resource
    """
    def timed_out(_, timeout):
        return Failure(TimeoutError("No response after %s seconds" % timeout))

    return agent.request(b'GET', url).addCallback(read_body).addTimeout(PAGE_TIMEOUT, reactor, timed_out)
