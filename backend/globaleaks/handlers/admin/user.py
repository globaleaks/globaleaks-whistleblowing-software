from nacl.encoding import Base64Encoder
from twisted.internet.defer import inlineCallbacks

from globaleaks import models
from globaleaks.handlers.admin.operation import db_check_escrow_key_kept, set_tmp_key, derive_tmp_key
from globaleaks.handlers.base import BaseHandler
from globaleaks.handlers.user import db_reconcile_statistical_key, \
                                     parse_pgp_options, \
                                     user_serialize_user
from globaleaks.handlers.user.reset_password import db_generate_password_reset_token
from globaleaks.models import fill_localized_keys
from globaleaks.models.config import db_get_protected_users
from globaleaks.orm import db_del, db_get, db_log, db_write_lock, transact, tw
from globaleaks.rekeying import db_pq_user_key
from globaleaks.rest import errors, requests
from globaleaks.sessions import Sessions
from globaleaks.state import State
from globaleaks.transactions import db_get_user
from globaleaks.utils.crypto import GCE, generateRandomKey, generateRandomPassword, sha256
from globaleaks.utils.utility import datetime_null, uuid4
from datetime import datetime


def db_create_user(session, tid, user_session, request, language):
    """
    Transaction for creating a new user

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_session: The session of the user performing the operation
    :param request: The request data
    :param language: The language of the request
    :return: The serialized descriptor of the created object
    """
    config = models.config.ConfigFactory(session, tid)

    encryption = config.get_val('encryption')

    request['tid'] = tid

    fill_localized_keys(request, models.User.localized_keys, language)

    if not request['public_name']:
        request['public_name'] = request['name']

    user = models.User(request)

    if not request['username']:
        user.username = user.id = uuid4()

    existing_user = session.query(models.User).filter(models.User.tid == user.tid, models.User.username == user.username).first()
    if existing_user:
        raise errors.DuplicateUserError

    salt = config.get_val('receipt_salt')
    user.salt = GCE.generate_salt(salt + ":" + user.username)

    user.language = request['language']

    password = request.get('password', '')
    if not password:
        password = generateRandomPassword(16)
        key = Base64Encoder.decode(GCE.derive_key(password, user.salt).encode())
    else:
        key = decode_password_key(password)

    user.hash = sha256(key)

    crypto_escrow_pub_key_tenant_1 = models.config.ConfigFactory(session, 1).get_val('crypto_escrow_pub_key')
    crypto_escrow_pub_key_tenant_n = config.get_val('crypto_escrow_pub_key')

    # The activation token and the key encrypting with it the private key of
    # the user are prepared before the write lock: the derivation of the key
    # takes seconds, during which no other transaction could write
    token = tmp_key = None
    if request.get('send_activation_link', False):
        token = generateRandomKey()
        if user_session and (encryption and crypto_escrow_pub_key_tenant_1 or crypto_escrow_pub_key_tenant_n):
            tmp_key = derive_tmp_key(token, user.salt)

    cc = ''
    if encryption and crypto_escrow_pub_key_tenant_1 or crypto_escrow_pub_key_tenant_n:
        # The kind of the key depends on the escrow keys, read under the lock
        # as the hybrid keys of the reports rely on the keys of the users
        # being created hybrid whenever they can be (see globaleaks.rekeying.db_pq_tip_key)
        db_write_lock(session)

        crypto_escrow_pub_key_tenant_1 = models.config.ConfigFactory(session, 1).get_val('crypto_escrow_pub_key')
        crypto_escrow_pub_key_tenant_n = config.get_val('crypto_escrow_pub_key')

        cc, user.crypto_pub_key = GCE.generate_keypair(pq=db_pq_user_key(session, tid))
        user.crypto_prv_key = GCE.symmetric_encrypt_b64(key, cc)
        user.crypto_bkp_key, user.crypto_rec_key = GCE.generate_recovery_key(cc)

        if crypto_escrow_pub_key_tenant_1:
            user.crypto_escrow_bkp1_key = GCE.asymmetric_encrypt_b64(crypto_escrow_pub_key_tenant_1, cc)

        if tid != 1 and crypto_escrow_pub_key_tenant_n:
            user.crypto_escrow_bkp2_key = GCE.asymmetric_encrypt_b64(crypto_escrow_pub_key_tenant_n, cc)

    session.add(user)

    session.flush()

    # After flush align date to user.creation_date
    user.password_change_date = user.creation_date

    if user_session:
        db_log(session, tid=tid, type='create_user', user_id=user_session.user_id, object_id=user.id)

    if request.get('send_activation_link', False):
        db_generate_password_reset_token(session, user, token)
        db_log(session, tid=tid, type='send_password_reset_email', user_id=user_session.user_id, object_id=user.id)

    crypto_escrow_pub_key_tenant_1 = models.config.ConfigFactory(session, 1).get_val('crypto_escrow_pub_key')
    crypto_escrow_pub_key_tenant_n = config.get_val('crypto_escrow_pub_key')

    if (encryption and crypto_escrow_pub_key_tenant_1) or crypto_escrow_pub_key_tenant_n or (encryption and request.get('password')):
        cc, user.crypto_pub_key = GCE.generate_keypair()
        user.crypto_prv_key = Base64Encoder.encode(GCE.symmetric_encrypt(key, cc))
        user.crypto_bkp_key, user.crypto_rec_key = GCE.generate_recovery_key(cc)

        if user_session:
            if token:
                set_tmp_key(session, user_session, user, token, cc)

            current_user = db_get(session, models.User, models.User.id == user_session.user_id)
            db_reconcile_statistical_key(session, tid, current_user, user_session.cc)


    if not crypto_escrow_pub_key_tenant_1 and not crypto_escrow_pub_key_tenant_n:
        return user

    if crypto_escrow_pub_key_tenant_1:
        user.crypto_escrow_bkp1_key = Base64Encoder.encode(GCE.asymmetric_encrypt(crypto_escrow_pub_key_tenant_1, cc))

    if tid != 1 and crypto_escrow_pub_key_tenant_n:
        user.crypto_escrow_bkp2_key = Base64Encoder.encode(GCE.asymmetric_encrypt(crypto_escrow_pub_key_tenant_n, cc))

    return user


