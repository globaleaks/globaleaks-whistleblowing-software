# Handlers dealing with platform authentication
import threading

from datetime import timedelta
from sqlalchemy import exists, func, or_, and_
from sqlalchemy.orm import joinedload
from nacl.encoding import Base64Encoder
from twisted.internet import reactor
from twisted.internet.defer import CancelledError, inlineCallbacks
from twisted.internet.threads import deferToThread, deferToThreadPool
from twisted.python.threadpool import ThreadPool

import globaleaks.handlers.auth.token  # noqa: F401
from globaleaks.handlers.admin.user import db_create_user
from globaleaks.handlers.admin.user_profile import db_resolve_default_user_profile
from globaleaks.handlers.base import connection_check, BaseHandler
from globaleaks.handlers.user import user_permissions
from globaleaks.handlers.user.keys import db_share_site_keys
from globaleaks.models import InternalTip, User, UserProfile

from globaleaks.models.config import ConfigFactory
from globaleaks.orm import db_log, db_write_lock, transact, tw
from globaleaks.rekeying import db_has_escrow_key, db_pq_user_key, db_rekey_user, db_rekey_whistleblower, \
    enqueue_user, enqueue_whistleblower
from globaleaks.rest import errors, requests
from globaleaks.sessions import initialize_submission_session, Sessions
from globaleaks.state import State
from globaleaks.utils.crypto import GCE, sha256
from globaleaks.utils.log import log
from globaleaks.utils.objectdict import ObjectDict
from globaleaks.utils.utility import datetime_now
from globaleaks.db import refresh_tenant_cache


# The keys of the receipts and of the passwords of the previous kind are
# derived by the server, each taking seconds, one at a time (see GCE.argon2id).
# They are derived on a thread of their own before the transaction of the
# login, of the submission or of the change of the receipt: on the threads of
# the pool of the transactions a row of such requests held every thread and
# stopped the transactions of every tenant.
#
# The requests wait for their turn; beyond LEGACY_KDF_MAX_PENDING of them,
# around a minute of derivations, a login is refused in place of queued. The
# receipts of the reports being submitted always wait; the changes of a
# receipt are refused as the logins.
LEGACY_KDF_MAX_PENDING = 16
legacy_kdf_pool = None
legacy_kdf_pending = 0


def get_legacy_kdf_pool():
    global legacy_kdf_pool

    if legacy_kdf_pool is None:
        legacy_kdf_pool = ThreadPool(1, 1, 'legacy_kdf')
        legacy_kdf_pool.start()
        reactor.addSystemEventTrigger('during', 'shutdown', legacy_kdf_pool.stop)

    return legacy_kdf_pool


def legacy_kdf_done():
    global legacy_kdf_pending
    legacy_kdf_pending -= 1


def legacy_kdf_derive(cancelled, derive, *args):
    """
    Derive a key on the thread of the derivations

    A derivation is counted among the pending ones until its turn is over,
    and not until its request is: the request of a client that closes its
    connection is cancelled at once (see rest.api) while its derivation
    remains queued, and counted as over would leave room for others without
    any limit. The key of a request already cancelled is not derived.
    """
    try:
        if cancelled.is_set():
            return None

        return derive(*args)
    finally:
        reactor.callFromThread(legacy_kdf_done)


@inlineCallbacks
def legacy_kdf_run(derive, *args, refusable=True):
    """
    Run a derivation on the thread of the derivations, refused beyond
    LEGACY_KDF_MAX_PENDING pending ones

    :param refusable: False for the derivations that wait for their turn
                      whatever the queue (e.g. of a report being submitted,
                      that is not to be lost to the logins of others)
    """
    global legacy_kdf_pending

    if refusable and legacy_kdf_pending >= LEGACY_KDF_MAX_PENDING:
        raise errors.ForbiddenOperation

    legacy_kdf_pending += 1

    cancelled = threading.Event()

    try:
        d = deferToThreadPool(reactor, get_legacy_kdf_pool(), legacy_kdf_derive, cancelled, derive, *args)
    except Exception:
        # Not queued (e.g. the pool stopped at the shutdown): not pending
        legacy_kdf_done()
        raise

    try:
        return (yield d)
    except CancelledError:
        cancelled.set()
        raise


