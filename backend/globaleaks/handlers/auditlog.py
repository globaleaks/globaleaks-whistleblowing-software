"""
The audit log of the platform.

The implementation lives here once and is exported by the areas entitled to
read it: the administrator, on its own administrative area, and the auditor,
the role the analysis defines for the oversight of the platform. The handlers
below carry no role: whoever exports them declares the one it serves.
"""
import json
import os

from nacl.encoding import Base64Encoder
from nacl.exceptions import CryptoError
from sqlalchemy import or_
from sqlalchemy.sql.expression import distinct, func

from globaleaks import models
from globaleaks.handlers.base import BaseHandler
from globaleaks.models.config import ConfigFactory
from globaleaks.orm import transact
from globaleaks.state import State
from globaleaks.utils.crypto import GCE


# The key of the logs of a site encrypts the data of the entries that do not pertain to a report, the
# key of a report the data of those that do. It is held by the administrators and the auditors of the
# site and by its escrow; a site that does not encrypt keeps its logs in the clear.
LOG_KEY_ROLES = {'admin', 'auditor'}

# The entries the platform reads back by itself, with no key at hand, as the upgrades do with the
# history of the versions: they stay in the clear
CLEAR_LOG_TYPES = {'version_update'}


def db_is_log_key_holder(user):
    """
    Tell whether an account is meant to hold the key of the logs of its site

    :param user: The account
    """
    return user.profile is not None and bool(LOG_KEY_ROLES & set(user.profile.roles_list))


def db_get_log_prv_key(session, tid, user, cc):
    """
    Return the private key of the logs of a site an account reaches: through the copy it holds, or
    through the escrow of the site; None when it reaches none

    :param session: An ORM session
    :param tid: A tenant ID
    :param user: The account
    :param cc: The private key of the account
    """
    if not cc or user.tid != tid:
        return None

    try:
        if user.crypto_log_prv_key:
            return GCE.asymmetric_decrypt(cc, Base64Encoder.decode(user.crypto_log_prv_key))

        escrow_copy = ConfigFactory(session, tid).get_val('crypto_log_prv_key')
        if user.crypto_escrow_prv_key and escrow_copy:
            escrow_prv_key = GCE.asymmetric_decrypt(cc, Base64Encoder.decode(user.crypto_escrow_prv_key))
            return GCE.asymmetric_decrypt(escrow_prv_key, Base64Encoder.decode(escrow_copy))
    except (ValueError, CryptoError):
        pass

    return None


def db_get_session_log_prv_key(session, tid, user_session):
    """
    Return the private key of the logs of a site the user of a session reaches: its own, or for an
    administrator of the root site managing another site the one the escrow opens

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_session: The session
    """
    # Imported here: the operations of the administration reach back to the logs
    from globaleaks.handlers.admin.operation import db_get_session_escrow_key  # noqa: PLC0415

    user = session.query(models.User).filter(models.User.id == user_session.user_id).one_or_none()
    if user is None or not user_session.cc:
        return None

    if user.tid == tid:
        return db_get_log_prv_key(session, tid, user, user_session.cc)

    escrow_copy = ConfigFactory(session, tid).get_val('crypto_log_prv_key')
    if not user_session.ek or not escrow_copy:
        return None

    try:
        escrow_prv_key = db_get_session_escrow_key(session, user_session)
        if user_session.user_tid == 1 and tid != 1:
            escrow_prv_key = GCE.asymmetric_decrypt(escrow_prv_key, Base64Encoder.decode(ConfigFactory(session, tid).get_val('crypto_escrow_prv_key')))

        return GCE.asymmetric_decrypt(escrow_prv_key, Base64Encoder.decode(escrow_copy))
    except (ValueError, CryptoError):
        return None


def db_grant_log_key(session, tid, log_prv_key):
    """
    Give the private key of the logs to every administrator and auditor of a site holding a key and
    not this one yet, and keep its copy for the escrow of the site when the site has one

    :param session: An ORM session
    :param tid: A tenant ID
    :param log_prv_key: The private key of the logs
    """
    users = session.query(models.User) \
                   .filter(models.User.tid == tid,
                           models.User.crypto_pub_key != '',
                           models.User.crypto_log_prv_key == '')

    for user in users:
        if db_is_log_key_holder(user):
            user.crypto_log_prv_key = Base64Encoder.encode(GCE.asymmetric_encrypt(user.crypto_pub_key, log_prv_key))

    config = ConfigFactory(session, tid)
    escrow_pub_key = config.get_val('crypto_escrow_pub_key')
    if escrow_pub_key and not config.get_val('crypto_log_prv_key'):
        config.set_val('crypto_log_prv_key', Base64Encoder.encode(GCE.asymmetric_encrypt(escrow_pub_key, log_prv_key)))


