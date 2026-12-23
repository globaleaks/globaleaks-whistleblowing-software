import contextlib
import os
from datetime import datetime

from nacl.encoding import Base32Encoder, Base64Encoder

from sqlalchemy import func, or_

from globaleaks import models
from globaleaks.handlers.admin.notification import db_get_notification
from globaleaks.handlers.admin.node import db_admin_serialize_node
from globaleaks.handlers.base import BaseHandler
from globaleaks.handlers.user import user_serialize_user
from globaleaks.models.config import db_get_protected_users
from globaleaks.orm import db_log, db_write_lock, transact
from globaleaks.rekeying import db_has_escrow_key, db_pq_user_key
from globaleaks.rest import requests
from globaleaks.sessions import Sessions
from globaleaks.state import State
from globaleaks.utils.crypto import generateRandomKey, GCE, sha256
from globaleaks.utils.fs import directory_traversal_check
from globaleaks.utils.utility import datetime_null


def db_generate_password_reset_token(session, user, token=None):
    """
    Transaction for issuing password reset tokens

    :param session: An ORM session
    :param user: The user for which issuing a password reset token
    :param token: The token to issue, generated if not provided
    """
    if token is None:
        token = generateRandomKey()

    if user.last_login > datetime_null():
        template = 'password_reset_validation'
    else:
        template = 'account_activation'

    user_desc = user_serialize_user(session, user, user.language)

    with contextlib.suppress(OSError):
        filepath = os.path.abspath(os.path.join(State.settings.ramdisk_path, sha256(token).decode()))
        with open(filepath, "wb") as f:
            f.write(user.id.encode())

    template_vars = {
        'type': template,
        'user': user_desc,
        'reset_token': token,
        'node': db_admin_serialize_node(session, user.tid, user.language),
        'notification': db_get_notification(session, user.tid, user.language)
    }

    State.format_and_send_mail(session, user.tid, user_desc['mail_address'], template_vars)

    return token


@transact
def generate_password_reset_token_by_user_id(session, tid, user_id):
    """
    Transaction for generating a password reset token for a user identified by a user ID

    :param session: An ORM session
    :param tid: The tenant on
    :param user_id: The user id of the user for which issue a password reset
    :return:
    """
    user = session.query(models.User).filter(models.User.tid == tid, models.User.id == user_id, models.User.enabled.is_(True)).one_or_none()
    if user is not None and user.id not in db_get_protected_users(session, tid):
        db_generate_password_reset_token(session, user)

    return {'redirect': '/login/passwordreset/requested'}


@transact
def generate_password_reset_token_by_username_or_mail(session, tid, username_or_email):
    """
    Transaction for generating a password reset token for a user identified by a username or email

    :param session: An ORM session
    :param tid: The tenant ID
    :param username_or_email: The username or the email of an user
    :return: A descriptor of the result
    """
    users = session.query(models.User).filter(
      or_(func.lower(models.User.username) == username_or_email.lower(),
          func.lower(models.User.mail_address) == username_or_email.lower()),
      models.User.enabled.is_(True),
      models.User.tid == tid
    ).distinct()

    protected_users = db_get_protected_users(session, tid)

    for user in users:
        if user.id in protected_users:
            # Silently skip protected users to avoid sending reset links and
            # to preserve the generic anti-enumeration response
            continue

        if State.RateLimit.check(b"password_resets_per_hour_per_user:" + user.id.encode(), 5, 3600) > 0:
            continue

        db_generate_password_reset_token(session, user)

    return {'redirect': '/login/passwordreset/requested'}