@inlineCallbacks
def legacy_calculate_key_and_hash(secret, salt):
    """
    Derive the key and the hash of a receipt or of a password of the previous kind

    :param salt: The salt, None if no key is to be derived
    :return: A tuple (salt, key, hash) for the transaction of the login, with
             no key if its derivation has failed, or None if no key is to be derived
    """
    if not salt:
        return None

    try:
        key, hash = yield legacy_kdf_run(GCE.calculate_key_and_hash, secret, salt)
    except (CancelledError, errors.ForbiddenOperation):
        raise
    except Exception:
        return salt, None, None

    return salt, key, hash


def db_get_legacy_key_and_hash(derived, secret, salt):
    """
    Return the key and the hash derived before the transaction (see
    legacy_calculate_key_and_hash), deriving them only if not provided for the salt
    """
    if derived is not None and derived[0] == salt:
        if derived[1] is None:
            raise errors.InvalidAuthentication

        return derived[1], derived[2]

    return GCE.calculate_key_and_hash(secret, salt)


def db_receipt_auth_is_legacy(session, tid):
    # Legacy server-hashed mode while any pre-key receipt_hash (length < 64) remains.
    return session.query(exists().where(and_(InternalTip.tid == tid,
                                              func.length(InternalTip.receipt_hash) < 64))).scalar()


def db_bind_idp_identity(session, tid, user, subject):
    """
    Bind a user to the identity of the identity provider

    :param session: An ORM session
    :param tid: A tenant ID
    :param user: The user being authenticated
    :param subject: The subject of the token issued by the identity provider
    """
    if not subject:
        raise errors.InvalidAuthentication

    if user.idp_id:
        if user.idp_id != subject:
            raise errors.InvalidAuthentication

        return

    # An identity binds to a single account
    if session.query(User).filter(User.tid == tid, User.idp_id == subject).count():
        raise errors.InvalidAuthentication

    user.idp_id = subject

    db_log(session, tid=user.tid, type='idp_identity_binding', user_id=user.id, object_id=user.id)


def db_idp_username(session, tid, claims):
    """
    Resolve the username to be assigned to the account provisioned for an

    :param session: An ORM session
    :param tid: A tenant ID
    :param claims: The claims of the token issued by the identity provider
    :return: The username to be assigned to the account, empty when the
    """
    username = ''

    for claim in ['preferred_username', 'email', 'sub']:
        username = str(claims.get(claim) or '').strip()
        if username:
            break

    if not username:
        return ''

    # An existing username is never reassigned: the identity binds to it through its own credentials
    if session.query(User).filter(User.tid == tid, User.username == username).count():
        return ''

    return username


def db_provision_idp_user(session, tid, claims, username):
    """
    Provision the account of an identity authenticated by the identity provider

    :param session: An ORM session
    :param tid: A tenant ID
    :param claims: The claims of the token issued by the identity provider
    :param username: The username to be assigned to the account
    :return: The provisioned user
    """
    # An identity binds to a single account, disabled ones included
    if session.query(User).filter(User.tid == tid, User.idp_id == claims['sub']).count():
        raise errors.InvalidAuthentication

    role, profile_id = db_resolve_default_user_profile(session, tid)

    # A tenant creating no user by default provisions no account
    if not role:
        raise errors.InvalidAuthentication

    language = State.tenants[tid].cache.default_language

    user_desc = User().dict(language)
    user_desc['username'] = username
    user_desc['name'] = str(claims.get('name') or '').strip() or username
    user_desc['mail_address'] = str(claims.get('email') or '').strip()
    user_desc['language'] = language
    user_desc['role'] = role
    user_desc['profile_id'] = profile_id
    user_desc['idp_id'] = claims['sub']
    user_desc['password'] = ''  # nosec B105
    user_desc = user_desc | user_permissions

    user = db_create_user(session, tid, None, user_desc, language, defer_password_setup=True)

    db_log(session, tid=tid, type='idp_user_provisioning', user_id=user.id, object_id=user.id)

    return user