def db_create_log_key(session, tid):
    """
    Give a site that encrypts the key of its logs when somebody can receive it, an administrator or
    an auditor holding a key or the escrow. The entries written in the clear so far stay as they
    are: the audit log is not rewritten (see globaleaks.orm)

    :param session: An ORM session
    :param tid: A tenant ID
    :return: The private key of the logs, None when the site gets none
    """
    config = ConfigFactory(session, tid)
    if not config.get_val('encryption') or config.get_val('crypto_log_pub_key'):
        return None

    holders = [user for user in session.query(models.User)
                                       .filter(models.User.tid == tid, models.User.crypto_pub_key != '')
               if db_is_log_key_holder(user)]

    if not holders and not config.get_val('crypto_escrow_pub_key'):
        return None

    log_prv_key, log_pub_key = GCE.generate_keypair()
    config.set_val('crypto_log_pub_key', log_pub_key)
    db_grant_log_key(session, tid, log_prv_key)

    return log_prv_key


def db_reconcile_log_key(session, tid, user, cc):
    """
    Let an account that reaches the key of the logs give it to the administrators and the auditors
    still missing it; the key of a site is born with its first holder

    :param session: An ORM session
    :param tid: A tenant ID
    :param user: The account
    :param cc: The private key of the account
    """
    if not cc or user.tid != tid or not ConfigFactory(session, tid).get_val('encryption'):
        return

    log_prv_key = db_get_log_prv_key(session, tid, user, cc)

    if log_prv_key is None:
        if db_is_log_key_holder(user) and user.crypto_pub_key:
            db_create_log_key(session, tid)

        return

    db_grant_log_key(session, tid, log_prv_key)


def db_check_log_key(session, tid):
    """
    Take the key of the logs away from the accounts that are no longer administrators or auditors;
    the key itself is never forgotten, as the entries it encrypts would become unreadable

    :param session: An ORM session
    :param tid: A tenant ID
    """
    for user in session.query(models.User) \
                       .filter(models.User.tid == tid,
                               models.User.crypto_log_prv_key != ''):
        if not db_is_log_key_holder(user):
            user.crypto_log_prv_key = ''


def db_get_log_internaltip(session, tid, entry):
    """
    Return the report an entry pertains to, if any: the one its data names, or the one its object
    is, or belongs to as a redaction

    :param session: An ORM session
    :param tid: A tenant ID
    :param entry: The entry
    """
    itip_id = entry.data.get('internaltip_id') if isinstance(entry.data, dict) else None

    if not itip_id and entry.object_id:
        itip_id = entry.object_id
        redaction = session.query(models.Redaction.internaltip_id) \
                           .filter(models.Redaction.id == entry.object_id).one_or_none()
        if redaction is not None:
            itip_id = redaction[0]

    if not itip_id:
        return None

    return session.query(models.InternalTip) \
                  .filter(models.InternalTip.id == itip_id,
                          models.InternalTip.tid == tid).one_or_none()


def db_encrypt_log_entry(session, entry):
    """
    Encrypt the data of an entry: with the key of its report when it pertains to one, with the key
    of the logs of its site otherwise; on a site that does not encrypt, or for a report without a
    key, the data stays in the clear, as an entry waiting for the key of the logs does

    :param session: An ORM session
    :param entry: The entry
    """
    if entry.data is None or entry.crypto_key or entry.type in CLEAR_LOG_TYPES:
        return

    tid = entry.tid or 1
    config = ConfigFactory(session, tid)
    if not config.get_val('encryption'):
        return

    itip = db_get_log_internaltip(session, tid, entry)
    if itip is not None:
        pub_key, crypto_key = itip.crypto_tip_pub_key, 'tip'
    else:
        pub_key, crypto_key = config.get_val('crypto_log_pub_key'), 'log'

    if not pub_key:
        return

    entry.data = Base64Encoder.encode(GCE.asymmetric_encrypt(pub_key, json.dumps(entry.data))).decode()
    entry.crypto_key = crypto_key


