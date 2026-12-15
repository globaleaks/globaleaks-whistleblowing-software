"""
Rekeying: upgrade of the keys and of the encrypted data to the current
cryptography.

Current cryptography (see the section "Current cryptography" below):
  - asymmetric keys: hybrid keys, Composite ML-KEM ML-KEM-1024 + P-384;
  - asymmetric ciphertexts: hybrid KEM with AES-256-GCM ('GCEK' v1);
  - content of the reports: AES-256-GCM with the content key carried by the
    key of the report ('GCET' v1);
  - symmetric ciphertexts: AES-256-GCM ('GCES' v1);
  - files: streaming format v4 (AES-256-GCM) with the file key encrypted
    for the hybrid key of the report.

Data produced by previous versions remains readable and is upgraded
incrementally without database migrations:

  - at login, synchronously, the keys that can be unlocked with the
    credentials of the user: the escrow key held by the user and the key of
    the user, wrapped with the key derived client-side from the password,
    together with its copies (recovery, escrow backups, copy of the escrow
    key); at the login of a whistleblower, the key of the whistleblower,
    wrapped with the key derived from the receipt;
  - asynchronously, by the Rekeying job, the data accessible with those
    keys: the escrow keys of the secondary tenants, accessible with the
    escrow key of the root tenant, and the reports accessible by the user or
    by the whistleblower, with their content, the copies of their key and
    the keys of their files. A login enqueues a task carrying the private
    key of the user or of the whistleblower, kept in memory for a limited
    time and only if there is work for it.

The key of a report is hybrid only once all the parties having a way to it
have a hybrid key, the disabled users included: the holders of a copy of the
key and the users holding an escrow key (see db_pq_tip_key). Until then a
report is created with a legacy key. The key of a hybrid report, and the
content key it carries, are then never encrypted with X25519 alone: at its
creation all its recipients are verified, and afterwards it is not given to a
user having a legacy key (see check_pq_access). The key of a report created
before is upgraded by the task of any of its holders, once also its
whistleblower has upgraded its own key at its login. The key is
upgraded together with the content, re-encrypted in the same transaction
with the content key of the upgraded key: the content of a report having a
hybrid key is accepted only in that format.

The existing files are not rewritten: they remain decryptable with the
upgraded key of their report, that keeps the legacy X25519 key, and once
the key of their report is upgraded their file key is encrypted for it and
appended to the file (see GCE.streaming_encryption_upgrade_key); only the
files stored after the upgrade use the current format.

A key is upgraded only once the keys for which its copies are encrypted are
upgraded: the key of a user once the escrow keys holding its escrow backups,
the escrow key of a secondary tenant once the escrow key of the root tenant
holding its copy, the key of a report once the keys of the users of its
tenant and of its whistleblower. An upgraded key is thus never encrypted
for a key using X25519 alone, except for the users holding a copy of an
escrow key. The copies of an upgraded escrow key held by other users remain
encrypted for their X25519 key until their login.

Upgraded keys keep the legacy X25519 key besides the new composite key: the
data encrypted for the previous key remains decryptable during and after the
upgrade, so that every step can be interrupted at any time.

Every step acquires the database write lock before reading the keys it
changes, so that concurrent upgrades are serialized, and operates in a
short transaction. The upgraded key of a report and its copies, one hybrid
encapsulation for each holder, are computed before: under the lock the
keys they have been computed from are verified not to have changed (see
rekey_tip). The transactions writing the content of a report acquire the
lock as well, so that the content is never encrypted with a key of the
report replaced meanwhile.

The data still to be upgraded is identified with SQL queries on the
prefixes of the keys and of the ciphertexts: once the upgrade is completed
a task is not even enqueued, except, once after each restart of the
process, to verify the files of the reports with an upgraded key, as the
files verified are remembered only in memory (see files_done): the files
are verified by their header, and the key of their report is decrypted only
if the key of one of them is to be upgraded.

A future change of the cryptography requires updating the section
"Current cryptography" and GCE.upgrade_private_key. As the content of a
report is encrypted with the content key carried by its key, a change of
the key of a report requires re-encrypting its content in the same
transaction (see rekey_tip).
"""
import os
import struct
import threading
import time

from collections import OrderedDict, defaultdict
from datetime import timedelta

from nacl.encoding import Base64Encoder
from nacl.exceptions import CryptoError
from sqlalchemy import String, and_, cast, event, exists, false, func, inspect, or_
from sqlalchemy.orm import object_session

from globaleaks import models
from globaleaks.models.config import ConfigFactory
from globaleaks.orm import allow_key_change, db_write_lock, transact, transact_sync
from globaleaks.rest import errors
from globaleaks.settings import Settings
from globaleaks.utils import crypto
from globaleaks.utils.crypto import GCE
from globaleaks.utils.fs import directory_traversal_check
from globaleaks.utils.log import log
from globaleaks.utils.utility import datetime_now

from twisted.internet import reactor
from twisted.internet.defer import inlineCallbacks
from twisted.internet.task import deferLater
from twisted.internet.threads import deferToThread


# Maximum time a task (and the private key it carries) is kept in memory
TASK_LIFETIME = 3600

# Time after which a run of the job stops starting new steps. The job runs
# every 10 seconds: the budget limits the share of the time spent by the
# upgrade, competing for the CPU (and for the GIL) with the requests.
TIME_BUDGET = 5

# Pause between the steps of a run, each a transaction holding the write
# lock: SQLite grants the lock without any fairness, and steps performed back
# to back would keep the requests waiting for it for most of a run
STEP_PAUSE = 0.02

# The files modified more recently than this number of seconds may still be
# written: the upgrade of their key is left to a following task
FILES_MIN_AGE = 3600

# Tasks enqueued at login, processed by the Rekeying job
queue = OrderedDict()

# The reports whose files have been verified since the start of the process
files_done = set()

# The reports that the key of a holder (a user or the whistleblower) failed
# to upgrade for a reason that does not change by itself (e.g. a copy of the
# key that does not decrypt): they are not attempted again, at every login of
# the holder, until the restart of the process: {(holder id, itip id)}
tips_failed = set()

# The holders found without work at their login, by tenant: they are not
# looked up again, at every login, for a limited time: {tid: {holder id: expiration}}
#
# The holders of a tenant are forgotten when work may arise for them: the
# upgrade of the key of a user or of a whistleblower of the tenant, that
# makes its reports upgradable, and the upgrade of the key of a report, whose
# files are then to be verified (see _forget_idle). The time limit is for
# what is not signalled here: a report created with a legacy key by a
# submission started before the upgrade of the last user of its tenant, the
# deletion of the last user having a legacy key, an access given to a report
# still to be upgraded; in those cases the upgrade waits for the following
# login of a holder after the limit.
idle = {}
IDLE_LIFETIME = 3600

# The reports whose files are being read (e.g. exported) with a key read
# before a possible upgrade of the key of the report: the keys of their files
# are not upgraded meanwhile, as the overwritten key of a file would not be
# readable with it (see use_tip_files): {itip id: set of readers}
files_in_use = defaultdict(set)
files_in_use_lock = threading.Lock()


def reset_state():
    secondary_escrow['done'] = False
    secondary_escrow['failed'].clear()
    queue.clear()
    files_done.clear()
    tips_failed.clear()
    idle.clear()
    with files_in_use_lock:
        files_in_use.clear()


#
# Current cryptography
#
PQ_PUB_KEY_PREFIX = crypto.PQ_PUB_KEY_PREFIX.decode()
CONTENT_B64_PREFIX = 'R0NFVA'  # base64 of the content magic 'GCET'


def enabled():
    return crypto.PQ_ENABLED


