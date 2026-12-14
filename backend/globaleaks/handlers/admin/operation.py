import contextlib
import os
from nacl.encoding import Base64Encoder
from nacl.exceptions import CryptoError
from twisted.internet.defer import inlineCallbacks

from globaleaks import models
from globaleaks.handlers.admin.node import db_admin_serialize_node
from globaleaks.handlers.admin.notification import db_get_notification
from globaleaks.handlers.analyst import set_default_statistical_template
from globaleaks.handlers.operation import OperationHandler
from globaleaks.handlers.user.reset_password import db_generate_password_reset_token
from globaleaks.handlers.user import get_user
from globaleaks.handlers.user.keys import db_check_site_keys, db_create_site_keys, db_share_site_keys
from globaleaks.handlers.user.operation import decode_password_key, disable_2fa, reset_idp_binding
from globaleaks.models import Config, ConfigL10N, InternalTip, User
from globaleaks.models.config import configurable_keys, db_get_protected_users, db_get_customizable_keys, db_get_profile_children, db_reset_key, db_set_config_variable, get_default, protected_keys, unlockable_keys, ConfigDescriptor, ConfigFactory, ConfigL10NFactory, DEFAULT_PROFILE_ID
from globaleaks.orm import allow_key_change, db_del, db_get, db_log, db_write_lock, transact, tw
from globaleaks.rekeying import db_pq_escrow_key
from globaleaks.rest import errors
from globaleaks.sessions import Sessions
from globaleaks.state import State
from globaleaks.transactions import db_get_user
from globaleaks.utils.crypto import GCE, sha256
from globaleaks.utils.onion import generate_onion_service_v3
from globaleaks.utils.templating import Templating
from globaleaks.utils.utility import datetime_now


@transact
def enable_encryption(session, tid, user_id):
    # As served to the administrator (see db_admin_serialize_node): on a
    # secondary tenant the encryption is possible only with the one of the root tenant
    if tid != 1 and not ConfigFactory(session, 1).get_val('encryption'):
        raise errors.ForbiddenOperation

    ConfigFactory(session, tid).set_val('encryption', True)

    # The keys of the site are born now if somebody can receive them, otherwise with their first holder
    db_create_site_keys(session, tid)

    db_log(session, tid=tid, type='enable_encryption', user_id=user_id)


@transact
def check_hostname(session, tid, hostname):
    """
    Ensure the hostname does not collide across tenants or include an origin that it shouldn't.

    A hostname matching another tenant's hostname or subdomain is rejected.

    :param session: An ORM session
    :param tid: A tenant id
    :param hostname: The hostname to be evaluated
    """
    forbidden_endings = ('onion', 'localhost')

    existing_hostnames = {h.value for h in session.query(Config)
                                                  .filter(Config.tid != tid,
                                                          Config.var_name == 'hostname')}

    existing_subdomains = {s.value for s in session.query(Config)
                                                   .filter(Config.tid != tid,
                                                           Config.var_name == 'subdomain')}

    existing_subdomains.discard('')

    if hostname and (hostname.endswith(forbidden_endings) or
                     hostname in existing_hostnames or
                     hostname.split('.')[0] in existing_subdomains):
        raise errors.InputValidationError('Hostname contains a forbidden origin or is already reserved')


@transact
def set_onion_service_info(session, tid, hostname, key):
    node = ConfigFactory(session, tid)
    node.set_val('onionservice', hostname)
    node.set_val('tor_onion_key', key)


@transact
def reset_submissions(session, tid, user_id):
    """
    Transaction to reset the submissions of the specified tenant

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: The id of the user resetting submissions
    """
    session.query(Config).filter(Config.tid == tid, Config.var_name == 'counter_submissions').update({'value': 0})

    db_del(session, InternalTip, InternalTip.tid == tid)

    db_log(session, tid=tid, type='reset_reports', user_id=user_id)


def db_get_session_escrow_key(session, user_session):
    """
    Load and decrypt the operator's escrow private key on demand.

    The session only records whether the operator has escrow access (ek); the
    key itself is reloaded from the operator's record and decrypted with the
    session crypto key when actually needed.
    """
    operator = db_get(session, models.User,
                      (models.User.id == user_session.user_id,
                       models.User.tid == user_session.user_tid))

    return GCE.asymmetric_decrypt_b64(user_session.cc, operator.crypto_escrow_prv_key)


