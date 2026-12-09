"""
Rekeying: upgrade of the keys of the users and of the escrow keys to the
current cryptography.

Current cryptography (see the section "Current cryptography" below):
  - asymmetric keys: hybrid keys, Composite ML-KEM ML-KEM-1024 + P-384;
  - asymmetric ciphertexts: hybrid KEM with AES-256-GCM ('GCEK' v1);
  - symmetric ciphertexts: AES-256-GCM ('GCES' v1).

The reports and the files stored before the upgrade are not changed: they
remain readable with the upgraded keys, that keep the legacy X25519 key only
to decrypt them.
The reports created afterwards use the current cryptography, and their keys
are encrypted with it for the users having upgraded their key.

The keys are upgraded without database migrations:

  - at login, synchronously, the keys that can be unlocked with the
    credentials of the user: the escrow key held by the user and the key of
    the user, wrapped with the key derived client-side from the password,
    together with its copies (recovery, escrow backups, copy of the escrow
    key);
  - asynchronously, by the Rekeying job, the escrow keys of the secondary
    tenants, accessible with the escrow key of the root tenant: the login of
    a user holding it enqueues a task carrying the private key of the user,
    kept in memory for a limited time.

A key is upgraded only once the keys for which its copies are encrypted are
upgraded: the key of a user once the escrow keys holding its escrow backups,
the escrow key of a secondary tenant once the escrow key of the root tenant
holding its copy. An upgraded key is thus never encrypted for a key of an
escrow using X25519 alone. The copies of an upgraded escrow key held by
other users remain encrypted for their X25519 key until their login.

Upgraded keys keep the legacy X25519 key besides the new composite key: the
data encrypted for the previous key remains decryptable during and after the
upgrade, so that every step can be interrupted at any time.

Every step acquires the database write lock before reading the keys it
changes, so that concurrent upgrades are serialized, and operates in a
short transaction.

A future change of the cryptography requires updating the section
"Current cryptography" and GCE.upgrade_private_key.
"""
import time

from collections import OrderedDict

from nacl.encoding import Base64Encoder
from nacl.exceptions import CryptoError
from sqlalchemy import String, and_, cast, exists, func

from globaleaks import models
from globaleaks.models.config import ConfigFactory
from globaleaks.orm import db_write_lock, transact
from globaleaks.utils import crypto
from globaleaks.utils.crypto import GCE
from globaleaks.utils.log import log

from twisted.internet.defer import inlineCallbacks


# Maximum time a task (and the private key it carries) is kept in memory
TASK_LIFETIME = 3600

# Time after which a run of the job stops starting new steps. The job runs
# every 10 seconds: the budget limits the share of the time spent by the
# upgrade, competing for the CPU (and for the GIL) with the requests.
TIME_BUDGET = 5

# Tasks enqueued at login, processed by the Rekeying job
queue = OrderedDict()


def reset_state():
    secondary_escrow['done'] = False
    secondary_escrow['failed'].clear()
    queue.clear()


#
# Current cryptography
#
PQ_PUB_KEY_PREFIX = crypto.PQ_PUB_KEY_PREFIX.decode()


def enabled():
    return crypto.PQ_ENABLED


def is_current_key(key):
    return GCE.is_pq_key(key)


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


def check_public_key(prv_key, pub_key):
    return not pub_key or GCE.check_public_key(prv_key, pub_key)


def _is_downgraded_public_key(prv_key, pub_key):
    """
    Return True if pub_key is the legacy public key upgraded by a current
    private key: whoever wrote prv_key knew the private key of pub_key, so
    the public key can be restored from it even where the copy of the
    private key is not authenticated (escrow keys)
    """
    try:
        return is_current_key(prv_key) and bool(pub_key) and not is_current_key(pub_key) and \
            GCE.get_legacy_public_key(prv_key) == _str(pub_key).encode()
    except Exception:
        return False


#
# Escrow keys
#
def _db_escrow_pub_keys(session, tid):
    """
    Return the escrow public keys for which the escrow backups of the users
    of a tenant are encrypted
    """
    keys = [ConfigFactory(session, 1).get_val('crypto_escrow_pub_key')]
    if tid != 1:
        keys.append(ConfigFactory(session, tid).get_val('crypto_escrow_pub_key'))

    return [key for key in keys if key]