def db_get_receipt_key(session, tid, receipt, keys=None):
    """
    Return the key of a receipt

    :param keys: The keys derived by the previous attempts of a transaction,
                 not to derive them again (seconds) when it is retried
    """
    # In key mode the receipt must be the client-derived 32-byte key; rejecting
    # any other format prevents a submission from downgrading the tenant mode.
    if not db_receipt_auth_is_legacy(session, tid):
        try:
            key = Base64Encoder.decode(receipt.encode())
        except Exception:
            raise errors.InputValidationError

        if len(key) != 32:
            raise errors.InputValidationError

        return key

    # The server derives the client key from the receipt, so that the tenant
    # switches to key mode once its server-hashed reports expire.
    salt = ConfigFactory(session, tid).get_val('receipt_salt')

    if keys is None:
        keys = {}

    if (receipt, salt) not in keys:
        keys[(receipt, salt)] = Base64Encoder.decode(GCE.derive_key(receipt, salt))

    return keys[(receipt, salt)]


def db_set_receipt_hash(session, tid, itip, receipt, keys=None):
    key = db_get_receipt_key(session, tid, receipt, keys)

    itip.receipt_hash = sha256(key).decode()

    return key


# Marks the receipts invalidated by 5.0.96-5.0.99 (see db/migrations/recover_receipts.py)
RECOVERY_PREFIX = 'recovery'


def db_recover_receipt(session, tid, candidates):
    # The receipt is proven by decrypting the private key of a marked report,
    # whose original hash is then restored
    for itip in session.query(InternalTip) \
                       .filter(InternalTip.tid == tid,
                               func.substr(InternalTip.receipt_hash, 1, len(RECOVERY_PREFIX)) == RECOVERY_PREFIX):
        for key, hash in candidates:
            try:
                GCE.symmetric_decrypt_b64(key, itip.crypto_prv_key)
            except Exception:
                continue

            itip.receipt_hash = hash
            return itip


def db_login_failure(session, tid, whistleblower=False, user_id=None):
    # A login failure aborts the whole transaction; discard any pending state
    # first so that only the audit entry below can be persisted.
    session.rollback()

    db_log(session, tid=tid, type='whistleblower_login_failure' if whistleblower else 'login_failure', user_id=user_id)

    # The entry must be committed before aborting: the raise below reaches the
    # @transact wrapper, whose rollback would otherwise discard it and leave
    # failed authentications entirely unrecorded.
    session.commit()

    raise errors.InvalidAuthentication


@transact
def get_legacy_receipt_salt(session, tid):
    """
    Return the salt of the receipts of a tenant if their keys are derived by the server
    """
    if db_receipt_auth_is_legacy(session, tid):
        return ConfigFactory(session, tid).get_val('receipt_salt')


@inlineCallbacks
def legacy_derive_receipt_keys(tid, receipt, refusable=False):
    """
    Derive, on the thread of the derivations and before the transaction, the
    key of a receipt sent in clear to a tenant in the legacy mode

    :param refusable: True for the derivations refused, as the ones of the
                      logins, beyond the pending ones (see legacy_kdf_run)
    :return: The keys for db_get_receipt_key
    """
    salt = yield get_legacy_receipt_salt(tid)
    if not salt:
        return {}

    key = yield legacy_kdf_run(GCE.derive_key, receipt, salt, refusable=refusable)

    return {(receipt, salt): Base64Encoder.decode(key)}