def is_current_key(key):
    return GCE.is_pq_key(key)


def sql_current_key(column):
    """
    Select the hybrid public keys
    """
    return func.substr(column, 1, len(PQ_PUB_KEY_PREFIX)) == PQ_PUB_KEY_PREFIX


def sql_legacy_key(column):
    """
    Select the legacy public keys
    """
    return and_(column != '', func.substr(column, 1, len(PQ_PUB_KEY_PREFIX)) != PQ_PUB_KEY_PREFIX)


#
# Utilities
#
def _str(value):
    return value.decode() if isinstance(value, bytes) else value


def rewrap_b64(prv_key, pub_key, value):
    """
    Re-encrypt for pub_key a base64 encoded value encrypted with a legacy
    ciphertext format; values already hybrid or empty are returned untouched.
    """
    if not value:
        return value

    if GCE.is_pq_ciphertext(Base64Encoder.decode(_str(value).encode())):
        return value

    return GCE.asymmetric_encrypt_b64(pub_key, GCE.asymmetric_decrypt_b64(prv_key, value))


def is_legacy_symmetric_b64(value):
    """
    Return True if a base64 value is a legacy SecretBox ciphertext
    """
    if not value:
        return False

    try:
        return not GCE.is_aead_ciphertext(Base64Encoder.decode(_str(value).encode()))
    except Exception:
        return False


def db_has_hybrid_keys(session):
    """
    Return True if the database holds hybrid keys (e.g. upgraded on a system
    where ML-KEM is available)
    """
    return session.query(exists().where(sql_current_key(models.User.crypto_pub_key))).scalar() or \
        session.query(exists().where(sql_current_key(models.InternalTip.crypto_pub_key))).scalar() or \
        session.query(exists().where(and_(models.Config.var_name == 'crypto_escrow_pub_key',
                                          # JSON encoded strings, between quotes
                                          func.substr(cast(models.Config.value, String), 2, len(PQ_PUB_KEY_PREFIX)) == PQ_PUB_KEY_PREFIX))).scalar()


@transact
def has_hybrid_keys(session):
    return db_has_hybrid_keys(session)


@transact_sync
def sync_check_cryptography(session):
    """
    Refuse the start, on a system without ML-KEM, of a database holding
    hybrid keys (e.g. a backup restored on a previous system).

    The users and the whistleblowers holding those keys could not log in,
    and the keys generated meanwhile would be legacy: the hybrid keys of the
    reports rely on the keys of the users being hybrid (see db_pq_tip_key).
    The hybrid encryption, once in use, is thus always available.
    """
    if not enabled() and db_has_hybrid_keys(session):
        raise Exception("The database holds keys using the hybrid encryption ML-KEM-1024 + P-384, "
                        "not available on this system (support available only starting from Debian 13 and Ubuntu 26.04)")


def _is_downgraded_public_key(prv_key, pub_key):
    """
    Return True if pub_key is the legacy public key upgraded by a current
    private key: whoever wrote prv_key knew the private key of pub_key, so
    the public key can be restored from it even where the copy of the
    private key is not authenticated (escrow keys, keys of the reports)
    """
    try:
        return is_current_key(prv_key) and bool(pub_key) and not is_current_key(pub_key) and \
            GCE.get_legacy_public_key(prv_key) == _str(pub_key).encode()
    except Exception:
        return False


def _forget_idle(session, tid):
    """
    Forget the holders of a tenant found without work (see idle), once the
    transaction that may give them work is committed: a holder looked up
    meanwhile is not remembered (see _has_work)
    """
    event.listen(session, 'after_commit', lambda _: idle.pop(tid, None), once=True)


#
# Escrow keys
#
def _db_escrow_pub_keys(session, tid):
    """
    Return the escrow public keys for which the escrow backups of the users
    of a tenant are encrypted
    """
    # The values alone, in a query: evaluated for every report created and upgraded
    return [key for key, in session.query(models.Config.value)
                                   .filter(models.Config.tid.in_({1, tid}),
                                           models.Config.var_name == 'crypto_escrow_pub_key') if key]


def db_pq_user_key(session, tid):
    """
    Return True if the key of a user of a tenant can be hybrid: the escrow
    keys holding its escrow backups are hybrid
    """
    return enabled() and all(is_current_key(k) for k in _db_escrow_pub_keys(session, tid))


def db_pq_tip_key(session, tid):
    """
    Return True if the key of a report of a tenant can be hybrid, as far as
    the tenant is concerned: the keys generated for its users are hybrid (see
    db_pq_user_key) and so are the keys of the users holding an escrow key
    opening its reports, the disabled ones included.

    The parties holding a copy of the key of a report are verified for each
    report (see _db_upgradable_tip), and the key of a hybrid report is not
    given to a user having a legacy key (see check_pq_access). The users
    holding no copy and no escrow key have no way to the key of a report,
    and do not delay its upgrade.
    """
    return db_pq_user_key(session, tid) and \
        not session.query(exists().where(and_(models.User.tid.in_({1, tid}),
                                              models.User.crypto_escrow_prv_key != '',
                                              sql_legacy_key(models.User.crypto_pub_key)))).scalar()


def check_pq_access(user, pub_key):
    """
    Refuse to encrypt a hybrid key (identified by its public key) for a user
    whose key is legacy: it would be protected by X25519 alone. The user
    upgrades its key at its following login
    """
    if is_current_key(pub_key) and not is_current_key(user.crypto_pub_key):
        raise errors.ForbiddenOperation


def _db_tips_with_legacy_holders(session, tid):
    """
    Return the queries of the ids of the reports whose key is held by a user
    of the tenant having a legacy key, a recipient or a custodian; none once
    all the users of the tenant have a hybrid key
    """
    if not session.query(exists().where(and_(models.User.tid == tid,
                                             sql_legacy_key(models.User.crypto_pub_key)))).scalar():
        return ()

    R = models.ReceiverTip
    IAR = models.IdentityAccessRequest
    IARC = models.IdentityAccessRequestCustodian
    legacy = and_(models.User.tid == tid, sql_legacy_key(models.User.crypto_pub_key))

    return (session.query(R.internaltip_id)
                   .filter(models.User.id == R.receiver_id, legacy, R.crypto_tip_prv_key != ''),
            session.query(IAR.internaltip_id)
                   .filter(IARC.identityaccessrequest_id == IAR.id, models.User.id == IARC.custodian_id,
                           legacy, IARC.crypto_tip_prv_key != ''))


def db_pq_escrow_key(session, tid):
    """
    Return True if the escrow key of a tenant can be hybrid: the escrow key of
    a secondary tenant has a copy held by the escrow key of the root tenant
    """
    if tid == 1:
        return enabled()

    root_escrow_pub_key = ConfigFactory(session, 1).get_val('crypto_escrow_pub_key')
    return enabled() and (not root_escrow_pub_key or is_current_key(root_escrow_pub_key))


def _db_rekey_escrow_key(session, tid, escrow_prv_key):
    """
    Upgrade the escrow key of a tenant and re-wrap it for the users holding
    a copy and, for a secondary tenant, for the root escrow key. The escrow
    backups of the users remain decryptable with the upgraded key.

    :return: The upgraded escrow private key
    """
    new_prv_key = GCE.upgrade_private_key(escrow_prv_key)
    new_pub_key = _str(GCE.get_public_key(new_prv_key))

    config = ConfigFactory(session, tid)

    changes = [(holder, GCE.asymmetric_encrypt_b64(holder.crypto_pub_key, new_prv_key))
               for holder in session.query(models.User).filter(models.User.tid == tid,
                                                               models.User.crypto_escrow_prv_key != '',
                                                               models.User.crypto_pub_key != '')]

    tenant_copy = None
    root_escrow_pub_key = ConfigFactory(session, 1).get_val('crypto_escrow_pub_key')
    if tid != 1 and root_escrow_pub_key and config.get_val('crypto_escrow_prv_key'):
        tenant_copy = GCE.asymmetric_encrypt_b64(root_escrow_pub_key, new_prv_key)

    for holder, value in changes:
        holder.crypto_escrow_prv_key = value

    if tenant_copy is not None:
        config.set_val('crypto_escrow_prv_key', tenant_copy)

    with allow_key_change(session):
        config.set_val('crypto_escrow_pub_key', new_pub_key)

    return new_prv_key


