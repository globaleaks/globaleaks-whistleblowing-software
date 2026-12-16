import json

from autobahn.twisted.websocket import WebSocketClientFactory, WebSocketClientProtocol
from twisted.internet import reactor
from twisted.internet.defer import Deferred, inlineCallbacks
from twisted.internet.task import deferLater
from twisted.trial import unittest
from twisted.web import resource, server

from globaleaks import models
from globaleaks.handlers.recipient import rtip
from globaleaks.orm import db_after_commit, transact
from globaleaks.rest.api import APIResourceWrapper
from globaleaks.sessions import Sessions
from globaleaks.tests import helpers
from globaleaks.utils import websocket
from globaleaks.utils.brotli import BrotliEncoderFactory


def next_reactor_turn():
    return deferLater(reactor, 0, lambda: None)


class FakeProtocol(websocket.Protocol):
    def __init__(self, tid=1):
        self.tid = tid
        self.closed = None
        self.messages = []
        self.auth_timeout = reactor.callLater(websocket.AUTH_TIMEOUT, lambda: None)

    def sendClose(self, code=None, reason=None):
        self.closed = code
        self.onClose(True, code, reason)

    def sendMessage(self, payload, isBinary=False):
        self.messages.append(json.loads(payload))

    def authenticate(self, session_id, proof=None):
        if proof is None:
            proof = helpers.make_dpop_proof('GET', '/ws', session_id)

        self.onMessage(json.dumps({'session': session_id, 'proof': proof.decode()}).encode(), False)


class TestProtocol(unittest.TestCase):
    def setUp(self):
        helpers.init_state()
        self.session = Sessions.new(1, 'receiver1', 1, 'receiver1', 'receiver')

    def tearDown(self):
        for client in list(websocket.clients):
            client.onClose(True, 1000, '')

        Sessions.clear()

    def test_authentication(self):
        client = FakeProtocol()
        client.authenticate(self.session.id)
        self.assertIsNone(client.closed)
        self.assertIn(client, websocket.clients)
        self.assertFalse(client.auth_timeout.active())

    def test_authentication_with_invalid_proof(self):
        client = FakeProtocol()
        client.authenticate(self.session.id, helpers.make_dpop_proof('GET', '/api/user/preferences', self.session.id))
        self.assertEqual(client.closed, 4001)
        self.assertNotIn(client, websocket.clients)

    def test_authentication_on_other_tenant(self):
        client = FakeProtocol(tid=2)
        client.authenticate(self.session.id)
        self.assertEqual(client.closed, 4001)

    def test_authentication_of_whistleblower(self):
        session = Sessions.new(1, 'wb', 1, 'wb', 'whistleblower')
        client = FakeProtocol()
        client.authenticate(session.id)
        self.assertEqual(client.closed, 4001)

    def test_notify(self):
        session = Sessions.new(1, 'receiver2', 1, 'receiver2', 'receiver')
        client1, client2, client3 = FakeProtocol(), FakeProtocol(), FakeProtocol()
        client1.authenticate(self.session.id)
        client2.authenticate(session.id)

        event = {'type': 'report_update', 'id': 'itip'}
        websocket.notify({'receiver1', 'receiver2'}, event, 'receiver1')

        self.assertEqual(client1.messages, [])
        self.assertEqual(client2.messages, [event])
        self.assertEqual(client3.messages, [])
        client3.onClose(True, 1000, '')

    def test_notify_after_session_end(self):
        client = FakeProtocol()
        client.authenticate(self.session.id)
        Sessions.revoke(1, 'receiver1')

        websocket.notify({'receiver1'}, {'type': 'report_update', 'id': 'itip'})

        self.assertEqual(client.messages, [])
        self.assertEqual(client.closed, 4001)
        self.assertNotIn(client, websocket.clients)


class TestAfterCommit(helpers.TestGL):
    @inlineCallbacks
    def test_run_on_commit_only(self):
        calls = []

        @transact
        def commit(session):
            db_after_commit(session, calls.append, 'commit')

        @transact
        def rollback(session):
            db_after_commit(session, calls.append, 'rollback')
            raise Exception

        yield commit()
        yield self.assertFailure(rollback(), Exception)
        yield next_reactor_turn()

        self.assertEqual(calls, ['commit'])


class TestReportUpdate(helpers.TestHandlerWithPopulatedDB):
    _handler = rtip.RTipCommentCollection

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()

        self.events = []
        self.patch(websocket, 'notify', lambda *args: self.events.append(args))

    @inlineCallbacks
    def test_comment(self):
        rtip_desc = (yield self.get_rtips())[0]
        user_ids = yield self.get_report_users(rtip_desc['id'])

        for visibility in ['public', 'internal', 'personal']:
            handler = self.request({'content': 'comment', 'visibility': visibility},
                                   role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.post(rtip_desc['id'])

        yield next_reactor_turn()

        event = {'type': 'report_update', 'id': rtip_desc['id']}
        self.assertEqual(self.events, [(user_ids, event, rtip_desc['receiver_id'])] * 2)

    @transact
    def get_report_users(self, session, itip_id):
        return {x[0] for x in session.query(models.ReceiverTip.receiver_id)
                                     .filter(models.ReceiverTip.internaltip_id == itip_id)}


class TestEndToEnd(helpers.TestGL):
    @inlineCallbacks
    def test_events(self):
        self.patch(APIResourceWrapper, 'should_redirect_https', lambda *args: False)

        site = server.Site(resource.EncodingResourceWrapper(APIResourceWrapper(), [BrotliEncoderFactory()]))
        port = reactor.listenTCP(0, site, interface='127.0.0.1')
        self.addCleanup(port.stopListening)

        session = Sessions.new(1, 'receiver1', 1, 'receiver1', 'receiver')
        received, closed = Deferred(), Deferred()

        class Client(WebSocketClientProtocol):
            def onOpen(self):
                proof = helpers.make_dpop_proof('GET', '/ws', session.id).decode()
                self.sendMessage(json.dumps({'session': session.id, 'proof': proof}).encode())

            def onMessage(self, payload, isBinary):
                received.callback(json.loads(payload))
                self.sendClose()

            def onClose(self, wasClean, code, reason):
                closed.callback(None)

        factory = WebSocketClientFactory('ws://127.0.0.1:%d/ws' % port.getHost().port)
        factory.protocol = Client
        reactor.connectTCP('127.0.0.1', port.getHost().port, factory)

        for _ in range(100):
            if websocket.clients:
                break

            yield deferLater(reactor, 0.01, lambda: None)

        self.assertTrue(websocket.clients)

        event = {'type': 'report_update', 'id': 'itip'}
        websocket.notify({'receiver1'}, event)

        self.assertEqual((yield received), event)
        yield closed
        yield deferLater(reactor, 0.1, lambda: None)