@transact
def login_whistleblower(session, tid, receipt, client_using_tor, dpop_jkt='', derived=None):
    """
    Login transaction for whistleblowers' access

    :param session: An ORM session
    :param tid: A tenant ID
    :param receipt: A provided receipt
    :param derived: The key derived before the transaction (see legacy_calculate_key_and_hash)
    :return: Returns a user session in case of success
    """
    legacy = db_receipt_auth_is_legacy(session, tid)
    try:
        if not legacy:
            key = Base64Encoder.decode(receipt.encode())
            hash = sha256(key).decode()
        else:
            salt = ConfigFactory(session, tid).get_val('receipt_salt')
            key, hash = db_get_legacy_key_and_hash(derived, receipt, salt)

            # The client-derived key, for tenants holding both formats
            client_key = Base64Encoder.decode(hash)
            client_hash = sha256(client_key).decode()
    except Exception:
        db_login_failure(session, tid, 0)

    hashes = [hash, client_hash] if legacy else [hash]

    itip = session.query(InternalTip) \
                  .filter(InternalTip.tid == tid,
                          InternalTip.receipt_hash.in_(hashes)).one_or_none()

    if itip is None and legacy:
        itip = db_recover_receipt(session, tid, [(key, hash), (client_key, client_hash)])

    if itip is None:
        db_login_failure(session, tid, 1)

    if legacy and itip.receipt_hash == client_hash:
        key = client_key

    itip.wb_last_access = datetime_now()
    itip.tor = itip.tor and client_using_tor

    crypto_prv_key = ''
    if itip.crypto_pub_key:
        crypto_prv_key = GCE.symmetric_decrypt_b64(key, itip.crypto_prv_key)
        crypto_prv_key = db_rekey_whistleblower(session, itip, crypto_prv_key, key)

    itip.access_count += 1

    db_log(session, tid=tid, type='whistleblower_login', object_id=itip.id)

    session = Sessions.new(tid, itip.id, tid, itip.id, 'whistleblower', crypto_prv_key, dpop_jkt=dpop_jkt)


    session.properties["receipt_change_needed"] = itip.receipt_change_needed

    return session


def db_resolve_login_user(session, tid, username, idp_subject):
    """
    Resolve the account that logs in: an account already bound to the identity is resolved by it;
    the username only binds a new one

    :param session: An ORM session
    :param tid: A tenant ID
    :param username: A provided username
    :param idp_subject: The subject of the token issued by the identity provider
    :return: The account, or None
    """
    query = session.query(User) \
                   .options(joinedload(User.profile).joinedload(UserProfile.permissions),
                            joinedload(User.profile).joinedload(UserProfile.roles)) \
                   .filter(User.enabled.is_(True), User.tid == tid)

    tenant_cache = State.tenants[tid].cache if tid in State.tenants else None

    user = None
    if tenant_cache is not None and tenant_cache.idp and idp_subject:
        user = query.filter(User.idp_id == idp_subject).one_or_none()

    if user is not None:
        return user

    if tenant_cache is not None and tenant_cache.simplified_login:
        return query.filter(or_(User.id == username, User.username == username)).one_or_none()

    return query.filter(User.username == username).one_or_none()


@transact
def get_legacy_password_salt(session, tid, username, client_ip, client_using_tor, idp_subject=None):
    """
    Return the salt of a user if the key of its password is derived by the
    server, None if the login is refused anyway by the network it comes from
    (see connection_check): its derivation would take its turn for nothing
    """
    user = db_resolve_login_user(session, tid, username, idp_subject)
    if user is None or not user.hash or len(user.hash) == 64:
        return None

    try:
        connection_check(tid, user.role, client_ip, client_using_tor)
    except errors.InvalidAuthentication:
        return None

    return user.salt


def db_check_password(session, tid, user, password, derived=None):
    """
    Check the password of an account, failing the login on a mismatch

    :param session: An ORM session
    :param tid: A tenant ID
    :param user: The account
    :param password: A provided password
    :param derived: The key derived before the transaction (see legacy_calculate_key_and_hash)
    :return: The key derived from the password
    """
    try:
        if len(user.hash) == 64:
            key = Base64Encoder.decode(password.encode())
            hash = sha256(key).decode()
        else:
            key, hash = db_get_legacy_key_and_hash(derived, password, user.salt)
    except Exception:
        db_login_failure(session, tid, 0, user_id=user.id)

    if not password or not GCE.check_equality(hash, user.hash):
        db_login_failure(session, tid, 0, user_id=user.id)

    return key