def db_rekey_escrow_key(session, tid, escrow_prv_key, holder):
    """
    Upgrade the escrow key of a tenant, verified against its public key

    :param holder: A description of the holder of the key, for the logs
    :return: The escrow private key or None if not matching the public key
    """
    config = ConfigFactory(session, tid)
    pub_key = config.get_val('crypto_escrow_pub_key')
    if not pub_key:
        return None

    if _is_downgraded_public_key(escrow_prv_key, pub_key):
        log.err("The escrow public key of tenant %d has been downgraded: restored", tid)
        with allow_key_change(session):
            config.set_val('crypto_escrow_pub_key', _str(GCE.get_public_key(escrow_prv_key)))
    elif not GCE.check_public_key(escrow_prv_key, pub_key):
        # The copies of the escrow key are not authenticated: a copy not
        # matching the public key is neither used nor upgraded
        log.err("The escrow key held by %s does not match the escrow public key of tenant %d", holder, tid)
        return None
    elif not is_current_key(pub_key) and db_pq_escrow_key(session, tid):
        # The escrow key of a secondary tenant waits for the escrow key of
        # the root tenant, also if not holding a copy of it: the keys of its
        # users, backed up with both, are upgraded only once both are
        escrow_prv_key = _db_rekey_escrow_key(session, tid, escrow_prv_key)

    return escrow_prv_key


def _db_rekey_held_escrow_key(session, tid, user, cc):
    """
    Upgrade the escrow key of the tenant of a user holding a copy of it
    """
    pub_key = ConfigFactory(session, tid).get_val('crypto_escrow_pub_key')
    if not pub_key or is_current_key(pub_key):
        return

    db_write_lock(session)

    try:
        escrow_prv_key = GCE.asymmetric_decrypt_b64(cc, user.crypto_escrow_prv_key)

        # The possession of the escrow key, not the role of the user, authorizes
        # its upgrade: verified against the public key by db_rekey_escrow_key,
        # that rewrites the copies of the other holders
        db_rekey_escrow_key(session, tid, escrow_prv_key, 'user %s' % user.id)
    except (CryptoError, ValueError) as e:
        # Raised before any write (e.g. by a copy or a public key malformed):
        # the login goes on. An error of the database is left to the
        # transaction, as its writes are not to be committed
        log.err("Unable to perform the upgrade of the escrow key of tenant %d: %s", tid, e)


#
# Login: keys unlocked by the credentials of the users
#
def _public_key_mismatch(cc, pub_key):
    """
    Return True if a current private key does not match the stored public key
    (e.g. a public key replaced with the legacy key it upgraded)
    """
    return is_current_key(cc) and not GCE.check_public_key(cc, pub_key)


def _db_check_keys(obj, cc):
    """
    Verify the public key of a user or of a whistleblower against the
    private key, restoring it if it does not match: the private key is
    authenticated by the credentials, the public key is not.

    :return: False if the private key is legacy and the public key is not:
             not a state produced by an upgrade (e.g. a private key restored
             from a copy preceding it); upgrading the key again would replace
             the public key the existing data is encrypted for.
    """
    if is_current_key(cc):
        # Raises where ML-KEM is not available: the keys cannot be used there
        pub_key = _str(GCE.get_public_key(cc))
        if obj.crypto_pub_key and _str(obj.crypto_pub_key) != pub_key:
            log.err("The public key of %s %s does not match its private key: restored", type(obj).__name__, obj.id)
            with allow_key_change(object_session(obj)):
                obj.crypto_pub_key = pub_key

            _forget_idle(object_session(obj), obj.tid)
    elif is_current_key(obj.crypto_pub_key):
        log.err("The private key of %s %s precedes the upgrade of its public key: not upgraded", type(obj).__name__, obj.id)
        return False

    return True


def _db_key_to_upgrade(session, obj, cc, key, needs_rekeying):
    """
    Return the private key of a user or of a whistleblower, verified under
    the write lock against the stored keys, and whether it is to be upgraded

    :param key: The key wrapping the stored private key; None if the key of
                the session is written by the caller (password change)
    :return: A tuple (private key, True if to be upgraded)
    """
    if not cc or not obj.crypto_pub_key:
        return cc, False

    if not needs_rekeying(obj, cc) and not _public_key_mismatch(cc, obj.crypto_pub_key):
        return cc, False

    db_write_lock(session)

    if key is None:
        # The key of the session is written by the caller: it must be
        # consistent. Not unlocked by the credentials, it restores at most a
        # public key replaced with the legacy key it upgraded, never replacing another
        # key (e.g. of a session preceding a concurrent change of the key)
        if is_current_key(cc) and not GCE.check_public_key(cc, obj.crypto_pub_key) and \
           not _is_downgraded_public_key(cc, obj.crypto_pub_key):
            raise ValueError("The key of the session does not match the key of the user")

        if not _db_check_keys(obj, cc):
            raise ValueError("The key of the session precedes the upgrade of the key of the user")
    else:
        # Changed concurrently (e.g. upgraded by another login): continue with
        # the stored key; nothing is done if the credentials do not unlock it anymore
        try:
            stored_cc = GCE.symmetric_decrypt_b64(key, obj.crypto_prv_key)
        except Exception:
            return cc, False

        if not _db_check_keys(obj, stored_cc):
            return cc, False

        cc = stored_cc

    return cc, needs_rekeying(obj, cc)