def db_encrypt_clear_logs(session, tid):
    """
    Encrypt the data of the entries of a site kept in the clear

    :param session: An ORM session
    :param tid: A tenant ID
    """
    for entry in session.query(models.AuditLog) \
                        .filter(models.AuditLog.tid == tid,
                                models.AuditLog.crypto_key == '',
                                models.AuditLog.data.isnot(None)):
        db_encrypt_log_entry(session, entry)


def decrypt_log_data(prv_key, data):
    """
    Return the data of an entry decrypted with a private key, None when the key does not open it

    :param prv_key: The private key
    :param data: The encrypted data
    """
    try:
        return json.loads(GCE.asymmetric_decrypt(prv_key, Base64Encoder.decode(data.encode())).decode())
    except (ValueError, CryptoError, AttributeError):
        return None


def serialize_log(log, username='', log_prv_key=None):
    """
    Serialize an entry; data encrypted with the key of the logs is shown decrypted to whoever holds
    it and hidden to the others, data encrypted with the key of a report is opened by the readers of
    the report through decrypt_report_log
    """
    data = log.data
    if log.crypto_key == 'log':
        data = decrypt_log_data(log_prv_key, data) if log_prv_key else None
    elif log.crypto_key == 'tip':
        data = None

    return {
        'date': log.date,
        'type': log.type,
        'user_id': log.user_id,
        'username': username,
        'object_id': log.object_id,
        'data': data
    }


def decrypt_report_log(user_key, tip_prv_key, logs):
    """
    Open the data of the entries of a report and reveal the fingerprints they carry of what has
    been deleted.

    :param user_key: The key of the user reading the log
    :param tip_prv_key: The copy of the key of the report held by that user
    :param logs: The entries as db_get_report_audit_log returns them
    """
    from globaleaks.handlers.whistleblower.submission import decrypt_hashes  # noqa: PLC0415

    tip_key = GCE.asymmetric_decrypt_b64(user_key, tip_prv_key) if tip_prv_key else None

    for entry in logs:
        encrypted = entry.pop('encrypted_data', None)
        if encrypted is not None:
            entry['data'] = decrypt_log_data(tip_key, encrypted) if tip_key else None

        if entry['data'] and tip_key:
            decrypt_hashes(tip_key, entry['data'])


@transact
def get_audit_log(session, tid, user_session):
    # The auditor reaches no other API: who acted is named by the entries
    # themselves, falling back on the identifier when the user is gone
    usernames = dict(session.query(models.User.id, models.User.username)
                            .filter(models.User.tid == tid))

    log_prv_key = db_get_session_log_prv_key(session, tid, user_session)

    logs = session.query(models.AuditLog) \
                  .filter(models.AuditLog.tid == tid) \
                  .order_by(models.AuditLog.date.desc())

    return [serialize_log(log, usernames.get(log.user_id, log.user_id or ''), log_prv_key) for log in logs]


def db_get_report_audit_log(session, tid, itip_id):
    """
    The audit log of a report.

    :param session: An ORM session
    :param tid: A tenant ID
    :param itip_id: The ID of the report
    :return: The serialized entries, most recent first
    """
    internalfiles = session.query(models.InternalFile.id) \
                           .filter(models.InternalFile.internaltip_id == itip_id)

    objects = [
        # An entry naming the report itself: how a deletion stays in the log once its object is gone
        models.AuditLog.object_id == itip_id,
        models.AuditLog.object_id.in_(internalfiles),
        models.AuditLog.object_id.in_(
            session.query(models.Comment.id)
                   .filter(models.Comment.internaltip_id == itip_id)),
        models.AuditLog.object_id.in_(
            session.query(models.ReceiverFile.id)
                   .filter(models.ReceiverFile.internaltip_id == itip_id)),
        # A file of the report is delivered to each recipient through a row of
        # its own, that the access to the file names
        models.AuditLog.object_id.in_(
            session.query(models.WhistleblowerFile.id)
                   .filter(models.WhistleblowerFile.internalfile_id.in_(internalfiles)))
    ]

    logs = session.query(models.AuditLog) \
                  .filter(models.AuditLog.tid == tid, or_(*objects)) \
                  .order_by(models.AuditLog.date.desc())

    ret = []
    for log in logs:
        entry = serialize_log(log)
        if log.crypto_key == 'tip':
            entry['encrypted_data'] = log.data
        ret.append(entry)

    return ret