def db_unlock_private_key(session, tid, user, key):
    """
    Unlock the private key of an account; an account holding none on a site that encrypts is given
    one and has to change its password

    :param session: An ORM session
    :param tid: A tenant ID
    :param user: The account
    :param key: The key derived from the password
    :return: The private key, empty when the account holds none
    """
    if user.crypto_prv_key:
        crypto_prv_key = GCE.symmetric_decrypt_b64(key, user.crypto_prv_key)
        return db_rekey_user(session, tid, user, crypto_prv_key, key)

    if State.tenants[tid].cache.encryption or \
       ConfigFactory(session, tid).get_val('crypto_support_pub_key'):
        crypto_prv_key, _ = GCE.generate_keypair(pq=db_pq_user_key(session, tid))

        user.password_change_needed = True

        return crypto_prv_key

    return ''


@transact
def login(session, tid, username, password, authcode, client_using_tor, client_ip, dpop_jkt='', idp_subject=None,
          derived=None):
    """
    Login transaction for users' access

    :param session: An ORM session
    :param tid: A tenant ID
    :param username: A provided username
    :param password: A provided password
    :param authcode: A provided authcode
    :param client_using_tor: A boolean signaling Tor usage
    :param client_ip:  The client IP
    :param idp_subject: The subject of the token issued by the identity provider
    :param derived: The key derived before the transaction (see legacy_calculate_key_and_hash)
    :return: Returns a user session in case of success
    """
    # Its writes (e.g. the record of a failure) are those of an anonymous request on the tenant

    # The user is read under the lock: a change of the user committed
    # meanwhile (e.g. disabling it, setting its password) revokes its
    # sessions before its commit, and the session opened here from what was
    # read before it would remain
    db_write_lock(session)

    user = db_resolve_login_user(session, tid, username, idp_subject)

    if user is None:
        db_login_failure(session, tid, 0)

    # An account provisioned by the identity provider without a password is accessible via the
    # identity only
    if not user.hash:
        raise errors.InvalidAuthentication

    connection_check(tid, user.role, client_ip, client_using_tor)

    key = db_check_password(session, tid, user, password, derived)

    if user.two_factor_secret:
        if authcode == '':
            raise errors.TwoFactorAuthCodeRequired

        State.totp_verify(user.two_factor_secret, authcode)


    # Bound only after a successful authentication, so that a third party holding a token cannot pin
    # an identity on someone else's account
    if State.tenants[tid].cache.idp:
        db_bind_idp_identity(session, tid, user, idp_subject)

    if len(user.hash) != 64:
        user.password_change_needed = True

    crypto_prv_key = db_unlock_private_key(session, tid, user, key)

    if State.tenants[tid].cache.password_change_period > 0 and \
       user.password_change_date < datetime_now() - timedelta(days=State.tenants[tid].cache.password_change_period):
        user.password_change_needed = True

    user.last_login = datetime_now()

    # The keys of the site are given to the other accounts and to the configuration of the site,
    # that the user does not write: written on behalf of the system, as the user proves holding
    # them with its private key
    db_share_site_keys(session, tid, user, crypto_prv_key)

    db_log(session, tid=tid, type='login', user_id=user.id)

    permissions = ObjectDict()
    for r in user_permissions:
        permissions[r] = r in user.profile.permissions_list

    user_session = Sessions.new(tid, user.id, user.tid, user.username, user.role, crypto_prv_key,
                                db_has_escrow_key(session, user, crypto_prv_key), user.profile.roles_list, permissions,
                                sk=user.crypto_support_prv_key, dpop_jkt=dpop_jkt)

    user_session.properties['password_change_needed'] = user.password_change_needed
    user_session.properties['require_two_factor'] = State.tenants[tid].cache.two_factor and not user.two_factor_secret

    user_session.idp_id = user.idp_id

    return user_session