@transact
def validate_password_reset(session, reset_token, recovery_key, auth_code, dpop_jkt=''):
    """
    Retrieves a user given a password reset validation token

    :param session: An ORM session
    :param reset_token: A reset token
    :param auth_code: A two factor authentication code (optional)
    :param recovery_key: An encryption recovery key (optional)
    :return: A descriptor describing the result of the operation
    """
    user_id = None
    now = datetime.now()
    prv_key = ''

    try:
        filepath = os.path.abspath(os.path.join(State.settings.ramdisk_path, sha256(reset_token).decode()))
        directory_traversal_check(State.settings.ramdisk_path, filepath)
        with open(filepath) as f:
            token = f.read()
            user_id = token.split(":")[0]
    except Exception:
        return {'status': 'invalid_reset_token_provided'}

    user = session.query(models.User).filter(models.User.id == user_id,
                                             models.User.enabled.is_(True)).one_or_none()
    if user is None:
        return {'status': 'invalid_reset_token_provided'}

    # If encryption is enabled require the recovery key
    if user.crypto_prv_key:
        try:
            parts = token.split(":")
            prv_key = parts[1] if len(parts) > 1 else None

            if prv_key:
                enc_key = Base64Encoder.decode(GCE.derive_key(reset_token, user.salt).encode())
                prv_key = GCE.symmetric_decrypt_b64(enc_key, prv_key)

                # The key embedded in the token may be outdated if the user
                # key has been upgraded after the generation of the token
                if not GCE.check_public_key(prv_key, user.crypto_pub_key):
                    prv_key = ''

            if not prv_key:
                recovery_key = recovery_key.replace('-', '').upper() + '===='
                recovery_key = Base32Encoder.decode(recovery_key.encode())
                prv_key = GCE.symmetric_decrypt_b64(recovery_key, user.crypto_bkp_key)

                if not GCE.check_public_key(prv_key, user.crypto_pub_key):
                    raise ValueError
        except Exception:
            return {'status': 'require_recovery_key'}

    if user.two_factor_secret:
        try:
            State.totp_verify(user.two_factor_secret, auth_code)
        except Exception:
            # Bound brute forcing of the second factor against a compromised
            # reset token: invalidate the token after repeated failed codes so
            # that further guessing requires issuing a new reset token.
            if State.RateLimit.check(b"password_reset_failures_per_token:" + sha256(reset_token), 5, 3600) > 0:
                with contextlib.suppress(OSError):
                    os.unlink(filepath)

                return {'status': 'invalid_reset_token_provided'}

            return {'status': 'require_two_factor_authentication'}

    # The user is read again under the lock, after the derivation of the keys:
    # disabling or deleting it meanwhile revokes its sessions before its
    # commit, and the session opened here from what was read before it would
    # remain
    db_write_lock(session)

    user = session.query(models.User).filter(models.User.id == user_id,
                                             models.User.enabled.is_(True)).one_or_none()
    if user is None:
        return {'status': 'invalid_reset_token_provided'}

    # Special condition where the user is accessing for the first time via a reset
    # link on a system with no escrow keys.
    if not prv_key:
        prv_key, _ = GCE.generate_keypair(pq=db_pq_user_key(session, user.tid))

    # Require password change
    user.password_change_needed = True

    user.last_login = now

    user_session = Sessions.new(user.tid,
                                user.id,
                                user.tid,
                                user.username,
                                user.role,
                                prv_key,
                                db_has_escrow_key(session, user, prv_key),
                                sk=user.crypto_support_prv_key,
                                dpop_jkt=dpop_jkt)

    user_session.idp_id = user.idp_id

    # The session is issued for the redirect login flow: the client is sent to
    # /login?token=<id> and adopts it via /api/auth/tokenauth. Flag it as
    # presentable as an authtoken, consistently with the other redirect logins.
    user_session.properties['authtoken'] = True
    user_session.properties['reset_token'] = reset_token
    user_session.properties['password_change_needed'] = True

    db_log(session, tid=user.tid, type='login', user_id=user.id)

    # Note: the token is not invalidated intentionally;
    #       it is required to preserve validity till actuall password reset

    return {'status': 'success', 'token': user_session.id}


class PasswordResetHandler(BaseHandler):
    """Handler that implements password reset API"""
    check_roles = 'any'

    def post(self):
        request = self.validate_request(self.request.content.read(),
                                        requests.PasswordReset1Desc)

        return generate_password_reset_token_by_username_or_mail(self.request.tid,
                                                                 request['username'])

    def put(self):
        request = self.validate_request(self.request.content.read(),
                                        requests.PasswordReset2Desc)

        return validate_password_reset(request['reset_token'],
                                       request['recovery_key'],
                                       request['auth_code'],
                                       self.get_dpop_thumbprint())