def db_rekey_user(session, tid, user, cc, key=None):
    """
    Upgrade the escrow key held by a user, the key of the user and its copies
    to the current cryptography

    Every copy of the user private key (password wrapped, recovery key wrapped,
    escrow wrapped) is updated so that any recovery procedure returns the
    upgraded key. The function computes everything before changing anything
    so that a failure leaves the user keys untouched.

    :param session: An ORM session
    :param tid: The tenant ID
    :param user: The user model
    :param cc: The current user private key
    :param key: The password-derived key wrapping the stored private key, None on
                a password change: the caller wraps the key with the new password
                and writes the escrow backups
    :return: The (possibly upgraded) user private key
    """
    if enabled() and cc and user.crypto_escrow_prv_key:
        _db_rekey_held_escrow_key(session, tid, user, cc)

    # The key of a user is upgraded only once the escrow keys for which its
    # escrow backups are encrypted are upgraded
    pq = db_pq_user_key(session, tid)

    def needs_rekeying(user, cc):
        return (pq and not is_current_key(cc)) or \
            is_legacy_symmetric_b64(user.crypto_prv_key) or \
            bool(user.crypto_rec_key and is_legacy_symmetric_b64(user.crypto_bkp_key))

    cc, needed = _db_key_to_upgrade(session, user, cc, key, needs_rekeying)
    if not needed:
        return cc

    upgrade_pq = pq and not is_current_key(cc)

    try:
        old_cc = cc
        new_cc = GCE.upgrade_private_key(old_cc) if upgrade_pq else old_cc

        changes = {}
        if key is not None:
            changes['crypto_prv_key'] = GCE.symmetric_encrypt_b64(key, new_cc)

        # The recovery key held by the user does not change: it was encrypted
        # for the legacy key, and the user is invited to view it again
        # and to replace it (see user.operation.change_recovery_key)
        if user.crypto_rec_key:
            rec_key = GCE.asymmetric_decrypt_b64(old_cc, user.crypto_rec_key)
            changes['crypto_bkp_key'] = GCE.symmetric_encrypt_b64(rec_key, new_cc)

        if upgrade_pq:
            new_pub = _str(GCE.get_public_key(new_cc))
            changes['crypto_pub_key'] = new_pub

            if user.crypto_rec_key:
                changes['crypto_rec_key'] = GCE.asymmetric_encrypt_b64(new_pub, rec_key)
                changes['clicked_recovery_key'] = False

            if key is not None:
                root_escrow_pub_key = ConfigFactory(session, 1).get_val('crypto_escrow_pub_key')
                if root_escrow_pub_key and user.crypto_escrow_bkp1_key:
                    changes['crypto_escrow_bkp1_key'] = GCE.asymmetric_encrypt_b64(root_escrow_pub_key, new_cc)

                if tid != 1:
                    tenant_escrow_pub_key = ConfigFactory(session, tid).get_val('crypto_escrow_pub_key')
                    if tenant_escrow_pub_key and user.crypto_escrow_bkp2_key:
                        changes['crypto_escrow_bkp2_key'] = GCE.asymmetric_encrypt_b64(tenant_escrow_pub_key, new_cc)

            if user.crypto_escrow_prv_key:
                changes['crypto_escrow_prv_key'] = rewrap_b64(old_cc, new_pub, user.crypto_escrow_prv_key)
    except Exception as e:
        log.err("Unable to perform the upgrade of the encryption of user %s: %s", user.id, e)
        return cc

    with allow_key_change(session):
        for k, v in changes.items():
            setattr(user, k, v)

    if upgrade_pq:
        _forget_idle(session, tid)

    # The copies of the keys of the reports encrypted for the legacy key, kept
    # by the upgraded key, are encrypted again by the Rekeying job

    return new_cc


def db_rekey_whistleblower(session, itip, cc, key):
    """
    Upgrade the key of a whistleblower to the current cryptography

    :param session: An ORM session
    :param itip: The internaltip model
    :param cc: The current whistleblower private key
    :param key: The receipt-derived key used to wrap the whistleblower private key
    :return: The (possibly upgraded) whistleblower private key
    """
    def needs_rekeying(itip, cc):
        return (enabled() and not is_current_key(cc)) or is_legacy_symmetric_b64(itip.crypto_prv_key)

    cc, needed = _db_key_to_upgrade(session, itip, cc, key, needs_rekeying)
    if not needed:
        return cc

    upgrade_pq = enabled() and not is_current_key(cc)

    try:
        new_cc = GCE.upgrade_private_key(cc) if upgrade_pq else cc
        crypto_prv_key = GCE.symmetric_encrypt_b64(key, new_cc)
        if upgrade_pq:
            new_pub = _str(GCE.get_public_key(new_cc))
            crypto_tip_prv_key = rewrap_b64(cc, new_pub, itip.crypto_tip_prv_key)
    except Exception as e:
        log.err("Unable to perform the upgrade of the encryption of tip %s: %s", itip.id, e)
        return cc

    itip.crypto_prv_key = crypto_prv_key
    if upgrade_pq:
        # The upgrade, performed with the private key unlocked by the
        # receipt, replaces the public key
        with allow_key_change(session):
            itip.crypto_pub_key = new_pub

        itip.crypto_tip_prv_key = crypto_tip_prv_key

        _forget_idle(session, itip.tid)

    return new_cc


#
# Escrow keys of the secondary tenants
#
def db_has_escrow_key(session, user, cc):
    """
    Return True if the user holds the escrow key of its tenant: its copy
    decrypts with the private key of the user and matches the escrow public
    key of the tenant.

    Verified at login, the result is kept in the session (ek) and authorizes
    the operations requiring the escrow key.
    """
    if not cc or not user.crypto_escrow_prv_key:
        return False

    pub_key = ConfigFactory(session, user.tid).get_val('crypto_escrow_pub_key')
    if not pub_key:
        return False

    try:
        escrow_prv_key = GCE.asymmetric_decrypt_b64(cc, user.crypto_escrow_prv_key)
    except Exception:
        return False

    return GCE.check_public_key(escrow_prv_key, pub_key)


def db_secondary_escrow_tids_query(session):
    """
    Return the query of the secondary tenants whose escrow key, accessible
    with the root escrow key, is still to be upgraded.

    The configuration has no index on the name of the variables: the query
    looks up the two variables of each tenant by primary key, instead of
    scanning the configuration of all the tenants (thousands of rows per
    tenant on a platform with thousands of them), and so returns its first
    row at once (see has_secondary_escrow_work).
    """
    def config(var_name, *conditions):
        # Config values are JSON encoded strings, between quotes
        raw = cast(models.Config.value, String)
        return exists().where(and_(models.Config.tid == models.Tenant.id,
                                   models.Config.var_name == var_name,
                                   func.length(raw) > 2,
                                   *[condition(raw) for condition in conditions]))

    return session.query(models.Tenant.id) \
                  .filter(models.Tenant.id.notin_({1} | secondary_escrow['failed']),
                          config('crypto_escrow_pub_key',
                                 lambda raw: func.substr(raw, 2, len(PQ_PUB_KEY_PREFIX)) != PQ_PUB_KEY_PREFIX),
                          config('crypto_escrow_prv_key'))


def db_get_secondary_escrow_tids(session):
    """
    Return the secondary tenants whose escrow key, accessible with the root
    escrow key, is still to be upgraded. Once the upgrade is completed no
    tenant is returned, as a platform may have thousands of them.
    """
    return sorted(x[0] for x in db_secondary_escrow_tids_query(session))


@transact
def get_secondary_escrow_tids(session):
    return db_get_secondary_escrow_tids(session)


# Set once no escrow key of the secondary tenants waits for the root escrow
# key: the query then looks up all the tenants (about 50 ms on a platform
# with thousands of them) and new escrow keys are generated hybrid while the
# root escrow key is hybrid (see db_pq_escrow_key)
#
# The tenants whose copy of the escrow key does not match its public key are
# remembered until the restart of the process: they would otherwise be found,
# and attempted, at every login of a holder of the root escrow key
secondary_escrow = {'done': False, 'failed': set()}


@transact
def has_secondary_escrow_work(session):
    """
    Return True if escrow keys of secondary tenants wait for the upgraded
    escrow key of the root tenant
    """
    if secondary_escrow['done'] or not is_current_key(ConfigFactory(session, 1).get_val('crypto_escrow_pub_key')):
        return False

    if db_secondary_escrow_tids_query(session).first() is not None:
        return True

    secondary_escrow['done'] = True
    return False