@transact
def login_idp(session, tid, claims, client_using_tor, client_ip, dpop_jkt=''):
    """
    Login transaction for the accounts provisioned by the identity provider

    :param session: An ORM session
    :param tid: A tenant ID
    :param claims: The claims of the token issued by the identity provider
    :param client_using_tor: A boolean signaling Tor usage
    :param client_ip: The client IP
    :return: Returns a user session in case of success
    """
    # Its writes are those of an anonymous request on the tenant until the account is resolved

    subject = claims.get('sub')
    if not subject:
        raise errors.InvalidAuthentication

    user = session.query(User) \
                  .options(joinedload(User.profile).joinedload(UserProfile.permissions),
                           joinedload(User.profile).joinedload(UserProfile.roles)) \
                  .filter(User.enabled.is_(True),
                          User.tid == tid,
                          User.idp_id == subject).one_or_none()

    # An account holding a password is accessed via the password, never via the identity alone
    if user is not None and user.hash:
        raise errors.InvalidAuthentication

    if user is None:
        if not State.tenants[tid].cache.idp_provisioning:
            raise errors.InvalidAuthentication

        username = db_idp_username(session, tid, claims)

        # An existing username binds to the identity via its own credentials
        if not username:
            raise errors.InvalidAuthentication

        # The provisioning, enabled by the administrators of the tenant, creates the account on
        # their behalf: the request is not yet the one of a user
        user = db_provision_idp_user(session, tid, claims, username)


    connection_check(tid, user.role, client_ip, client_using_tor)

    crypto_prv_key = ''
    if State.tenants[tid].cache.encryption or \
       ConfigFactory(session, tid).get_val('crypto_support_pub_key'):
        crypto_prv_key, _ = GCE.generate_keypair(pq=db_pq_user_key(session, tid))

    user.password_change_needed = True
    user.last_login = datetime_now()

    db_log(session, tid=tid, type='login', user_id=user.id)

    permissions = ObjectDict()
    for r in user_permissions:
        permissions[r] = r in user.profile.permissions_list

    # The private key generated above is not the one of the account: the escrow key it holds is not
    # reachable with it
    user_session = Sessions.new(tid, user.id, user.tid, user.username, user.role, crypto_prv_key,
                                user.crypto_escrow_prv_key != '', user.profile.roles_list, permissions,
                                sk=user.crypto_support_prv_key, dpop_jkt=dpop_jkt)

    user_session.idp_id = user.idp_id

    # No password yet: the session carries the obligation, as on a forced password change
    user_session.properties['password_change_needed'] = True
    user_session.properties['require_two_factor'] = State.tenants[tid].cache.two_factor and not user.two_factor_secret

    return user_session


def db_idp_auth_type(session, tid, idp_claims):
    """
    Resolve the authentication type of an identity: resolved by the identity and asked for the
    password alone; an unbound identity is bound through the username and the credentials

    :param session: An ORM session
    :param tid: A tenant ID
    :param idp_claims: The claims of the token issued by the identity provider
    :return: The authentication type to be performed by the client
    """
    user = session.query(User).filter(User.tid == tid, User.idp_id == idp_claims.get('sub')).one_or_none()

    if user is None:
        if State.tenants[tid].cache.idp_provisioning and db_idp_username(session, tid, idp_claims):
            return {'type': 'provisioning'}

        return {'type': 'binding'}

    # Setup not completed: resumed instead of asking for a password never set
    if not user.hash:
        return {'type': 'provisioning'}

    if len(user.hash) == 64:
        return {'type': 'key', 'salt': user.salt, 'username': user.username}

    return {'type': 'password', 'username': user.username}


@transact
def get_auth_type(session, tid, username, idp_claims=None):
    """
    Resolve the authentication type and the salt to be applied by a client

    :param session: An ORM session
    :param tid: A tenant ID
    :param username: A provided username
    :param idp_claims: The claims of the token issued by the identity provider
    :return: The authentication type to be performed by the client
    """
    if idp_claims:
        return db_idp_auth_type(session, tid, idp_claims)

    salt = ConfigFactory(session, tid).get_val('receipt_salt')

    if not username: # whistleblower
        if not db_receipt_auth_is_legacy(session, tid):
            return {'type': 'key', 'salt': salt}

        return {'type': 'password'}

    user = session.query(User).filter(User.tid == tid, or_(User.username == username, User.id == username)).one_or_none()

    # Always calculate the user salt to not disclose if the user exists or not
    salt = GCE.generate_salt(salt + ":" + username)

    salt = salt if not user else user.salt

    # Presented as any other account, so that the accounts still to be set up are not disclosed
    if not user or not user.hash or len(user.hash) == 64:
        return {'type': 'key', 'salt': salt}

    return {'type': 'password'}