def db_check_escrow_backup(user, user_cc):
    """
    Verify the key of a user read from an escrow backup against the public key of the user
    """
    if not GCE.check_public_key(user_cc, user.crypto_pub_key):
        raise ValueError("The escrow backup does not match the key of the user")


def db_get_tenant_escrow_key(session, tid, user_session):
    """
    Return the escrow key of a tenant held by the operator, verified against
    the escrow public key of the tenant
    """
    crypto_escrow_prv_key = db_get_session_escrow_key(session, user_session)

    if user_session.user_tid == 1 and tid != 1:
        crypto_escrow_prv_key = GCE.asymmetric_decrypt_b64(crypto_escrow_prv_key, ConfigFactory(session, tid).get_val('crypto_escrow_prv_key'))

    if not GCE.check_public_key(crypto_escrow_prv_key, ConfigFactory(session, tid).get_val('crypto_escrow_pub_key')):
        raise ValueError("The escrow key does not match its public key")

    return crypto_escrow_prv_key


def db_check_session_escrow_key(session, tid, user_session):
    """
    Verify that the operator still holds the escrow key of the tenant: the
    flag of the session is set at login and is not updated when the escrow
    key is later revoked to the operator, that otherwise could still revoke
    it to the last of its holders. To be called under the write lock.
    """
    if not user_session.ek:
        raise errors.ForbiddenOperation

    try:
        db_get_tenant_escrow_key(session, tid, user_session)
    except Exception:
        raise errors.ForbiddenOperation


@transact
def reset_backups(session, tid, user_id):
    """
    Transaction to reset the backup configuration of the specified tenant

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: The id of the user resetting the backups
    """
    config = ConfigFactory(session, tid)
    for var_name in ('backup_enabled', 'backup_time', 'backup_period', 'backup_retention'):
        config.set_val(var_name, get_default(ConfigDescriptor[var_name].default))

    db_log(session, tid=tid, type='reset_backups', user_id=user_id)


def db_get_tenants_with_escrow(session):
    """
    Return the secondary tenants having the escrow enabled
    """
    return [tid for tid, in session.query(models.Tenant.id).filter(models.Tenant.id != 1)
            if ConfigFactory(session, tid).get_val('crypto_escrow_pub_key')]