@transact
def rekey_secondary_escrow_key(session, user_id, user_cc, tid, root_keys=None):
    """
    Upgrade the escrow key of a secondary tenant with the root escrow key held by a user

    :param root_keys: A dictionary {copy held by the user: root escrow key}
                      kept by the task: the root escrow key is decrypted
                      once for all the tenants, not for each under the lock
    :return: False if the root escrow key is not accessible or not upgraded,
             None if the copy of the escrow key of the tenant does not
             decrypt or does not match its public key
    """
    db_write_lock(session)

    user = session.query(models.User).filter(models.User.id == user_id, models.User.tid == 1).one_or_none()
    root_escrow_pub_key = ConfigFactory(session, 1).get_val('crypto_escrow_pub_key')
    if user is None or not user.crypto_escrow_prv_key or not is_current_key(root_escrow_pub_key):
        return False

    if root_keys is None:
        root_keys = {}

    root_escrow_prv_key = root_keys.get(user.crypto_escrow_prv_key)
    if root_escrow_prv_key is None:
        try:
            root_escrow_prv_key = GCE.asymmetric_decrypt_b64(user_cc, user.crypto_escrow_prv_key)
        except (CryptoError, ValueError):
            return False

        root_keys.clear()
        root_keys[user.crypto_escrow_prv_key] = root_escrow_prv_key

    if not GCE.check_public_key(root_escrow_prv_key, root_escrow_pub_key):
        return False

    value = ConfigFactory(session, tid).get_val('crypto_escrow_prv_key')
    if value:
        try:
            escrow_prv_key = GCE.asymmetric_decrypt_b64(root_escrow_prv_key, value)
        except (CryptoError, ValueError):
            # A copy encrypted for another root escrow key (e.g. replaced since)
            log.err("The escrow key of tenant %d is not accessible with the root escrow key", tid)
            return None

        if db_rekey_escrow_key(session, tid, escrow_prv_key, 'the root escrow key') is None:
            return None

    return True


#
# Reports
#
class TipNotAccessible(ValueError):
    pass


# Fields encrypted with the key of a report, each containing a base64 encoded ciphertext
TIP_ENCRYPTED_FIELDS = [
    (models.InternalTip, models.InternalTip.id, ['label']),
    (models.InternalTipAnswers, models.InternalTipAnswers.internaltip_id, ['answers']),
    (models.InternalTipData, models.InternalTipData.internaltip_id, ['value']),
    (models.Comment, models.Comment.internaltip_id, ['content']),
    (models.InternalFile, models.InternalFile.internaltip_id, ['name', 'content_type', 'size']),
    (models.ReceiverFile, models.ReceiverFile.internaltip_id, ['name', 'description', 'content_type', 'size']),
    (models.IdentityAccessRequest, models.IdentityAccessRequest.internaltip_id, ['request_motivation', 'reply_motivation']),
]


def _db_tip_key_copies(session, itip):
    """
    Return the copies of the key of a report held by the whistleblower, by
    the recipients and by the custodians as a list of
    (model having the crypto_tip_prv_key attribute, owner, owner public key)
    where the owner is None for the whistleblower and the user id otherwise
    """
    ret = []

    if itip.crypto_tip_prv_key and itip.crypto_pub_key:
        ret.append((itip, None, itip.crypto_pub_key))

    for rtip, user_id, pub_key in session.query(models.ReceiverTip, models.User.id, models.User.crypto_pub_key) \
                                         .filter(models.ReceiverTip.internaltip_id == itip.id,
                                                 models.ReceiverTip.crypto_tip_prv_key != '',
                                                 models.User.id == models.ReceiverTip.receiver_id):
        if pub_key:
            ret.append((rtip, user_id, pub_key))

    for iarc, user_id, pub_key in session.query(models.IdentityAccessRequestCustodian, models.User.id, models.User.crypto_pub_key) \
                                         .filter(models.IdentityAccessRequest.internaltip_id == itip.id,
                                                 models.IdentityAccessRequestCustodian.identityaccessrequest_id == models.IdentityAccessRequest.id,
                                                 models.IdentityAccessRequestCustodian.crypto_tip_prv_key != '',
                                                 models.User.id == models.IdentityAccessRequestCustodian.custodian_id):
        if pub_key:
            ret.append((iarc, user_id, pub_key))

    return ret


def _db_get_tip_prv_key(session, itip, source):
    """
    Decrypt the key of a report with the key of one of the parties having access to it

    :param source: ('whistleblower', private key) | ('user', user_id, private key)
    """
    if source[0] == 'whistleblower':
        if not itip.crypto_tip_prv_key:
            raise TipNotAccessible("The whistleblower has no access to the tip")

        return GCE.asymmetric_decrypt_b64(source[1], itip.crypto_tip_prv_key)

    user_id, user_cc = source[1], source[2]
    for obj, owner, _ in _db_tip_key_copies(session, itip):
        if owner == user_id:
            return GCE.asymmetric_decrypt_b64(user_cc, obj.crypto_tip_prv_key)

    raise TipNotAccessible("The user has no access to the tip")


class TipChanged(Exception):
    """
    The key of a report or its copies, read under the write lock, are not
    the ones its upgrade has been prepared with (see rekey_tip)
    """


# The attempts of rekey_tip
TIP_ATTEMPTS = 5


def _copy_id(obj):
    """
    Return the identity of the row holding a copy of the key of a report
    """
    return inspect(obj).identity_key[:2]


@transact
def prepare_tip_rekey(session, itip_id, source):
    """
    Generate the upgraded key of a report and encrypt it for all the parties
    having access to it, without acquiring the write lock: the hybrid
    encapsulations, one for each holder, are not performed while holding it.

    The key of a report is upgraded, by the task of any of its holders,
    once all the users of its tenant and its whistleblower have a hybrid
    key (see _db_upgradable_tip): the upgraded key, and the content key it
    carries, are never encrypted with X25519 alone.

    :param source: The key giving access to the report (see _db_get_tip_prv_key)
    :return: The values read and the values to be written by apply_tip_rekey,
             None if the key of the report is not to be upgraded
    """
    itip = session.query(models.InternalTip).filter(models.InternalTip.id == itip_id).one_or_none()
    if itip is None or not itip.crypto_tip_pub_key or is_current_key(itip.crypto_tip_pub_key):
        return None

    tip_prv_key = _db_get_tip_prv_key(session, itip, source)
    ret = {'tip_prv_key': tip_prv_key, 'tip_pub_key': itip.crypto_tip_pub_key}

    if _is_downgraded_public_key(tip_prv_key, itip.crypto_tip_pub_key):
        ret['restored_pub_key'] = _str(GCE.get_public_key(tip_prv_key))
        return ret

    if not _db_upgradable_tip(session, itip):
        return None

    # The copies are written only with a verified key
    if not GCE.check_public_key(tip_prv_key, itip.crypto_tip_pub_key):
        raise ValueError("The key of the tip does not match its public key")

    new_prv_key = GCE.upgrade_private_key(tip_prv_key, content_key=True)
    new_pub_key = _str(GCE.get_public_key(new_prv_key))

    # The new keypair is remembered as verified: the content is encrypted
    # under the lock without deriving the public key again
    GCE.check_public_key(new_prv_key, new_pub_key)

    # {row: (copy read, public key of its holder, copy of the upgraded key)}
    ret.update({
        'new_prv_key': new_prv_key,
        'new_pub_key': new_pub_key,
        'copies': {_copy_id(obj): (_str(obj.crypto_tip_prv_key), _str(pub_key), GCE.asymmetric_encrypt_b64(pub_key, new_prv_key))
                   for obj, _, pub_key in _db_tip_key_copies(session, itip)}
    })

    return ret


def _legacy_plaintext(prv_key, value):
    """
    Return the plaintext of a base64 encoded value encrypted with the legacy
    formats for a key, or None for the values in the content format and the
    values that are not ciphertexts for the key (e.g. the plaintext of the
    reports without encryption).
    """
    if not isinstance(value, (str, bytes)) or not value or _str(value).startswith(CONTENT_B64_PREFIX):
        return None

    # Any other failure (e.g. of the memory) stops the upgrade of the report, to
    # be attempted again: the value, skipped, would not be readable anymore
    # with the upgraded key
    try:
        return GCE.asymmetric_decrypt_b64(prv_key, value)
    except (CryptoError, TypeError, ValueError):
        return None