@transact
def get_user_roles(session, tid, user_id):
    return session.query(User).filter(User.tid == tid, User.id == user_id).one().profile.roles_list


class AuthTypeHandler(BaseHandler):
    """
    Get auth type for specified user
    """
    check_roles = 'any'

    def post(self):
        username = self.validate_request(self.request.content.read(), {'username': str})['username']

        idp_claims = None

        # No username with an identity provider configured: resolved by the identity on the request
        if not username and State.tenants[self.request.tid].cache.idp and self.request.oidc_token:
            idp_claims = self.request.oidc_token

        return get_auth_type(self.request.tid, username, idp_claims)


class AuthenticationHandler(BaseHandler):
    """
    Login handler for internal users
    """
    check_roles = 'any'

    @inlineCallbacks
    def post(self):
        request = self.validate_request(self.request.content.read(), requests.AuthDesc)

        # The login is performed on the tenant of the request and on no other
        tid = self.request.tid

        idp_subject = None
        session = None

        if State.tenants[tid].cache.idp:
            if not self.request.oidc_token:
                raise errors.InvalidAuthentication

            idp_subject = self.request.oidc_token.get('sub')

            # No password: the account was provisioned by the identity provider and the user must
            # set one
            if not request['password']:
                session = yield login_idp(tid,
                                          self.request.oidc_token,
                                          self.request.client_using_tor,
                                          self.request.client_ip,
                                          self.get_dpop_thumbprint())

        if session is None:
            salt = yield get_legacy_password_salt(tid, request['username'], self.request.client_ip,
                                                  self.request.client_using_tor, idp_subject)
            derived = yield legacy_calculate_key_and_hash(request['password'], salt)

            session = yield login(tid,
                                  request['username'],
                                  request['password'],
                                  request['authcode'],
                                  self.request.client_using_tor,
                                  self.request.client_ip,
                                  self.get_dpop_thumbprint(),
                                  idp_subject,
                                  derived)

        if session.cc:
            yield enqueue_user(session.user_tid, session.user_id, session.cc, escrow=bool(session.ek))

        return session.serialize()


class TokenAuthHandler(BaseHandler):
    """
    Login handler for token based authentication
    """
    check_roles = 'any'

    @inlineCallbacks
    def post(self):
        request = self.validate_request(self.request.content.read(), requests.TokenAuthDesc)

        session = Sessions.get(request['authtoken'])

        # Restrict token login to sessions issued for the redirect flow. Rejecting
        # any other session id prevents a captured primary session id from being
        # adopted and bound to a client-supplied DPoP key without proof of
        # possession of the key the session was originally bound to.
        if session is None or not session.properties.get('authtoken'):
            yield tw(db_login_failure, self.request.tid, 0)
            raise errors.InvalidAuthentication

        connection_check(session.tid, session.role,
                         self.request.client_ip, self.request.client_using_tor)

        session = Sessions.regenerate(session, dpop_jkt=self.get_dpop_thumbprint())

        # The redirect login is single-use: the adopted session becomes a primary
        # session and cannot be adopted again.
        session.properties.pop('authtoken', None)

        return session.serialize()


class ReceiptAuthHandler(BaseHandler):
    """
    Receipt handler for whistleblowers
    """
    check_roles = 'any'

    @inlineCallbacks
    def post(self):
        request = self.validate_request(self.request.content.read(), requests.ReceiptAuthDesc)

        connection_check(self.request.tid, 'whistleblower',
                         self.request.client_ip, self.request.client_using_tor)

        dpop_jkt = self.get_dpop_thumbprint()

        if request['receipt']:
            if not self.state.tenants[self.request.tid].cache['enable_receipt_login']:
                raise errors.ForbiddenOperation

            salt = yield get_legacy_receipt_salt(self.request.tid)
            derived = yield legacy_calculate_key_and_hash(request['receipt'], salt)

            session = yield login_whistleblower(self.request.tid, request['receipt'],
                                                self.request.client_using_tor,
                                                dpop_jkt=dpop_jkt,
                                                derived=derived)

            if session.cc:
                yield enqueue_whistleblower(session.tid, session.user_id, session.cc)
        else:
            if not self.state.accept_submissions or self.state.tenants[self.request.tid].cache['disable_submissions']:
                raise errors.SubmissionDisabled

            # A hybrid keypair costs about a millisecond of CPU
            prv_key, _ = yield deferToThread(GCE.generate_keypair)

            session = initialize_submission_session(self.request.tid, dpop_jkt=dpop_jkt, prv_key=prv_key)

        if self.session and self.session.role == 'whistleblower':
            # The new session replaces the presented one so that a single
            # whistleblower session cannot be used to accumulate others
            del Sessions[self.session.id]

        return session.serialize()