@transact
def toggle_escrow(session, tid, user_session):
    # Serialized with the logins, that may upgrade the key of the operator
    db_write_lock(session)

    root_config = ConfigFactory(session, 1)

    config = ConfigFactory(session, tid)
    escrow = config.get_val('crypto_escrow_pub_key') != ''

    if not escrow:
        crypto_escrow_prv_key, crypto_escrow_pub_key = GCE.generate_keypair(pq=db_pq_escrow_key(session, tid))
        user = db_get(session, models.User, models.User.id == user_session.user_id)

        # The escrow key of a secondary tenant is held also by the escrow key
        # of the root tenant: enabled without it, the escrow key would be held
        # only by the users of the tenant, and by none when enabled by an
        # operator of another tenant
        if tid != 1 and not root_config.get_val('crypto_escrow_pub_key'):
            raise errors.ForbiddenOperation

        # The escrow backup is written with the key of the session, that may
        # precede an upgrade of the key of the user (e.g. performed by another
        # session of the user)
        if not GCE.check_public_key(user_session.cc, user.crypto_pub_key):
            raise errors.ForbiddenOperation

        config.set_val('crypto_escrow_pub_key', crypto_escrow_pub_key)

        if user.tid == tid:
            user.crypto_escrow_prv_key = GCE.asymmetric_encrypt_b64(user.crypto_pub_key, crypto_escrow_prv_key)
            user_session.ek = True

        crypto_escrow_bkp_key = GCE.asymmetric_encrypt_b64(crypto_escrow_pub_key, user_session.cc)

        if tid == 1:
            user.crypto_escrow_bkp1_key = crypto_escrow_bkp_key
            session.query(models.User).filter(models.User.id != user_session.user_id).update({models.User.password_change_needed: True}, synchronize_session=False)
        else:
            # Only for the users of the tenant: the key of an operator of the
            # root tenant would be given to the holders of this escrow key
            if user.tid == tid:
                user.crypto_escrow_bkp2_key = crypto_escrow_bkp_key

            config.set_val('crypto_escrow_prv_key', GCE.asymmetric_encrypt_b64(root_config.get_val('crypto_escrow_pub_key'), crypto_escrow_prv_key))

            session.query(models.User).filter(models.User.tid == tid, models.User.id != user_session.user_id).update({models.User.password_change_needed: True}, synchronize_session=False)

        # The escrow receives the keys of the site: those the operator reaches, or new ones
        if user.tid == tid:
            db_share_site_keys(session, tid, user, user_session.cc)

        db_create_site_keys(session, tid)

    else:
        # Only an operator holding the escrow key (see rekeying.db_has_escrow_key) may disable it
        if not user_session.ek:
            raise errors.ForbiddenOperation

        # Only protected users may dismantle key escrow. When protected users
        # exist, a non-protected operator must not be able to disable escrow
        # and thus invalidate the privileged key recovery capability.
        protected_users = db_get_protected_users(session, tid)
        if protected_users and user_session.user_id not in protected_users:
            raise errors.ForbiddenOperation

        # Only an operator holding the escrow key may disable it
        db_check_session_escrow_key(session, tid, user_session)

        if tid == 1:
            # The escrow key of the root tenant holds the escrow keys of the
            # other tenants: it is disabled only after theirs
            if db_get_tenants_with_escrow(session):
                raise errors.ForbiddenOperation

        # The copies of the keys of the accounts and of the reports go with the escrow key
        for model in (models.User, models.InternalTip):
            if tid == 1:
                session.query(model).update({'crypto_escrow_bkp1_key': ''}, synchronize_session=False)
            else:
                session.query(model).filter(model.tid == tid).update({'crypto_escrow_bkp2_key': ''}, synchronize_session=False)

        session.query(models.User).filter(models.User.tid == tid).update({'crypto_escrow_prv_key': ''}, synchronize_session=False)

        with allow_key_change(session):
            config.set_val('crypto_escrow_pub_key', '')
            config.set_val('crypto_escrow_prv_key', '')

        config.set_val('crypto_stat_prv_key', '')
        config.set_val('crypto_log_prv_key', '')

        # Without the escrow copy the statistical key is reached by the analysts alone, if any
        db_check_site_keys(session, tid)

    db_log(session, tid=tid, type='toggle_escrow', user_id=user_session.user_id)


@transact
def toggle_user_escrow(session, tid, user_session, user_id):
    """
    Transaction to toggle key escrow access for user an user given its id

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_session: The current user session
    :param user_id: The user for which togling the key escrow access
    """
    db_write_lock(session)

    if user_session.user_id == user_id:
        raise errors.InputValidationError('Auto revokation of keys prevented for security reasons')

    db_check_session_escrow_key(session, tid, user_session)

    user = db_get_user(session, tid, user_id)
    if not user.crypto_pub_key:
        return

    if not user.crypto_escrow_prv_key:
        crypto_escrow_prv_key = db_get_session_escrow_key(session, user_session)

        if user_session.user_tid == 1 and tid != 1:
            # The escrow key of the tenant is not held by the root tenant
            # (e.g. enabled by its own operators before the one of the root)
            tenant_escrow_prv_key = ConfigFactory(session, tid).get_val('crypto_escrow_prv_key')
            if not tenant_escrow_prv_key:
                raise errors.ForbiddenOperation

            crypto_escrow_prv_key = GCE.asymmetric_decrypt_b64(crypto_escrow_prv_key, tenant_escrow_prv_key)

        if not GCE.check_public_key(crypto_escrow_prv_key, ConfigFactory(session, tid).get_val('crypto_escrow_pub_key')):
            raise ValueError("The escrow key does not match its public key")

        user.crypto_escrow_prv_key = GCE.asymmetric_encrypt_b64(user.crypto_pub_key, crypto_escrow_prv_key)
    else:
        # Only protected users may revoke key escrow access. When protected
        # users exist, a non-protected operator must not be able to revoke
        # escrow keys and thus invalidate the privileged key recovery capability.
        protected_users = db_get_protected_users(session, tid)
        if protected_users and user_session.user_id not in protected_users:
            raise errors.ForbiddenOperation

        db_check_escrow_key_kept(session, tid, user_session, user)

        user.crypto_escrow_prv_key = ''

    db_log(session, tid=tid, type='toggle_user_escrow', user_id=user_session.user_id, object_id=user_id)


