import base64
import copy
import glob
import hashlib
import json
import os
import threading

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from nacl.utils import random as nacl_random

from globaleaks.rest import errors
from globaleaks.settings import Settings
from globaleaks.state import State
from globaleaks.utils.crypto import sha256, GCE
from globaleaks.utils.objectdict import ObjectDict
from globaleaks.utils.tempdict import TempDict
from globaleaks.utils.utility import uuid4


# The files of the keys of the reports opened by the sessions (see SessionsFactory.load_tip_keys)
TIP_KEYS_PREFIX = 'tipkeys-'


def tip_key_copy_hash(copy):
    """
    The hash binding a key of a report kept by a session to the copy it has
    been opened from (see SessionsFactory.load_tip_keys)
    """
    return hashlib.sha256(copy.encode()).hexdigest()


def _tip_keys_path(hashed_session_id):
    # Named by the hashed id of the session alone, that the server keeps: the
    # name tells nothing of the user. On the ramdisk, as the reset tokens: the
    # keys of the reports are never written to the disk
    if isinstance(hashed_session_id, bytes):
        hashed_session_id = hashed_session_id.decode()

    return os.path.join(Settings.ramdisk_path, TIP_KEYS_PREFIX + hashed_session_id)


def _tip_keys_key(session_id):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b'GlobaLeaks: the keys of the reports of a session').derive(bytes.fromhex(session_id))


def _remove_tip_keys(pattern):
    for path in glob.glob(os.path.join(Settings.ramdisk_path, pattern)):
        try:
            os.unlink(path)
        except OSError:
            pass


