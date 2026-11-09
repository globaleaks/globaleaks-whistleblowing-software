# Handlers dealing with user operations
import os
from nacl.encoding import Base32Encoder, Base64Encoder
from twisted.internet.defer import inlineCallbacks
from twisted.internet.threads import deferToThread

from globaleaks import models
from globaleaks.handlers.operation import OperationHandler
from globaleaks.handlers.user import db_check_statistical_key, db_reconcile_statistical_key
from globaleaks.orm import db_log, transact
from globaleaks.rest import errors
from globaleaks.sessions import Sessions
from globaleaks.state import State
from globaleaks.transactions import db_escrow_key, db_get_user
from globaleaks.utils.crypto import GCE, sha256
from globaleaks.utils.fs import directory_traversal_check, srm
from globaleaks.utils.utility import datetime_now, shield


def decode_password_key(password):
    """
    Decode the key that the client derives from a password, refusing what is
    not one: without encryption nothing else would refuse it, and an empty
    key, saved, would not let the user login anymore

    :return: The 32 bytes of the key
    """
    try:
        # bytes as derived by the server on the activation of a site (see signup)
        key = Base64Encoder.decode(password if isinstance(password, bytes) else password.encode())
    except Exception:
        raise errors.InputValidationError

    if len(key) != 32:
        raise errors.InputValidationError

    return key


@transact
def change_password(session, tid, user_session, new_password, current_password):
    """
    :return: The private key of the user, upgraded if needed: the caller
             stores it in the session once the transaction is committed
    """
    key = decode_password_key(new_password)

    if current_password:
        decode_password_key(current_password)

    # The key of the session is verified against the stored keys
    db_write_lock(session)

    user = db_get_user(session, tid, user_session.user_id)

    config = models.config.ConfigFactory(session, tid)

    # A voluntary password change must prove knowledge of the current
    # credential; the forced and reset flows (flagged on the session) are
    # exempt, as the user does not know the current password.
    forced = user_session.properties.get('reset_token') or \
             user_session.properties.get('password_change_needed')

    if not forced and sha256(Base64Encoder.decode(current_password.encode())).decode() != user.hash:
        raise errors.InvalidAuthentication

    hash = sha256(key).decode()

    # Check that the new password is different form the current password
    if user.hash == hash:
        raise errors.PasswordReuseError

    user.hash = hash
    user.password_change_date = datetime_now()
    user.password_change_needed = False

    cc = user_session.cc
    # A user may have a key also on a tenant without encryption (e.g. having the
    # escrow enabled): left encrypted with the previous password, it would not
    # be readable anymore and no login would be possible
    if user.crypto_pub_key or config.get_val('encryption') or config.get_val('crypto_support_pub_key'):
        # Upgrade legacy keys (e.g. a key recovered via a password reset)
        cc = db_rekey_user(session, tid, user, cc)

        if not user.crypto_pub_key:
            # The first password change triggers the generation
            # of the user encryption private key and its backup.
            #
            # The key of the session, generated at the login, may precede
            # the upgrade of the escrow keys: the key of a user is created
            # hybrid whenever it can be, as the hybrid keys of the reports
            # rely on it (see globaleaks.rekeying.db_pq_tip_key)
            if db_pq_user_key(session, tid) and not GCE.is_pq_key(cc):
                cc = GCE.upgrade_private_key(cc)

            user.crypto_pub_key = GCE.get_public_key(cc)
            user.crypto_bkp_key, user.crypto_rec_key = GCE.generate_recovery_key(cc)
            user.crypto_support_prv_key = ''

        if not GCE.check_public_key(cc, user.crypto_pub_key):
            raise ValueError("The key of the session does not match the key of the user")

        user.crypto_prv_key = GCE.symmetric_encrypt_b64(key, cc)

        db_escrow_key(session, tid, user, cc)

        db_reconcile_statistical_key(session, tid, user, cc)
        db_check_statistical_key(session, tid)

    reset_token = user_session.properties.get('reset_token')
    if reset_token:
        filepath = os.path.abspath(os.path.join(State.settings.ramdisk_path, sha256(reset_token).decode()))
        directory_traversal_check(State.settings.ramdisk_path, filepath)
        srm(filepath)
        del user_session.properties['reset_token']

    # Once the forced/reset change is performed the session is no longer exempt
    # from confirmation: a subsequent voluntary change must prove the credential.
    user_session.properties.pop('password_change_needed', None)

    db_log(session, tid=tid, type='change_password', user_id=user.id, object_id=user.id)

    return cc


