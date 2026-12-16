import json

from autobahn.twisted.resource import WebSocketResource
from autobahn.twisted.websocket import WebSocketServerFactory, WebSocketServerProtocol
from twisted.internet import reactor

from globaleaks import models
from globaleaks.orm import db_after_commit
from globaleaks.sessions import Sessions
from globaleaks.utils import dpop
from globaleaks.utils.crypto import sha256

AUTH_TIMEOUT = 10

clients = set()


class Protocol(WebSocketServerProtocol):
    tid = None
    session_key = None
    user_id = None
    auth_timeout = None

    def connectionMade(self):
        self.tid = self.factory.pending_tid
        super().connectionMade()

    def onOpen(self):
        self.auth_timeout = reactor.callLater(AUTH_TIMEOUT, self.sendClose, 4001)

    def onClose(self, wasClean, code, reason):
        clients.discard(self)
        if self.auth_timeout and self.auth_timeout.active():
            self.auth_timeout.cancel()

    def onMessage(self, payload, isBinary):
        if self.user_id is not None:
            return

        try:
            data = json.loads(payload)
            session = Sessions.get(data['session'])
            dpop.verify_dpop_proof(data['proof'].encode(), 'GET', '/ws',
                                   thumbprint=session.dpop_jkt,
                                   ath=dpop.compute_ath(data['session']))
        except Exception:
            session = None

        if session is None or session.tid != self.tid or session.role not in ('receiver', 'transmitter'):
            self.sendClose(4001)
            return

        self.auth_timeout.cancel()
        self.session_key = sha256(data['session'])
        self.user_id = session.user_id
        clients.add(self)

    def send(self, event):
        if self.session_key not in Sessions:
            self.sendClose(4001)
            return

        self.sendMessage(json.dumps(event).encode())


class Resource(WebSocketResource):
    def __init__(self):
        factory = WebSocketServerFactory(server="GlobaLeaks")
        factory.protocol = Protocol
        factory.pending_tid = None
        factory.setProtocolOptions(maxMessagePayloadSize=4096,
                                   autoPingInterval=30,
                                   autoPingTimeout=30)
        super().__init__(factory)

    def render(self, request):
        self._factory.pending_tid = request.tid
        try:
            return super().render(request)
        finally:
            self._factory.pending_tid = None


def db_push_report_update(session, itip_id, user_id=None):
    user_ids = {x[0] for x in session.query(models.ReceiverTip.receiver_id)
                                     .filter(models.ReceiverTip.internaltip_id == itip_id)}

    db_after_commit(session, notify, user_ids, {'type': 'report_update', 'id': itip_id}, user_id)


def notify(user_ids, event, exclude=None):
    for client in list(clients):
        if client.user_id in user_ids and client.user_id != exclude:
            client.send(event)