def db_pq_user_key(session, tid):
    """
    Return True if the key of a user of a tenant can be hybrid: the escrow
    keys holding its escrow backups are hybrid
    """
    return enabled() and all(is_current_key(k) for k in _db_escrow_pub_keys(session, tid))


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
        config.set_val('crypto_escrow_pub_key', _str(GCE.get_public_key(escrow_prv_key)))
    elif not check_public_key(escrow_prv_key, pub_key):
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
    return is_current_key(cc) and not check_public_key(cc, pub_key)


def _db_check_keys(obj, cc):
    """
    Verify the public key of a user against the private key, restoring it if
    it does not match: the private key is authenticated by the credentials,
    the public key is not.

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
            obj.crypto_pub_key = pub_key
    elif is_current_key(obj.crypto_pub_key):
        log.err("The private key of %s %s precedes the upgrade of its public key: not upgraded", type(obj).__name__, obj.id)
        return False

    return True


def _db_key_to_upgrade(session, obj, cc, key, needs_rekeying):
    """
    Return the private key of a user, verified under the write lock against
    the stored keys, and whether it is to be upgraded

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
        if is_current_key(cc) and not check_public_key(cc, obj.crypto_pub_key) and \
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

    for k, v in changes.items():
        setattr(user, k, v)

    # The copies of the keys of the existing reports remain encrypted for the
    # legacy key, kept by the upgraded key

    return new_cc


#
# Escrow keys of the secondary tenants
#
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
def rekey_secondary_escrow_key(session, user_id, user_cc, tid):
    """
    Upgrade the escrow key of a secondary tenant with the root escrow key held by a user

    :return: False if the root escrow key is not accessible or not upgraded,
             None if the copy of the escrow key of the tenant does not
             decrypt or does not match its public key
    """
    db_write_lock(session)

    user = session.query(models.User).filter(models.User.id == user_id, models.User.tid == 1).one_or_none()
    root_escrow_pub_key = ConfigFactory(session, 1).get_val('crypto_escrow_pub_key')
    if user is None or not user.crypto_escrow_prv_key or not is_current_key(root_escrow_pub_key):
        return False

    try:
        root_escrow_prv_key = GCE.asymmetric_decrypt_b64(user_cc, user.crypto_escrow_prv_key)
    except (CryptoError, ValueError):
        return False

    if not check_public_key(root_escrow_prv_key, root_escrow_pub_key):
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
# Tasks
#
@inlineCallbacks
def enqueue_user(tid, user_id, user_cc, escrow=False):
    """
    Enqueue the upgrade of the escrow keys of the secondary tenants, if the
    user holds the escrow key of the root tenant and some are waiting for it:
    the private key of the user is kept in memory only if needed
    """
    if not (enabled() and user_cc and escrow and tid == 1):
        return

    if not (yield has_secondary_escrow_work()):
        return

    queue[('user', user_id)] = {'id': user_id,
                                'cc': user_cc,
                                'expiration': time.monotonic() + TASK_LIFETIME,
                                'failed': set()}


def _expired(deadline):
    return time.monotonic() >= deadline


@inlineCallbacks
def process_task(task, deadline):
    """
    Perform the upgrade of the escrow keys accessible with the key of a task

    :return: True if completed
    """
    for tid in (yield get_secondary_escrow_tids()):
        if tid in task['failed']:
            continue

        try:
            result = yield rekey_secondary_escrow_key(task['id'], task['cc'], tid)
            if result is None:
                # Not attempted again
                task['failed'].add(tid)
                secondary_escrow['failed'].add(tid)
            elif not result:
                return True
        except Exception as e:
            task['failed'].add(tid)
            log.err("Unable to upgrade the escrow key of tenant %d: %s", tid, e)

        if _expired(deadline):
            return False

    return True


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

    # The expired tasks are removed, with the keys they carry, even if not reached
    now = time.monotonic()
    for key in [key for key, task in queue.items() if now > task['expiration']]:
        del queue[key]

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