@transact
def get_users_names(session, tid):
    ret = {}

    for user_id, user_name in session.query(models.User.id, models.User.name) \
                                     .filter(models.User.tid == tid):
        ret[user_id] = user_name

    return ret


@transact
def get_recovery_key(session, tid, user_id, user_cc):
    """
    Transaction to get a user recovery key

    :param session: An ORM session
    :param tid: The tenant ID
    :param user_id: The user ID
    :param user_cc: The user key
    :return: The recovery key encoded base32
    """
    user = db_get_user(session, tid, user_id)

    if not user.crypto_rec_key:
        return ''

    user.clicked_recovery_key = True

    db_log(session, tid=tid, type='access_recovery_key', user_id=user.id)

    return Base32Encoder.encode(GCE.asymmetric_decrypt_b64(user_cc, user.crypto_rec_key)).replace(b'=', b'')


@transact
def change_recovery_key(session, tid, user_id, user_cc):
    """
    Transaction replacing the recovery key of a user with a new one: the
    previous one, possibly exposed, does not restore the key anymore

    :param session: An ORM session
    :param tid: The tenant ID
    :param user_id: The user ID
    :param user_cc: The user key
    :return: The new recovery key encoded base32
    """
    db_write_lock(session)

    user = db_get_user(session, tid, user_id)

    # The new recovery key restores the current key of the user
    if not user.crypto_rec_key or not GCE.check_public_key(user_cc, user.crypto_pub_key):
        raise errors.ForbiddenOperation

    user.crypto_bkp_key, user.crypto_rec_key = GCE.generate_recovery_key(user_cc)
    user.clicked_recovery_key = True

    db_log(session, tid=tid, type='change_recovery_key', user_id=user.id)

    return Base32Encoder.encode(GCE.asymmetric_decrypt_b64(user_cc, user.crypto_rec_key)).replace(b'=', b'')


@transact
def enable_2fa(session, tid, user_id, obj_id, secret, token):
    """
    Transact for the first step of 2fa enrollment (completion)

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: A user ID
    :param obj_id: A user ID
    :param secret: A two factor secret
    :param token: The current two factor token
    """
    user = db_get_user(session, tid, obj_id)

    if user.two_factor_secret:
        raise errors.ForbiddenOperation

    try:
        State.totp_verify(secret, token)
    except Exception:
        raise errors.InvalidTwoFactorAuthCode

    user.two_factor_secret = secret

    db_log(session, tid=tid, type='enable_2fa', user_id=user_id, object_id=obj_id)


@transact
def disable_2fa(session, tid, user_id, obj_id):
    """
    Transaction for disabling the two factor authentication

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: A user ID
    :param obj_id: A user ID
    """
    user = db_get_user(session, tid, obj_id)

    if obj_id in models.config.db_get_protected_users(session, tid):
        # Prevent disabling two factor authentication of protected users
        raise errors.ForbiddenOperation

    user.two_factor_secret = ''  # nosec B105

    db_log(session, tid=tid, type='disable_2fa', user_id=user_id, object_id=obj_id)


@transact
def reset_idp_binding(session, tid, user_id, obj_id):
    """
    Transaction for resetting the identity bound to a user

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: A user ID
    :param obj_id: A user ID
    """
    user = db_get_user(session, tid, obj_id)

    user.idp_id = ''

    db_log(session, tid=tid, type='reset_idp_binding', user_id=user_id, object_id=obj_id)


@transact
def accepted_privacy_policy(session, tid, user_id):
    """
    Transaction for disabling the two factor authentication

    :param session:
    :param tid:
    :param user_id:
    """
    user = db_get_user(session, tid, user_id)
    user.accepted_privacy_policy = datetime_now()