def db_delete_user(session, tid, user_session, user_id):
    # The sessions of the user are revoked under the lock: a login holding
    # it gives its session before the deletion can write, and the revocation
    # done before would leave it
    db_write_lock(session)

    db_get(session, models.User, models.User.id == user_session.user_id)

    user_to_be_deleted = db_get(session, models.User, (models.User.tid == tid, models.User.id == user_id))

    if user_session.user_id == user_id:
        # Prevent users to delete themeselves
        raise errors.ForbiddenOperation
    elif user_to_be_deleted.crypto_escrow_prv_key and not user_session.ek:
        # Prevent users to delete privileged users when escrow keys could be invalidated
        raise errors.ForbiddenOperation
    elif user_to_be_deleted.id in db_get_protected_users(session, tid):
        # Prevent deletion of protected users
        raise errors.ForbiddenOperation

    db_check_escrow_key_kept(session, tid, user_session, user_to_be_deleted)

    db_del(session, models.User, (models.User.tid == tid, models.User.id == user_id))

    # Revoke the deleted user's active sessions (self-deletion is already
    # prevented above, so this never affects the operator's own session).
    Sessions.revoke(tid, user_id)

    db_log(session, tid=tid, type='delete_user', user_id=user_session.user_id, object_id=user_id)


@transact
def create_user(session, tid, user_session, request, language):
    """
    Transaction for creating a new user

    :param session: An ORM session
    :param tid: A tenant ID
    :param request: The request data
    :param language: The language of the request
    :return: The serialized descriptor of the created object
    """
    user = db_create_user(session, tid, user_session, request, language)
    return user_serialize_user(session, user, language)


def db_admin_update_user(session, tid, user_session, user_id, request, language):
    """
    Transaction for updating an existing user

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_session: The current user session
    :param user_id: The ID of the user to update
    :param request: The request data
    :param language: The language of the request
    :return: The serialized descriptor of the updated object
    """
    fill_localized_keys(request, models.User.localized_keys, language)

    # The sessions of the user are revoked under the lock: a login holding
    # it gives its session before the update can write, and the revocation
    # done before would leave it
    db_write_lock(session)

    protected_users = db_get_protected_users(session, tid)
    if user_id in protected_users and user_session.user_id not in protected_users:
        # Prevent non-protected operators from editing protected users
        raise errors.ForbiddenOperation

    user = db_get_user(session, tid, user_id)
    user.can_redact_information = request['can_redact_information']
    user.can_mask_information = request['can_mask_information']
    if request['mail_address'] != user.mail_address:
        user.change_email_token = None
        user.change_email_address = ''
        user.change_email_date = datetime_null()

    # Prevent administrators to reset password change needed status
    if user.password_change_needed:
        request['password_change_needed'] = True

    user.update(request)

    # Revoke the target user's active sessions so that the reconfiguration
    # (e.g. account disabling or role change) takes effect immediately rather
    # than after idle session expiration; never revoke the operator's own.
    if user_session.user_id != user_id:
        Sessions.revoke(tid, user_id)

    return user_serialize_user(session, user, language)


def db_get_users(session, tid, role=None, language=None):
    """
    Transaction for retrieving the list of users defined on a tenant

    :param session: An ORM session
    :param tid: A tenant ID
    :param role: The role of the users to be retriven
    :param language: The language to be used during serialization
    :return: A list of serialized descriptors of the users defined on the specified tenant
    """
    if role is None:
        users = session.query(models.User).filter(models.User.tid == tid)
    else:
        users = session.query(models.User).filter(models.User.tid == tid,
                                                  models.User.role == role)

    language = language or State.tenants[tid].cache.default_language

    return [user_serialize_user(session, user, language) for user in users]


class UsersCollection(BaseHandler):
    check_roles = 'admin'
    invalidate_cache = True
    invalidate_cache_of_tenant_only = True

    def get(self):
        """
        Return all the users.
        """
        return tw(db_get_users, self.request.tid, None, self.request.language)

    @inlineCallbacks
    def post(self):
        """
        Create a new user
        """
        request = self.validate_request(self.request.content.read(),
                                        requests.AdminUserDesc)

        user = yield create_user(self.request.tid, self.session, request, self.request.language)

        return user


class UserInstance(BaseHandler):
    check_roles = 'admin'
    invalidate_cache = True
    invalidate_cache_of_tenant_only = True

    def put(self, user_id):
        """
        Update the specified user.
        """
        request = self.validate_request(self.request.content.read(), requests.AdminUserDesc)

        return tw(db_admin_update_user,
                  self.request.tid,
                  self.session,
                  user_id,
                  request,
                  self.request.language)

    @inlineCallbacks
    def delete(self, user_id):
        """
        Delete the specified user.
        """
        yield self.check_confirmation()

        yield tw(db_delete_user, self.request.tid, self.session, user_id)
