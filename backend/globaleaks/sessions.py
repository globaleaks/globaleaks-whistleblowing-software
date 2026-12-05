import copy
from nacl.utils import random as nacl_random
from globaleaks.settings import Settings
from globaleaks.state import State
from globaleaks.utils.crypto import sha256, GCE
from globaleaks.utils.tempdict import TempDict
from globaleaks.utils.utility import uuid4


class Session(dict):
    def __init__(self, tid, user_id, user_tid, user_role, cc='', ek=False):
        dict.__init__(self, {
          'id': nacl_random(32).hex(),
          'cc': cc,
          'expireCall': None
        })

        self.attrs = {
            'tid': tid,
            'user_id': user_id,
            'user_tid': user_tid,
            'username': '',
            'role': user_role,
            'ek': ek,
            'files': [],
            'token': State.tokens.new(tid),
            'properties': {},
            'permissions': {},
            # RFC 9449 DPoP binding: thumbprint (jkt) of the client public key
            # bound to this session.
            'dpop_jkt': ''
        }

    def __getattr__(self, name):
        if name in self or name == 'attrs':
            return self[name]
        elif name in self.attrs:
            return self.attrs[name]
        else:
            raise AttributeError

    def __setattr__(self, name, value):
        if name in self or name == 'attrs':
            self[name] = value
        else:
            self.attrs[name] = value

    def encrypt(self):
        session = copy.copy(self)
        key = bytes.fromhex(self.id)
        session.id = sha256(self.id)
        session.cc = GCE.symmetric_encrypt(key, self.cc)
        return session

    def decrypt(self, key):
        key = bytes.fromhex(key)
        self.cc = GCE.symmetric_decrypt(key, self.cc)

    def getTime(self):
        return self.expireCall.getTime() if self.expireCall else 0

    def has_permission(self, permission):
        return self.permissions.get(permission, False)

    def serialize(self):
        return {
            'id': self.id,
            'user_id': self.user_id,
            'username': self.username,
            'role': self.role,
            'session_expiration': self.getTime(),
            'properties': self.properties,
            'permissions': self.permissions,
            'token': self.token.serialize()
        }


class SessionsFactory(TempDict):
    """Extends TempDict to provide session management functions ontop of temp session keys"""
    reset_timeout_on_access = False

    def get(self, key):
        session = TempDict.get(self, sha256(key))

        if session is not None:
            decrypted_copy = copy.copy(session)
            decrypted_copy.decrypt(key)
            return decrypted_copy

    def revoke(self, tid, user_id):
        for k, v in list(self.items()):
            if v.tid == tid and v.user_id == user_id:
                del self[k]

    def new(self, tid, user_id, user_tid, user_role, cc='', ek='', dpop_jkt=''):
        self.revoke(tid, user_id)
        session = Session(tid, user_id, user_tid, user_role, cc, ek)
        session.dpop_jkt = dpop_jkt
        encrypted_session = session.encrypt()
        self[encrypted_session.id] = encrypted_session
        return session

    def update_cc(self, session_id, cc):
        """
        Update the private key stored in a session (e.g. after a key upgrade)

        :param session_id: The id of the session in clear (the key encrypting
                           its private key), not the hashed id of the copies
                           returned by get
        :return: True if the session has been updated
        """
        stored = dict.get(self, sha256(session_id))
        if stored is None:
            return False

        stored.cc = GCE.symmetric_encrypt(bytes.fromhex(session_id), cc)
        return True

    def regenerate(self, session, dpop_jkt=None):
        del self[session.id]
        session.id = nacl_random(32).hex()
        # A regenerated session (e.g. cross-tenant handoff) is presented by a
        # freshly loaded client with a new key pair: rebind the thumbprint so
        # the handoff is bound to the new key.
        if dpop_jkt is not None:
            session.dpop_jkt = dpop_jkt
        encrypted_session = session.encrypt()
        self[encrypted_session.id] = encrypted_session
        return session


Sessions = SessionsFactory(timeout=Settings.authentication_lifetime)


def initialize_submission_session(tid, dpop_jkt='', prv_key=None):
    """
    :param prv_key: The private key of the whistleblower, generated if not provided
    """
    if prv_key is None:
        prv_key, _ = GCE.generate_keypair()

    return Sessions.new(tid, uuid4(), tid, 'whistleblower', prv_key, dpop_jkt=dpop_jkt)