class UserOperationHandler(OperationHandler):
    check_roles = 'user'

    require_confirmation = [
        'disable_2fa',
        'get_recovery_key'
    ]

    require_password_confirmation = [
        'change_recovery_key'
    ]

    @inlineCallbacks
    def change_password(self, req_args, *args, **kwargs):
        new_password = req_args.get('new_password')
        current_password = req_args.get('current_password', '')

        if not isinstance(new_password, str) or not isinstance(current_password, str):
            raise errors.InputValidationError

        session = self.session
        session_id_cleartext = self.session_id_cleartext

        def update_key(cc):
            if cc == session.cc:
                return

            # The user key has been upgraded
            session.cc = cc

            # A session presented through a token, without its id in clear,
            # cannot store the upgraded key: it is closed
            if not session_id_cleartext or not Sessions.update_cc(session_id_cleartext, cc):
                del Sessions[session.id]

            return enqueue_user(session.user_tid, session.user_id, cc, escrow=bool(session.ek))

        def consume(cc):
            # The reset link and the exemption of the session are consumed only
            # once the change is committed: a transaction that fails, or that is
            # run again, would otherwise leave the user without the new password
            # and without the means to set it
            reset_token = session.properties.pop('reset_token', None)

            # Once the forced/reset change is performed the session is no longer exempt
            # from confirmation: a subsequent voluntary change must prove the credential.
            session.properties.pop('password_change_needed', None)

            if not reset_token:
                return update_key(cc)

            filepath = os.path.abspath(os.path.join(State.settings.ramdisk_path, sha256(reset_token).decode()))
            directory_traversal_check(State.settings.ramdisk_path, filepath)
            return deferToThread(srm, filepath).addCallback(lambda _: update_key(cc))

        # They are consumed, and the key of the session updated, also when the
        # client disconnects while the change is being committed, that cancels
        # the handler and not the transaction
        #
        # A wrong current password is counted with the wrong confirmations, also
        # when the client disconnects: the change, if the password is right, is
        # committed anyway. A right one does not restore the budget: refused as
        # the new password it changes nothing, and would let who knows it try
        # the codes of the two factor authentication without a limit
        yield shield(self.verify_within_budget(
            lambda: change_password(session.user_tid,
                                    session,
                                    new_password,
                                    current_password).addCallback(consume)))

    def get_users_names(self, req_args, *args, **kwargs):
        return get_users_names(self.session.user_tid)

    def get_recovery_key(self, req_args, *args, **kwargs):
        return get_recovery_key(self.session.user_tid,
                                self.session.user_id,
                                self.session.cc)

    def change_recovery_key(self, req_args, *args, **kwargs):
        return change_recovery_key(self.session.user_tid,
                                   self.session.user_id,
                                   self.session.cc)

    def enable_2fa(self, req_args, *args, **kwargs):
        d = enable_2fa(self.session.user_tid,
                       self.session.user_id,
                       self.session.user_id,
                       req_args['secret'],
                       req_args['token'])

        def clear_require_two_factor(_):
            self.session.properties.pop('require_two_factor', None)

        d.addCallback(clear_require_two_factor)
        return d

    def disable_2fa(self, req_args, *args, **kwargs):
        return disable_2fa(self.session.user_tid,
                           self.session.user_id,
                           self.session.user_id)

    def accepted_privacy_policy(self, req_args, *args, **kwargs):
        return accepted_privacy_policy(self.session.user_tid,
                                       self.session.user_id)

    def operation_descriptors(self):
        if self.session.properties.get('reset_token') or \
           self.session.properties.get('password_change_needed'):
            # A session pending a forced/reset password change may only change the password
            return {'change_password': UserOperationHandler.change_password}

        if self.session.properties.get('require_two_factor'):
            # A session pending mandatory two-factor enrollment may only enable 2fa
            return {'enable_2fa': UserOperationHandler.enable_2fa}

        return {
            'change_password': UserOperationHandler.change_password,
            'get_users_names': UserOperationHandler.get_users_names,
            'get_recovery_key': UserOperationHandler.get_recovery_key,
            'change_recovery_key': UserOperationHandler.change_recovery_key,
            'enable_2fa': UserOperationHandler.enable_2fa,
            'disable_2fa': UserOperationHandler.disable_2fa,
            'accepted_privacy_policy': UserOperationHandler.accepted_privacy_policy
        }
