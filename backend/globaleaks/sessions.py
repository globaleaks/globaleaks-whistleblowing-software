import copy
import threading
from nacl.utils import random as nacl_random
from globaleaks.rest import errors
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
            # The identifiers given by the client to the files whose upload the
            # session has completed (see BaseHandler.process_file_upload)
            'uploaded_files': set(),
            'token': State.tokens.new(tid),
            'properties': {},
            'permissions': {},
            # RFC 9449 DPoP binding: thumbprint (jkt) of the client public key
            # bound to this session.
            'dpop_jkt': '',
            # The (hashed) id of the session from which this session has been
            # opened (e.g. by an administrator of the root tenant on another
            # tenant): this session ends with it (see SessionsFactory)
            'parent': None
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
    """
    Extends TempDict to provide session management functions ontop of temp session keys

    A session opened from another one (see Session.parent) ends when the
    session it has been opened from ends, by logout, revocation or
    expiration; its activity keeps that session alive as well.
    """
    reset_timeout_on_access = False

    def __init__(self, *args, **kwargs):
        TempDict.__init__(self, *args, **kwargs)

        # {(hashed) id of a session: (hashed) ids of the sessions opened from it}
        self.children = {}

        # The sessions are opened and revoked by the reactor and by the
        # threads of the transactions (e.g. at the login, at the change of a
        # user): a session opened from another one while that one is being
        # revoked would not end with it
        self.lock = threading.RLock()

    def __setitem__(self, key, value):
        with self.lock:
            # A session opened from one that has ended meanwhile would not end with it
            if value.parent and not dict.__contains__(self, value.parent):
                raise errors.InvalidAuthentication

            TempDict.__setitem__(self, key, value)

            if value.parent:
                self.children.setdefault(value.parent, set()).add(key)

    def __delitem__(self, key):
        with self.lock:
            value = dict.get(self, key)

            TempDict.__delitem__(self, key)

            if value is not None and value.parent in self.children:
                self.children[value.parent].discard(key)
                if not self.children[value.parent]:
                    del self.children[value.parent]

            for child in self.children.pop(key, ()):
                del self[child]

    def clear(self):
        with self.lock:
            TempDict.clear(self)
            self.children.clear()

    def reset_timeout(self, value):
        # The files uploaded for a report still to be sent are kept as long
        # as the session holding them: they would otherwise expire, and be
        # missing from the report, when its writing takes longer than their timeout
        if value is not None:
            for uploaded_file in value.files:
                State.TempUploadFiles.reset_timeout(uploaded_file['body'])

        while value is not None:
            TempDict.reset_timeout(self, value)
            value = dict.get(self, value.parent) if value.parent else None

    def get(self, key):
        session = TempDict.get(self, sha256(key))

        if session is not None:
            decrypted_copy = copy.copy(session)
            decrypted_copy.decrypt(key)
            return decrypted_copy

    def revoke(self, tid, user_id):
        with self.lock:
            for k, v in list(self.items()):
                if v.tid == tid and v.user_id == user_id:
                    del self[k]

    def new(self, tid, user_id, user_tid, user_role, cc='', ek='', dpop_jkt='', parent=None):
        """
        :param parent: The (hashed) id of the session from which the session is opened
        """
        with self.lock:
            self.revoke(tid, user_id)
            session = Session(tid, user_id, user_tid, user_role, cc, ek)
            session.dpop_jkt = dpop_jkt
            session.parent = parent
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
        with self.lock:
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