def db_rekey_tip_content(session, itip, old_prv_key, new_prv_key):
    """
    Re-encrypt with the content key of the upgraded key of a report its
    content encrypted with the legacy key; performed only when the key of
    the report is upgraded: afterwards the content is accepted only in the
    content format (GCE.content_decrypt).

    The values that are not ciphertexts for the legacy key are left
    untouched (see _legacy_plaintext). The keypair is verified once:
    the transaction holds the write lock for all the content of the report.
    """
    encrypt = GCE.content_encryptor_b64(itip.crypto_tip_pub_key, new_prv_key)

    for model, column, fields in TIP_ENCRYPTED_FIELDS:
        for obj in session.query(model).filter(column == itip.id):
            for field in fields:
                data = _legacy_plaintext(old_prv_key, getattr(obj, field))
                if data is not None:
                    setattr(obj, field, encrypt(data))


def _db_upgradable_tip(session, itip):
    """
    Return True if the key of a report can be upgraded: its whistleblower,
    the other holders of its key and the holders of the escrow keys have a
    hybrid key (see db_pq_tip_key), so that the upgraded key is encrypted for
    each of them with the hybrid KEM.

    The keys are upgraded at the logins: the task of any holder of the report
    afterwards upgrades it.
    """
    return bool(itip.crypto_tip_prv_key) and is_current_key(itip.crypto_pub_key) and \
        db_pq_tip_key(session, itip.tid) and \
        all(is_current_key(pub_key) for _, _, pub_key in _db_tip_key_copies(session, itip))


@transact
def apply_tip_rekey(session, itip_id, prepared):
    """
    Write the upgraded key of a report, the copies of the key held by the
    parties having access to it and its content, as prepared by
    prepare_tip_rekey: under the write lock the key of the report, its
    copies and the keys of their holders are only verified not to have
    changed since, and all of them are written in the same transaction.

    :raises TipChanged: if they have changed: to be prepared again
    """
    db_write_lock(session)

    itip = session.query(models.InternalTip).filter(models.InternalTip.id == itip_id).one_or_none()
    if itip is None:
        return

    if _str(itip.crypto_tip_pub_key) != _str(prepared['tip_pub_key']):
        raise TipChanged

    if 'restored_pub_key' in prepared:
        log.err("The public key of tip %s has been downgraded: restored", itip.id)
        with allow_key_change(session):
            itip.crypto_tip_pub_key = prepared['restored_pub_key']

        _forget_idle(session, itip.tid)
        return

    # An escrow key or a copy may have been given meanwhile to a legacy key
    if not _db_upgradable_tip(session, itip):
        raise TipChanged

    # The holders are the ones the key has been encrypted for, each with the
    # copy and the key read: the hybrid keys do not change anymore
    copies = {_copy_id(obj): (obj, pub_key) for obj, _, pub_key in _db_tip_key_copies(session, itip)}
    if set(copies) != set(prepared['copies']) or \
       any((_str(obj.crypto_tip_prv_key), _str(pub_key)) != prepared['copies'][k][:2] for k, (obj, pub_key) in copies.items()):
        raise TipChanged

    for k, (obj, _) in copies.items():
        obj.crypto_tip_prv_key = prepared['copies'][k][2]

    # The upgrade, performed with the private key verified against the
    # public key, replaces the public key
    with allow_key_change(session):
        itip.crypto_tip_pub_key = prepared['new_pub_key']

    # The content is upgraded in the same transaction of the key: a report
    # with an upgraded key always has its content in the content format
    db_rekey_tip_content(session, itip, prepared['tip_prv_key'], prepared['new_prv_key'])

    # The files of the report are to be verified
    _forget_idle(session, itip.tid)


@inlineCallbacks
def rekey_tip(itip_id, source):
    """
    Upgrade the key of a report, its content and the copies of the key
    held by the parties having access to it: prepared without the write
    lock (see prepare_tip_rekey) and written under it (see apply_tip_rekey),
    again if the report has changed meanwhile.

    :param source: The key giving access to the report (see _db_get_tip_prv_key)
    """
    for _ in range(TIP_ATTEMPTS):
        prepared = yield prepare_tip_rekey(itip_id, source)
        if prepared is None:
            return

        try:
            yield apply_tip_rekey(itip_id, prepared)
            return
        except TipChanged:
            pass

    # Not expected: the copies change only at the upgrades of the keys and when an access is given
    raise TipChanged("The tip keeps changing")


def _sql_tid(tid, holder):
    """
    Select the reports of a tenant; for the reports of a holder, looked up
    by their id, without the index on the tenant: SQLite would otherwise
    read all the reports of the tenant, at every login
    """
    return (models.InternalTip.tid + 0 if holder else models.InternalTip.tid) == tid


def db_get_tips_to_rekey(session, tid, user_id=None, itip_id=None):
    """
    Return the query of the reports accessible by a user or by a
    whistleblower whose key is to be upgraded (see _db_upgradable_tip)

    :param user_id: Restrict to the reports accessible by this user
    :param itip_id: Restrict to this report, of the whistleblower of a task
    """
    ITip = models.InternalTip
    R = models.ReceiverTip
    IAR = models.IdentityAccessRequest
    IARC = models.IdentityAccessRequestCustodian

    query = session.query(ITip.id).filter(_sql_tid(tid, user_id or itip_id),
                                          sql_legacy_key(ITip.crypto_tip_pub_key),
                                          ITip.crypto_tip_prv_key != '',
                                          sql_current_key(ITip.crypto_pub_key))

    if not db_pq_tip_key(session, tid):
        return query.filter(false())

    for tips in _db_tips_with_legacy_holders(session, tid):
        query = query.filter(ITip.id.notin_(tips))

    if itip_id is not None:
        query = query.filter(ITip.id == itip_id)

    if user_id is not None:
        # Non correlated subqueries, evaluated once: correlated subqueries
        # filtering on the user would scan all the reports of the user per report
        query = query.filter(or_(ITip.id.in_(session.query(R.internaltip_id)
                                                 .filter(R.receiver_id == user_id,
                                                         R.crypto_tip_prv_key != '')),
                                 ITip.id.in_(session.query(IAR.internaltip_id)
                                                 .filter(IARC.identityaccessrequest_id == IAR.id,
                                                         IARC.custodian_id == user_id,
                                                         IARC.crypto_tip_prv_key != ''))))

    return query


def db_get_tip_ids_to_rekey(session, tid, user_id=None, itip_id=None):
    """
    Return the ids of the reports that need to be upgraded (see
    db_get_tips_to_rekey), except the ones that the key of the holder failed
    to upgrade (see tips_failed)
    """
    holder = user_id or itip_id
    return [x[0] for x in db_get_tips_to_rekey(session, tid, user_id, itip_id) if (holder, x[0]) not in tips_failed]


@transact
def get_tips_to_rekey(session, tid, user_id=None, itip_id=None):
    return db_get_tip_ids_to_rekey(session, tid, user_id, itip_id)


#
# Files
#
def db_query_tips_with_files(session, tid, user_id=None, itip_id=None):
    """
    Return the query of the reports with an upgraded key and with files,
    accessible by a user or by a whistleblower
    """
    ITip = models.InternalTip

    query = session.query(ITip.id).filter(_sql_tid(tid, user_id or itip_id),
                                          sql_current_key(ITip.crypto_tip_pub_key),
                                          or_(exists().where(models.InternalFile.internaltip_id == ITip.id),
                                              exists().where(models.ReceiverFile.internaltip_id == ITip.id)))

    if itip_id is not None:
        query = query.filter(ITip.id == itip_id)

    if user_id is not None:
        # A non correlated subquery: the reports are looked up from the ones of the user
        query = query.filter(ITip.id.in_(session.query(models.ReceiverTip.internaltip_id)
                                                .filter(models.ReceiverTip.receiver_id == user_id,
                                                        models.ReceiverTip.crypto_tip_prv_key != '')))

    return query


