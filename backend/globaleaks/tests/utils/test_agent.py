from twisted.internet import defer, protocol, reactor
from twisted.internet.defer import inlineCallbacks
from twisted.trial import unittest
from twisted.web import resource, server

from globaleaks.utils import agent
from globaleaks.utils.agent import get_page, get_web_agent


class MuteProtocol(protocol.Protocol):
    """
    A server that accepts the connections and stops answering after
    sending what it is given
    """
    def connectionMade(self):
        self.factory.connections.append(self)
        self.closed = defer.Deferred()
        self.transport.write(self.factory.answer)

    def connectionLost(self, reason):
        self.closed.callback(None)


class Page(resource.Resource):
    isLeaf = True

    def __init__(self, content):
        resource.Resource.__init__(self)
        self.content = content

    def render_GET(self, request):
        return self.content


class TestGetPage(unittest.TestCase):
    def listen(self, factory):
        port = reactor.listenTCP(0, factory, interface='127.0.0.1')
        self.addCleanup(port.stopListening)
        return b'http://127.0.0.1:%d/' % port.getHost().port

    def serve(self, content):
        site = server.Site(Page(content))
        # the access log of the site is not of interest
        site.log = lambda _: None
        return self.listen(site)

    @inlineCallbacks
    def test_a_page_is_fetched(self):
        url = self.serve(b'content')

        page = yield get_page(get_web_agent(), url)

        self.assertEqual(page, b'content')

    @inlineCallbacks
    def test_a_server_that_does_not_answer_is_given_up_after_a_timeout(self):
        """
        A server accepting the connection and stopping to answer, before
        the headers or in the middle of the body, kept the request, and the
        job issuing it, waiting forever
        """
        self.patch(agent, 'PAGE_TIMEOUT', 0.5)

        for answer in [b'', b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\npartial']:
            factory = protocol.Factory.forProtocol(MuteProtocol)
            factory.connections = []
            factory.answer = answer
            url = self.listen(factory)

            yield self.assertFailure(get_page(get_web_agent(), url), defer.TimeoutError)

            yield defer.gatherResults([c.closed for c in factory.connections])