class Session(dict):
    def __init__(self, tid, user_id, user_tid, user_username, user_role, cc='', ek=False, roles=None,
                 permissions=None, sk=''):
        if isinstance(sk, bytes):
            sk = sk.decode()

        dict.__init__(self, {
          'id': nacl_random(32).hex(),
          'cc': cc,
          'ek': ek,
          'sk': sk,
          'expireCall': None
        })

        self.attrs = {
            'tid': tid,
            'user_id': user_id,
            'user_tid': user_tid,
            'username': user_username,
            'role': user_role,
            'idp_id': '',
            'roles': roles or [],
            'files': [],
            # The identifiers given by the client to the files whose upload the
            # session has completed (see BaseHandler.process_file_upload)
            'uploaded_files': set(),
            'token': State.tokens.new(tid),
            'properties': {},
            'permissions': ObjectDict(),
            # RFC 9449 DPoP binding: thumbprint (jkt) of the client public key
            # bound to this session.
            'dpop_jkt': '',
            # The (hashed) id of the session from which this session has been
            # opened (e.g. by an administrator of the root tenant on another
            # tenant): this session ends with it (see SessionsFactory)
            'parent': None
        }

        if permissions:
            self.attrs['permissions'] = permissions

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
        session.sk = GCE.symmetric_encrypt(key, self.sk)
        return session

    def decrypt(self, key):
        key = bytes.fromhex(key)
        self.cc = GCE.symmetric_decrypt(key, self.cc)
        self.sk = GCE.symmetric_decrypt(key, self.sk).decode()

    def get_time(self):
        return self.expireCall.getTime() if self.expireCall else 0

    def has_permission(self, permission):
        # The settings are delegated to recipients alone: a profile holding them keeps them out of the
        # sessions of its other roles
        if permission == 'can_manage_settings' and self.role not in ('admin', 'receiver'):
            return False

        return self.permissions.get(permission, False)

    def serialize(self):
        return {
            'id': self.id,
            'user_id': self.user_id,
            'username': self.username,
            'role': self.role,
            'session_expiration': self.get_time(),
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

        # {user id: number of the removals of the keys of its reports} (see tip_keys_epoch)
        self.tip_keys_epochs = {}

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

            # The keys of the reports opened by the session end with it
            if value is not None:
                _remove_tip_keys(os.path.basename(_tip_keys_path(key)) + '*')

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
            self.remove_all_tip_keys()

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

        return None

    def revoke(self, tid, user_id):
        with self.lock:
            for k, v in list(self.items()):
                if v.tid == tid and v.user_id == user_id:
                    del self[k]

    def revoke_user(self, user_tid, user_id):
        for k, v in list(self.items()):
            if v.user_tid == user_tid and v.user_id == user_id:
                del self[k]

    def new(self, tid, user_id, user_tid, user_username, user_role, cc='', ek=False, roles=None,
            permissions=None, sk='', dpop_jkt='', parent=None):
        """
        :param parent: The (hashed) id of the session from which the session is opened
        """
        with self.lock:
            self.revoke(tid, user_id)
            session = Session(tid, user_id, user_tid, user_username, user_role,
                              cc, ek, roles, permissions, sk)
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

    def load_tip_keys(self, session_id):
        """
        Return the keys of the reports opened by a session, by report id,
        as tuples (hash of the copy, key); an empty dictionary if missing or
        unreadable

        The key of a report is kept by each recipient in a copy encrypted for
        its public key, opened with the hybrid KEM in about one millisecond:
        the list of the reports, that opens the key of each of them, opens
        them once per session and keeps them in a file of the temporary
        directory, opening the following times only the ones it lacks.

        The file is encrypted with a key derived from the id of the session,
        held in clear only by its client, the server keeping it hashed: as the
        private key of the user, that the session keeps encrypted with it, it
        is opened only while serving a request of the session. It is removed
        when the session ends and when the user loses the access to a report
        (see remove_tip_keys); each key is bound to the copy it has been
        opened from, and is not used once that changes (e.g. a key upgraded).

        :param session_id: The id of the session in clear
        """
        try:
            with open(_tip_keys_path(sha256(session_id)), 'rb') as f:
                data = f.read()

            entries = json.loads(GCE.symmetric_decrypt(_tip_keys_key(session_id), data))
            return {itip_id: (h, base64.b64decode(k)) for itip_id, (h, k) in entries.items()}
        except Exception:
            return {}

    def store_tip_keys(self, session_id, entries):
        """
        Keep the keys of the reports opened by a session, replacing the ones
        kept before (see load_tip_keys)

        The file is written aside and renamed: a request reading it at the
        same time reads either version, two writing it keep one of them, the
        keys missing from it being opened again.

        :param session_id: The id of the session in clear
        """
        path = _tip_keys_path(sha256(session_id))
        tmp = path + '.' + nacl_random(8).hex()

        data = json.dumps({itip_id: [h, base64.b64encode(k).decode()] for itip_id, (h, k) in entries.items()})
        data = GCE.symmetric_encrypt(_tip_keys_key(session_id), data.encode())

        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as f:
                f.write(data)

            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass

            raise

    def remove_tip_keys(self, user_id):
        """
        Remove the keys of the reports kept by all the sessions of a user
        (e.g. losing the access to a report)

        Run in the thread of the reactor, that handles the sessions (see
        TempDict.in_reactor)
        """
        self.in_reactor(self._remove_tip_keys_of_user, user_id)

    def _remove_tip_keys_of_user(self, user_id):
        self.tip_keys_epochs[user_id] = self.tip_keys_epochs.get(user_id, 0) + 1

        for key, session in list(dict.items(self)):
            if session.user_id == user_id:
                _remove_tip_keys(os.path.basename(_tip_keys_path(key)) + '*')

    def tip_keys_epoch(self, user_id):
        """
        The number of the removals of the keys of a user (see remove_tip_keys)

        A request reads it before reading the database and checks it after
        storing the keys it opened: a removal in between (e.g. a revocation)
        would otherwise be undone by a request opening the keys of a report
        before it
        """
        return self.tip_keys_epochs.get(user_id, 0)

    def tip_keys_still_valid(self, session_id, user_id, epoch):
        """
        Return True if the keys stored by a request may be kept: its session
        is still open and no removal of the keys of the user happened since
        it read the epoch (see tip_keys_epoch); otherwise the file is removed
        """
        hashed_id = sha256(session_id)
        if dict.get(self, hashed_id) is not None and self.tip_keys_epoch(user_id) == epoch:
            return True

        _remove_tip_keys(os.path.basename(_tip_keys_path(hashed_id)) + '*')
        return False

    def remove_all_tip_keys(self):
        """
        Remove the keys of the reports kept by all the sessions (e.g. of a
        previous process, whose sessions are over)
        """
        _remove_tip_keys(TIP_KEYS_PREFIX + '*')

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

    return Sessions.new(tid, uuid4(), tid, 'whistleblower', 'whistleblower', prv_key, dpop_jkt=dpop_jkt)