def db_get_tips_with_files(session, tid, user_id=None, itip_id=None):
    """
    Return the ids of the reports with an upgraded key and with files,
    accessible by a user or by a whistleblower, whose files are still to be
    verified
    """
    holder = user_id or itip_id
    return [x[0] for x in db_query_tips_with_files(session, tid, user_id, itip_id)
            if x[0] not in files_done and (holder, x[0]) not in tips_failed]


@transact
def get_tips_with_files(session, tid, user_id=None, itip_id=None):
    return db_get_tips_with_files(session, tid, user_id, itip_id)


@transact
def get_tip_files(session, itip_id, source=None):
    """
    Return the key of a report with an upgraded key and the ids of its files

    :param source: The key giving access to the report; without it the key
                   of the report is not decrypted (see rekey_tip_files)
    :return: A tuple (private key of the report, public key of the report,
             ids of the files, ids of the files of the previous storage
             models, id of the report, ids of the files that may still be
             written), or None
    """
    itip = session.query(models.InternalTip).filter(models.InternalTip.id == itip_id).one_or_none()
    if itip is None or not is_current_key(itip.crypto_tip_pub_key):
        return None

    tip_prv_key = None
    if source is not None:
        tip_prv_key = _db_get_tip_prv_key(session, itip, source)
        if not GCE.check_public_key(tip_prv_key, itip.crypto_tip_pub_key):
            raise ValueError("The key of the tip does not match its public key")

    files = session.query(models.InternalFile.id, models.InternalFile.creation_date) \
                   .filter(models.InternalFile.internaltip_id == itip.id).all()
    files += session.query(models.ReceiverFile.id, models.ReceiverFile.creation_date) \
                    .filter(models.ReceiverFile.internaltip_id == itip.id).all()
    ids = [x[0] for x in files]
    recent = {x[0] for x in files if x[1] > datetime_now() - timedelta(seconds=FILES_MIN_AGE)}

    # Present on disk only if stored by previous versions of the software
    old_ids = [x[0] for x in session.query(models.WhistleblowerFile.id)
                                    .filter(models.WhistleblowerFile.internalfile_id == models.InternalFile.id,
                                            models.InternalFile.internaltip_id == itip.id)]

    return tip_prv_key, itip.crypto_tip_pub_key, ids, old_ids, itip.id, recent


def use_tip_files(itip_id, reader):
    """
    Declare that the files of a report are going to be read: to be called
    before reading the key of the report, and followed by
    release_tip_files(reader) once the files are read, also on failure. The
    keys of the files are not upgraded meanwhile.

    Idempotent for a reader (e.g. the handler of a request): a transaction
    calling it may be retried.
    """
    with files_in_use_lock:
        files_in_use[itip_id].add(reader)


def release_tip_files(reader):
    """
    Release the reports declared by a reader (see use_tip_files); a reader
    that has declared none is ignored
    """
    with files_in_use_lock:
        for itip_id in [k for k, v in files_in_use.items() if reader in v]:
            files_in_use[itip_id].discard(reader)
            if not files_in_use[itip_id]:
                del files_in_use[itip_id]


def _tip_files_in_use(itip_id):
    with files_in_use_lock:
        return bool(files_in_use.get(itip_id))


def _has_legacy_file_key(path):
    """
    Return False if the header of a file tells, without any key, that the
    key of the file is not to be upgraded: not encrypted for an X25519 key
    or already upgraded (see GCE.streaming_encryption_upgrade_key)
    """
    size = crypto.STREAM_LEGACY_SEALED_SIZE

    with open(path, 'rb') as fd:
        head = fd.read(7)
        if head[:len(crypto.MAGIC)] != crypto.MAGIC:
            offset = 0
        elif len(head) == 7 and head[4] == crypto.VERSION_V2:
            offset = 5
        elif len(head) == 7 and head[4] == crypto.VERSION_V4:
            if struct.unpack('>H', head[5:7])[0] != size:
                return False

            offset = 7
        else:
            return True

        fd.seek(offset)
        return fd.read(size) != bytes(size)


# The result of rekey_files without the key of the report, if needed
NEEDS_KEY = 'needs key'


def rekey_files(tip_prv_key, tip_pub_key, ids, old_ids, itip_id=None, recent=None, deadline=None):
    """
    Upgrade the keys of the files of a report written before the upgrade of
    its key (see GCE.streaming_encryption_upgrade_key); the files are not rewritten.

    The files of a report being read (see use_tip_files) are left to a
    following task: checked before each file, as whoever reads them declares
    it before reading the key of the report, read after the upgrade of the
    key of the report that precedes the upgrade of its files.

    :param tip_prv_key: The key of the report, None to only verify by
                        their header that no key is to be upgraded
    :param recent: The ids of the files that may still be written, waited
                   for if missing (by default all); the others are missing
                   because never stored (e.g. a failed delivery)
    :param deadline: The time (time.monotonic) after which no further file is upgraded
    :return: True if no file is left to be upgraded, INTERRUPTED if the
             deadline has been reached, NEEDS_KEY if the key of a file is
             to be upgraded and the key of the report is not provided
    """
    ret = True
    for file_id in ids + old_ids:
        if itip_id is not None and _tip_files_in_use(itip_id):
            return False

        if deadline is not None and _expired(deadline):
            return INTERRUPTED

        path = os.path.join(Settings.attachments_path, file_id)

        try:
            directory_traversal_check(Settings.attachments_path, path)

            # The header first: the upgrade of the key writes the file, that
            # checked by its age would seem still to be written for a while
            if not _has_legacy_file_key(path):
                continue

            if time.time() - os.path.getmtime(path) < FILES_MIN_AGE:
                ret = False
                continue

            if tip_prv_key is None:
                return NEEDS_KEY

            GCE.streaming_encryption_upgrade_key(tip_prv_key, tip_pub_key, path)
        except FileNotFoundError:
            # A file not yet stored is left to a following task
            if file_id in ids:
                if recent is None or file_id in recent:
                    ret = False
                else:
                    log.err("The file %s is missing: its key is not upgraded", file_id)
        except OSError as e:
            ret = False
            log.err("Unable to upgrade the key of file %s: %s", file_id, e)
        except CryptoError:
            # A file encrypted with a key of the previous encryption models
            pass
        except Exception as e:
            log.err("The key of file %s is not upgraded: %s", file_id, e)

    return ret


@inlineCallbacks
def rekey_tip_files(itip_id, source, deadline=None):
    """
    Upgrade the keys of the files of a report, outside of the database transaction

    The files are first verified by their header: the key of the report is
    decrypted, a hybrid decapsulation, only if the key of a file is to be
    upgraded, and not for every report at every restart of the process.

    :return: As rekey_files
    """
    for key in (None, source):
        ret = yield get_tip_files(itip_id, key)
        if ret is None:
            return True

        ret = yield deferToThread(rekey_files, *ret, deadline=deadline)
        if ret != NEEDS_KEY:
            break

    return ret


#
# Tasks
#
def _remove_expired_tasks():
    """
    Remove the expired tasks, with the keys they carry, even if not reached;
    performed by every run and at every login, as a run may wait for long
    for the database (e.g. locked by a maintenance)
    """
    now = time.monotonic()
    for key in [key for key, task in queue.items() if now > task['expiration']]:
        del queue[key]

    for holders in list(idle.values()):
        for holder in [k for k, v in list(holders.items()) if now > v]:
            holders.pop(holder, None)