class SessionHandler(BaseHandler):
    """
    Session handler for authenticated users
    """
    check_roles = {'user', 'whistleblower'}

    def post(self):
        """
        Reset session timout
        """
        request = self.validate_request(self.request.content.read(), requests.SessionUpdateDesc)

        # With an identity provider configured the renewal requires a valid token for the
        # identity bound to the account
        if State.tenants[self.request.tid].cache.idp and \
                (not self.request.oidc_token or self.request.oidc_token.get('sub') != self.session.idp_id):
            raise errors.InvalidAuthentication

        try:
            self.session.token.validate(request['token'].encode().split(b":")[1])
            Sessions.reset_timeout(self.session)
        except Exception:
            log.debug("Session refresh: token validation failed; keeping the existing token")
        else:
            self.session.token = self.state.tokens.new(self.request.tid)

        return self.session.serialize()

    @inlineCallbacks
    def delete(self):
        """
        Logout
        """
        if self.session.role == 'whistleblower':
            yield tw(db_log, tid=self.session.tid,  type='whistleblower_logout')
        else:
            yield tw(db_log, tid=self.session.tid,  type='logout', user_id=self.session.user_id)

        del Sessions[self.session.id]


class TenantAuthSwitchHandler(BaseHandler):
    """
    Login handler for switching tenant
    """
    check_roles = 'admin'

    @inlineCallbacks
    def get(self, tid):
        if self.request.tid != 1:
            raise errors.InvalidAuthentication

        tid = int(tid)

        # A session opened on the root tenant would end the session it is
        # opened from (see Sessions.new) and outlive it
        if tid == 1:
            raise errors.InvalidAuthentication

        # A site created a moment ago is not in the state yet: the answer to
        # its creation returns before the reload of the cache, and until then
        # the site has no name to be addressed by. It is loaded here, so that
        # the address handed back names the site instead of nothing.
        if not State.tenants.get(tid) or not State.tenants[tid].cache.uuid:
            # Local import: the database module reaches the handlers
            yield refresh_tenant_cache(tid)

            # The session may have ended meanwhile: the session opened from
            # it would not end with it
            if self.session.id not in Sessions:
                raise errors.InvalidAuthentication

        session = Sessions.new(tid,
                               self.session.user_id,
                               self.session.user_tid,
                               self.session.username,
                               self.session.role,
                               self.session.cc,
                               self.session.ek,
                               permissions=self.session.permissions,
                               sk=self.session.sk,
                               dpop_jkt=self.get_dpop_thumbprint(),
                               parent=self.session.id)


        session.properties['management_session'] = True
        session.properties['authtoken'] = True

        return {'redirect': f'/t/{State.tenants[tid].cache.uuid}/#/login?token={session.id}'}


class RoleAuthSwitchHandler(BaseHandler):
    """
    Login handler for switching role
    """
    check_roles = 'user'

    @inlineCallbacks
    def get(self, role):
        roles = yield get_user_roles(self.request.tid, self.session.user_id)

        if role not in roles:
            raise errors.InvalidAuthentication

        session = Sessions.new(self.session.tid,
                               self.session.user_id,
                               self.session.user_tid,
                               self.session.username,
                               role,
                               self.session.cc,
                               self.session.ek,
                               permissions=self.session.permissions,
                               sk=self.session.sk)

        # Same user on the same tenant: the identity binding is kept
        session.idp_id = self.session.idp_id

        # Spent through the token login, which binds the session to the key of the client
        session.properties['authtoken'] = True

        return {'redirect': f'/#/login?token={session.id}'}