@transact
def enable_user_permission_file_upload(session, tid, user_session):
    """
    Transaction to enable file upload permission for the current user session

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_session: The current user session
    """
    user_session.permissions['can_upload_files'] = True


@transact
def disable_user_permission_file_upload(session, tid, user_session):
    """
    Transaction to disable file upload permission for the current user session

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_session: The current user session
    """
    user_session.permissions['can_upload_files'] = False


def db_reset_smtp_settings(session, tid):
    config = ConfigFactory(session, tid)
    config.set_val('smtp_server', 'mail.globaleaks.org')
    config.set_val('smtp_port', 587)
    config.set_val('smtp_username', 'globaleaks')
    config.set_val('smtp_password', 'globaleaks')
    config.set_val('smtp_source_email', 'notifications@globaleaks.org')
    config.set_val('smtp_security', 'TLS')
    config.set_val('smtp_authentication', True)


@transact
def reset_templates(session, tid, user_id):
    ConfigL10NFactory(session, tid).reset('notification')
    db_log(session, tid=tid, type='reset_templates', user_id=user_id)


@transact
def set_key_customizable(session, tid, user_id, var_name, customizable):
    """
    Leave to the sites naming a profile a variable they may customize, or take it back

    A site holds what its profile hands it: the profile names here the few variables it does not
    hold on their behalf, among the ones the application allows to be left free at all.

    Taking a variable back takes it back whole: the value a site configured while it was free is
    dropped, and the site reads again the one the profile hands. Kept aside, it would stay in force
    on a site that may no longer change it, or come back unseen the day the variable is left free
    again.

    :param session: An ORM session
    :param tid: The tenant ID of the profile
    :param user_id: The id of the user deciding it
    :param var_name: The name of the variable
    :param customizable: Whether the sites naming the profile may customize it
    """
    # Only a profile hands variables to other sites, and so only a profile withholds them. The
    # default profile is not one of them: what a site inherits from it, it may write.
    if tid <= DEFAULT_PROFILE_ID:
        raise errors.ForbiddenOperation

    if var_name not in unlockable_keys:
        raise errors.InputValidationError

    keys = set(db_get_customizable_keys(session, tid))

    if customizable:
        keys.add(var_name)
    else:
        keys.discard(var_name)

    db_set_config_variable(session, tid, 'customizable_keys', sorted(keys))

    db_log(session, tid=tid, type='unlock_key' if customizable else 'lock_key', user_id=user_id)

    if customizable:
        return

    children = db_get_profile_children(session, tid)

    holders = {t for t, in session.query(Config.tid).filter(Config.tid.in_(children),
                                                            Config.var_name == var_name)}
    holders.update(t for t, in session.query(ConfigL10N.tid).filter(ConfigL10N.tid.in_(children),
                                                                    ConfigL10N.var_name == var_name))

    for child in sorted(holders):
        db_reset_key(session, child, var_name)
        db_log(session, tid=child, type='reset_key', user_id=user_id)


@transact
def reset_key(session, tid, user_id, var_name):
    """
    Give up the value the tenant holds of its own for a variable

    What the profile hands reaches the tenant again, and follows it from then on. A variable the
    tenant owns in any case is refused: there is no other value for it to go back to.

    :param session: An ORM session
    :param tid: The tenant ID
    :param user_id: The id of the user asking for it
    :param var_name: The name of the variable
    """
    if var_name in protected_keys or var_name not in configurable_keys:
        raise errors.InputValidationError

    db_reset_key(session, tid, var_name)

    db_log(session, tid=tid, type='reset_key', user_id=user_id)