def _enqueue(key, task):
    task.update({
        'expiration': time.monotonic() + TASK_LIFETIME,
        'failed': set()
    })

    previous = queue.get(key)
    if previous is not None:
        task['escrow'] = task.get('escrow') or previous.get('escrow')

    queue[key] = task


@transact
def has_work(session, tid, user_id=None, itip_id=None):
    """
    Return True if reports accessible by a user or by a whistleblower are to
    be upgraded or have files to be verified
    """
    return bool(db_get_tip_ids_to_rekey(session, tid, user_id, itip_id)) or \
        bool(db_get_tips_with_files(session, tid, user_id, itip_id))


@inlineCallbacks
def _has_work(tid, holder, **filters):
    """
    Perform has_work for a holder, remembering the holders found without work (see idle)
    """
    # The holders of the tenant may be forgotten meanwhile: the result is
    # then written to the dictionary that has been forgotten
    holders = idle.setdefault(tid, {})
    if time.monotonic() < holders.get(holder, 0):
        return False

    if (yield has_work(tid, **filters)):
        return True

    holders[holder] = time.monotonic() + IDLE_LIFETIME
    return False


@inlineCallbacks
def enqueue_user(tid, user_id, user_cc, escrow=False):
    """
    Enqueue the upgrade of the data accessible by a user: the reports it has
    access to and, if the user holds the escrow key of the root tenant, the
    escrow keys of the secondary tenants waiting for it. The private key of
    the user is kept in memory only if needed.

    A failure is logged and not raised: the login, or the change of the
    password, that calls it has been performed.
    """
    try:
        _remove_expired_tasks()

        if not (enabled() and user_cc):
            return

        escrow = bool(escrow and tid == 1 and (yield has_secondary_escrow_work()))

        if not escrow and not (yield _has_work(tid, user_id, user_id=user_id)):
            return

        _enqueue(('user', user_id), {'type': 'user', 'tid': tid, 'id': user_id, 'cc': user_cc, 'escrow': escrow})
    except Exception as e:
        log.err("Unable to enqueue the upgrade of the encryption of the data of user %s: %s", user_id, e)


@inlineCallbacks
def enqueue_whistleblower(tid, itip_id, wb_cc):
    """
    Enqueue the upgrade of the report of a whistleblower; the private key of
    the whistleblower is kept in memory only if needed; a failure is logged
    and not raised, as for enqueue_user
    """
    try:
        _remove_expired_tasks()

        if not (enabled() and wb_cc):
            return

        if not (yield _has_work(tid, itip_id, itip_id=itip_id)):
            return

        _enqueue(('whistleblower', itip_id), {'type': 'whistleblower', 'tid': tid, 'id': itip_id, 'cc': wb_cc})
    except Exception as e:
        log.err("Unable to enqueue the upgrade of the encryption of tip %s: %s", itip_id, e)


# The result of a step interrupted by the deadline, resumed by the following run
INTERRUPTED = 'interrupted'


def _pause():
    return deferLater(reactor, STEP_PAUSE, lambda: None)


def _expired(deadline):
    return time.monotonic() >= deadline


@inlineCallbacks
def _for_each_tip(task, step, ids, deadline):
    """
    Perform a step on each report once per task, even if the task is resumed by a following run

    :param step: A tuple (name, function of the report id)
    :return: True if all the reports have been processed
    """
    done = task.setdefault('done', set())
    name, function = step

    for itip_id in ids:
        if (name, itip_id) in done:
            continue

        done.add((name, itip_id))

        if (yield function(itip_id)) == INTERRUPTED:
            done.discard((name, itip_id))

        yield _pause()

        if _expired(deadline):
            return False

    return True


def _is_permanent(e):
    """
    Return True for the failures that do not change by themselves (e.g. a
    key that does not decrypt or does not match), unlike the ones of the
    database (e.g. locked)
    """
    return isinstance(e, (CryptoError, ValueError))


def _tip_failed(itip_id, source, e):
    """
    Remember the report that the key of a holder failed to upgrade (see tips_failed)
    """
    if _is_permanent(e):
        tips_failed.add((source[1] if source[0] == 'user' else itip_id, itip_id))


@inlineCallbacks
def _rekey_tip(itip_id, source):
    try:
        yield rekey_tip(itip_id, source)
    except Exception as e:
        _tip_failed(itip_id, source, e)
        log.err("Unable to upgrade the encryption of tip %s: %s", itip_id, e)


@inlineCallbacks
def _rekey_files_of_tip(itip_id, source, deadline=None):
    try:
        ret = yield rekey_tip_files(itip_id, source, deadline)
        if ret is True:
            files_done.add(itip_id)

        return ret
    except Exception as e:
        _tip_failed(itip_id, source, e)
        log.err("Unable to upgrade the keys of the files of tip %s: %s", itip_id, e)


@inlineCallbacks
def _process_secondary_escrow_keys(task, deadline):
    """
    Perform the upgrade of the escrow keys of the secondary tenants
    accessible with the root escrow key held by the user of a task

    :return: True if completed
    """
    for tid in (yield get_secondary_escrow_tids()):
        if tid in task['failed']:
            continue

        try:
            result = yield rekey_secondary_escrow_key(task['id'], task['cc'], tid, task.setdefault('root_keys', {}))
            if result is None:
                # Not attempted again
                task['failed'].add(tid)
                secondary_escrow['failed'].add(tid)
            elif not result:
                return True
        except Exception as e:
            task['failed'].add(tid)
            if _is_permanent(e):
                # Not depending on the task: not attempted again at every login
                secondary_escrow['failed'].add(tid)

            log.err("Unable to upgrade the escrow key of tenant %d: %s", tid, e)

        yield _pause()

        if _expired(deadline):
            return False

    return True


@inlineCallbacks
def process_task(task, deadline):
    """
    Perform the upgrade of the data accessible with the key of a task

    :return: True if completed
    """
    if task['type'] == 'whistleblower':
        source = ('whistleblower', task['cc'])
        filters = {'itip_id': task['id']}
    else:
        if task.get('escrow'):
            if not (yield _process_secondary_escrow_keys(task, deadline)):
                return False

            task['escrow'] = False
            task.pop('root_keys', None)

        source = ('user', task['id'], task['cc'])
        filters = {'user_id': task['id']}

    ids = yield get_tips_to_rekey(task['tid'], **filters)
    if not (yield _for_each_tip(task, ('tips', lambda itip_id: _rekey_tip(itip_id, source)), ids, deadline)):
        return False

    ids = yield get_tips_with_files(task['tid'], **filters)
    return (yield _for_each_tip(task, ('files', lambda itip_id: _rekey_files_of_tip(itip_id, source, deadline)), ids, deadline))


@inlineCallbacks
def run(time_budget=None):
    """
    Process the queue of the tasks; invoked periodically by the Rekeying job.

    Every run performs at least one step (a transaction) and stops starting
    new steps once the time budget is exhausted; the remaining work is
    performed by the following runs. Completed and expired tasks are removed
    from the queue.
    """
    if not enabled():
        queue.clear()
        return

    if time_budget is None:
        time_budget = TIME_BUDGET

    deadline = time.monotonic() + time_budget

    _remove_expired_tasks()

    for key in list(queue):
        task = queue.get(key)
        if task is None:
            continue

        try:
            completed = yield process_task(task, deadline)
        except Exception as e:
            log.err("Unable to perform the upgrade of the encryption: %s", e)
            completed = True

        if queue.get(key) is task:
            if completed:
                del queue[key]
            else:
                # The following run starts from the other tasks
                queue.move_to_end(key)

        if _expired(deadline):
            break