@transact
def get_tips(session, tid):
    tips = []

    comments_by_itip = {}
    files_by_itip = {}
    receiver_count_by_itip = {}

    # Fetch comments count
    for itip_id, count in session.query(models.InternalTip.id,
                                        func.count(distinct(models.Comment.id))) \
                                 .filter(models.Comment.internaltip_id == models.InternalTip.id,
                                         models.InternalTip.tid == tid) \
                                 .group_by(models.InternalTip.id):
        comments_by_itip[itip_id] = count

    # Fetch files count
    for itip_id, count in session.query(models.InternalTip.id,
                                        func.count(distinct(models.InternalFile.id))) \
                                 .filter(models.InternalFile.internaltip_id == models.InternalTip.id,
                                         models.InternalTip.tid == tid) \
                                 .group_by(models.InternalTip.id):
        files_by_itip[itip_id] = count

    # Fetch number of receivers who has access to each itip
    for itip_id, count in session.query(models.ReceiverTip.internaltip_id,
                                        func.count(models.ReceiverTip.id)) \
                                 .filter(models.ReceiverTip.internaltip_id == models.InternalTip.id,
                                         models.InternalTip.tid == tid) \
                                 .group_by(models.ReceiverTip.internaltip_id):
        receiver_count_by_itip[itip_id] = count

    for itip in session.query(models.InternalTip).filter(models.InternalTip.tid == tid).order_by(models.InternalTip.progressive.desc()):
        tips.append({
            'id': itip.id,
            'progressive': itip.progressive,
            'creation_date': itip.creation_date,
            'last_update': itip.update_date,
            'expiration_date': itip.expiration_date,
            'context_id': itip.context_id,
            'status': itip.status,
            'substatus': itip.substatus,
            'tor': itip.tor,
            'comments': comments_by_itip.get(itip.id, 0),
            'files': files_by_itip.get(itip.id, 0),
            'receiver_count': receiver_count_by_itip.get(itip.id, 0),
            'last_access': itip.last_access
        })

    return tips


class TipsCollectionHandler(BaseHandler):
    """
    This Handler returns the list of the tips
    """

    def get(self):
        return get_tips(self.request.tid)


class JobsTimingHandler(BaseHandler):
    """
    This handler return the timing for the latest scheduler execution
    """

    def get(self):
        response = []

        # The jobs are the ones of the whole instance: their timings are
        # served on the root tenant only. The other tenants get none in
        # place of a refusal, as their administrators load them as well
        if self.request.tid != 1:
            return response

        for job in State.jobs:
            response.append({
                'name': job.name,
                'timings': job.last_executions
            })

        return response


class AuditLogHandler(BaseHandler):
    """
    Handler providing the audit log of the tenant
    """

    def get(self):
        return get_audit_log(self.request.tid, self.session)


class AccessLogHandler(BaseHandler):
    """
    Handler that provide access to the access.log file
    """
    root_tenant_only = True

    def get(self):
        path = os.path.abspath(os.path.join(self.state.settings.working_path, 'log/access.log'))
        return self.write_file_as_download('access.log', path)


class DebugLogHandler(BaseHandler):
    """
    Handler that provide access to the globaleaks.log file
    """
    root_tenant_only = True

    def get(self):
        path = os.path.abspath(os.path.join(self.state.settings.working_path, 'log/globaleaks.log'))
        return self.write_file_as_download('globaleaks.log', path)


def serialize_user_audit(user):
    """
    Serialize the audit view of a user: the traits relevant to the oversight
    """
    return {
        'id': user.id,
        'username': user.username,
        'role': user.role,
        'name': user.name,
        'two_factor': bool(user.two_factor_secret),
        'creation_date': user.creation_date,
        'last_login': user.last_login
    }


@transact
def get_users_audit(session, tid):
    return [serialize_user_audit(user)
            for user in session.query(models.User).filter(models.User.tid == tid)]


class UsersAuditHandler(BaseHandler):
    """
    Handler providing the audit view of the users of the tenant
    """

    def get(self):
        return get_users_audit(self.request.tid)