def db_get_user_escrow_cc(session, user_session, user):
    """
    Return the key of the user recovered with the escrow key of the operator

    Refused, instead of failing, where the key cannot be recovered: e.g. no
    escrow backup yet, written at the next login of the user, or a session
    opened before the key of the operator was upgraded
    """
    try:
        crypto_escrow_prv_key = db_get_session_escrow_key(session, user_session)

        if user_session.user_tid == 1:
            user_cc = GCE.asymmetric_decrypt_b64(crypto_escrow_prv_key, user.crypto_escrow_bkp1_key)
        else:
            user_cc = GCE.asymmetric_decrypt_b64(crypto_escrow_prv_key, user.crypto_escrow_bkp2_key)

        db_check_escrow_backup(user, user_cc)
    except (CryptoError, ValueError):
        raise errors.ForbiddenOperation

    return user_cc


def db_set_user_password(session, tid, user_session, user_id, key):
    user = db_get_user(session, tid, user_id)

    if user.id in db_get_protected_users(session, tid):
        # Prevent password reset of protected users
        raise errors.ForbiddenOperation

    # The user may have a key also with the encryption disabled: changed without recovering it, the key would be lost
    if user.crypto_pub_key and not user_session.ek:
        raise errors.ForbiddenOperation

    key = decode_password_key(key)

    if user.crypto_pub_key and user_session.ek:
        user_cc = db_get_user_escrow_cc(session, user_session, user)

        user.crypto_prv_key = GCE.symmetric_encrypt_b64(key, user_cc)

    user.hash = sha256(key)
    user.password_change_date = datetime_now()
    user.password_change_needed = True

    # Drop the target user's active sessions: a credential change must not leave
    # previously authenticated sessions usable; never revoke the operator's own.
    if user_session.user_id != user_id:
        Sessions.revoke(tid, user_id)

    db_log(session, tid=tid, type='change_password', user_id=user_session.user_id, object_id=user_id)


@transact
def set_user_password(session, tid, user_session, user_id, password):
  db_write_lock(session)

  return db_set_user_password(session, tid, user_session, user_id, password)


def derive_tmp_key(token, salt):
    """
    Derive from a password reset token the key encrypting the private key
    stored with it: the derivation takes seconds
    """
    return Base64Encoder.decode(GCE.derive_key(token, salt).encode())


def set_tmp_key(session, user_session, user, token, user_cc='', key=None):
    """
    :param key: The key derived from the token (see derive_tmp_key), derived if not provided
    """
    if not user_cc:
        user_cc = db_get_user_escrow_cc(session, user_session, user)

    if key is None:
        key = derive_tmp_key(token, user.salt)

    key = GCE.symmetric_encrypt_b64(key, user_cc).encode()

    with contextlib.suppress(OSError):
        filepath = os.path.abspath(os.path.join(State.settings.ramdisk_path, sha256(token).decode()))
        with open(filepath, "ab") as f:
            f.write(b":")
            f.write(key)


def db_admin_generate_password_reset_token(session, tid, user_session, user_id, user_cc=''):
    user = session.query(User).filter(User.tid == tid, User.id == user_id).one_or_none()
    if user is None:
        return

    if user.id in db_get_protected_users(session, tid):
        # Prevent sending password reset links via mail to protected users
        raise errors.ForbiddenOperation

    token = db_generate_password_reset_token(session, user)

    # Without the escrow key no temporary key is set: the user resets the
    # password with the recovery key
    if user.crypto_pub_key and (user_cc or user_session.ek):
        set_tmp_key(session, user_session, user, token, user_cc)


@transact
def send_password_reset_token(session, tid, user_session, user_id, user_cc=''):
    db_admin_generate_password_reset_token(session, tid, user_session, user_id, user_cc)

    db_log(session, tid=tid, type='send_password_reset_email', user_id=user_session.user_id, object_id=user_id)


class AdminOperationHandler(OperationHandler):
    """
    This interface exposes the enable to configure and verify the platform hostname
    """
    check_roles = 'admin'
    invalidate_cache = True

    # Each operation is gated on the permission of its area, not on a class-wide one: the
    # operations are grouped under the permission gating them, and the map the base handler
    # reads is derived from the grouping
    permission_operations = {
        'can_manage_settings': ['enable_encryption',
                                'reset_submissions',
                                'reset_backups',
                                'toggle_escrow',
                                'toggle_user_escrow',
                                'validate_idp',
                                'unlock_key',
                                'lock_key',
                                'reset_key'],
        'can_manage_network': ['set_hostname',
                               'reset_onion_private_key'],
        'can_manage_notifications': ['test_mail',
                                     'reset_templates'],
        'can_manage_users': ['set_user_password',
                             'send_password_reset_email',
                             'disable_2fa',
                             'reset_idp_binding',
                             'enable_user_permission_file_upload',
                             'disable_user_permission_file_upload'],
        'can_configure_statistical_report_templates': ['set_default_statistical_template']
    }

    operation_permissions = {operation: permission
                             for permission, operations in permission_operations.items()
                             for operation in operations}

    require_confirmation = [
        'enable_encryption',
        'disable_2fa',
        'reset_idp_binding',
        'toggle_escrow',
        'toggle_user_escrow',
        'enable_user_permission_file_upload',
        'reset_submissions',
        'set_user_password',
        'reset_backups'
    ]

    keep_cache = [
        'disable_user_permission_file_upload',
        'enable_user_permission_file_upload',
        'send_password_reset_email',
        'set_user_password',
        'test_mail',
        'toggle_user_escrow'
    ]

    def enable_encryption(self, req_args, *args, **kwargs):
        return enable_encryption(self.request.tid, self.session.user_id)

    def disable_2fa(self, req_args, *args, **kwargs):
        return disable_2fa(self.request.tid, self.session.user_id, req_args['value'])

    def reset_idp_binding(self, req_args, *args, **kwargs):
        return reset_idp_binding(self.request.tid, self.session.user_id, req_args['value'])

    @inlineCallbacks
    def validate_idp(self, req_args, *args, **kwargs):
        # The issuer is validated by the OIDC discovery and the JWKS fetch, the client by probing
        # the token endpoint
        try:
            yield State.oidcauth.validate_issuer(req_args['issuer'])
            yield State.oidcauth.validate_client(req_args['issuer'], req_args['client_id'])
        except Exception as e:
            raise errors.InputValidationError(str(e))

    def set_default_statistical_template(self, req_args, *args, **kwargs):
        return tw(set_default_statistical_template, self.request.tid, req_args['value'])

    def unlock_key(self, req_args, *args, **kwargs):
        return set_key_customizable(self.request.tid, self.session.user_id, req_args['value'], True)

    def lock_key(self, req_args, *args, **kwargs):
        return set_key_customizable(self.request.tid, self.session.user_id, req_args['value'], False)

    def reset_key(self, req_args, *args, **kwargs):
        return reset_key(self.request.tid, self.session.user_id, req_args['value'])

    def set_user_password(self, req_args, *args, **kwargs):
        if self.session.user_id == req_args['user_id']:
            raise errors.ForbiddenOperation

        return set_user_password(self.request.tid,
                                 self.session,
                                 req_args['user_id'],
                                 req_args['password'])

    @inlineCallbacks
    def send_password_reset_email(self, req_args, *args, **kwargs):
        if self.session.user_id == req_args['value']:
            raise errors.ForbiddenOperation

        # Require step-up confirmation only when an administrator operates
        # directly on a tenant (including the root one). A root tenant
        # administrator operating on another tenant via a management session
        # already authenticated fully on the root tenant before switching and
        # is therefore exempted.
        if not self.session.properties.get('management_session', False):
            yield self.check_confirmation()

        yield send_password_reset_token(self.request.tid,
                                        self.session,
                                        req_args['value'])

    @inlineCallbacks
    def reset_onion_private_key(self, req_args, *args, **kargs):
        self.check_root_or_management_session()

        if self.state.tor:
            yield self.state.tor.unload_onion_service(self.request.tid)

        hostname, key = generate_onion_service_v3()
        yield set_onion_service_info(self.request.tid, hostname, key)

        if self.state.tor:
            yield self.state.tor.load_onion_service(self.request.tid, hostname, key)

        yield tw(db_log, tid=self.request.tid, type='reset_onion_key', user_id=self.session.user_id)

        return {
            'onionservice': hostname
        }

    def reset_submissions(self, req_args, *args, **kwargs):
        self.check_root_or_management_session()
        return reset_submissions(self.request.tid, self.session.user_id)

    @inlineCallbacks
    def reset_backups(self, req_args, *args, **kwargs):
        # Backup is a global (tenant 1) feature: the backups directory is owned
        # by the root tenant only, so the reset is allowed there only.
        if self.request.tid != 1:
            raise errors.ForbiddenOperation

        # Imported lazily: globaleaks.jobs pulls in handlers that import back into
        # this module (admin.operation), so a top-level import here would create a
        # circular import at startup.
        from globaleaks.jobs.backup import reset_backups_threaded  # noqa: PLC0415
        from globaleaks.jobs.job import stop_job  # noqa: PLC0415

        # Stop the running job first so no backup runs against the directory
        # while it is being cleared, then restore the default configuration
        # (which disables the feature) and finally drop every published backup.
        yield stop_job('Backup')

        yield reset_backups(1, self.session.user_id)

        yield reset_backups_threaded(State.settings.backups_snapshots_path)

    @inlineCallbacks
    def set_hostname(self, req_args, *args, **kwargs):
        self.check_root_or_management_session()

        # The certificate in use is the one of the hostname: changed with the
        # HTTPS enabled, the site would be served with the certificate of
        # another name, or with none at the next start (see db_check_https_disabled)
        yield tw(db_check_https_disabled, self.request.tid)
        yield check_hostname(self.request.tid, req_args['value'])
        yield tw(db_set_config_variable, self.request.tid, 'hostname', req_args['value'])
        self.state.tenants[self.request.tid].cache.hostname = req_args['value']

        yield tw(db_log, tid=self.request.tid, type='set_hostname', user_id=self.session.user_id)

    @inlineCallbacks
    def test_mail(self, req_args, *args, **kwargs):
        tid = self.request.tid
        language = self.state.tenants[tid].cache.default_language

        user = yield get_user(self.session.user_tid,
                              self.session.user_id,
                              language)

        data = {
            'type': 'admin_test',
            'node': (yield tw(db_admin_serialize_node, tid, language)),
            'notification': (yield tw(db_get_notification, tid, language)),
            'user': user,
        }

        subject, body = Templating().get_mail_subject_and_body(data)

        use_smtp2 = req_args.get('smtp2', False)
        mail_address = req_args.get('to_mail_address', '')
        yield self.state.sendmail(tid, mail_address, subject, body, use_smtp2=use_smtp2)

    def toggle_escrow(self, req_args, *args, **kwargs):
        return toggle_escrow(self.request.tid, self.session)

    def toggle_user_escrow(self, req_args, *args, **kwargs):
        return toggle_user_escrow(self.request.tid, self.session, req_args['value'])

    def enable_user_permission_file_upload(self, req_args, *args, **kwargs):
        return enable_user_permission_file_upload(self.request.tid, self.session)

    def disable_user_permission_file_upload(self, req_args, *args, **kwargs):
        return disable_user_permission_file_upload(self.request.tid, self.session)

    def reset_templates(self, req_args):
        return reset_templates(self.request.tid, self.session.user_id)

    def operation_descriptors(self):
        return {
            'enable_encryption': AdminOperationHandler.enable_encryption,
            'disable_2fa': AdminOperationHandler.disable_2fa,
            'reset_idp_binding': AdminOperationHandler.reset_idp_binding,
            'validate_idp': AdminOperationHandler.validate_idp,
            'reset_onion_private_key': AdminOperationHandler.reset_onion_private_key,
            'reset_submissions': AdminOperationHandler.reset_submissions,
            'reset_backups': AdminOperationHandler.reset_backups,
            'set_user_password': AdminOperationHandler.set_user_password,
            'send_password_reset_email': AdminOperationHandler.send_password_reset_email,
            'set_hostname': AdminOperationHandler.set_hostname,
            'test_mail': AdminOperationHandler.test_mail,
            'toggle_escrow': AdminOperationHandler.toggle_escrow,
            'toggle_user_escrow': AdminOperationHandler.toggle_user_escrow,
            'enable_user_permission_file_upload': AdminOperationHandler.enable_user_permission_file_upload,
            'disable_user_permission_file_upload': AdminOperationHandler.disable_user_permission_file_upload,
            'reset_templates': AdminOperationHandler.reset_templates,
            'set_default_statistical_template': AdminOperationHandler.set_default_statistical_template,
            'unlock_key': AdminOperationHandler.unlock_key,
            'lock_key': AdminOperationHandler.lock_key,
            'reset_key': AdminOperationHandler.reset_key
        }
