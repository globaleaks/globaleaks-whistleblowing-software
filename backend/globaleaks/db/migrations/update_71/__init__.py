# -*- coding: UTF-8 -*-
"""
Migration 70 -> 71: the schema of the new-stable branch.

From 70 on, every installation - stable or ANAC fork - holds the same data in
the same conventions; the migration introduces what new-stable adds on top of
them, feature by feature:

- Tenants and user profiles: the permissions of an account move from the
  columns of the account to a profile of its own; the tenant used as the
  default profile of the platform is created; the counter of the tenants is
  initialized.
- Per-area administrative permissions: every administrator receives the whole
  set of the area permissions, as it administered every area so far; the
  permission can_edit_general_settings of the recipients becomes the area
  permission can_manage_settings.
- Auditor role: the role 4 of the fork was the accreditor, the operator
  approving the signups; in new-stable the role 4 is the auditor and the
  signups are approved by the administrators of the sites. The accreditors
  become administrators confined to the sites.
- Progressive notification: tip_expiration_threshold is expressed in days
  chosen among a fixed set instead of a free number of hours.
- Hashing of the evidences, support requests, statistical reports, channel
  slug, secondary SMTP, backup, antivirus: the new columns and tables take
  their defaults.
- Question types: the questions of the types email and number, that no client
  ever rendered, become inputboxes validated as an email address or a number.
- Custom CSS classes of the questions: the new column takes its default, no
  class.
- Keys of the reports: the key of a report is kept encrypted, beside the
  copies of the whistleblower and of the recipients, to the escrow keys of the
  root site and of its site and to the statistical key of its site; the
  statistics read the answers of a report through the latter and count the
  questions statistical at the time they are computed. The reports carry no
  such copies yet: they take them when the whistleblower or a recipient opens
  them.
- Statistical key: as it opens the reports, it is held by the analysts and
  the escrow alone. The other accounts give it back; a site where nobody holds
  it any more forgets it, and its first analyst gives it a new one.
- Redaction log: the entries of the audit log recording a change of the
  temporary redaction name the redaction it replaced by its correct key.
- Key of the logs: the data of the entries of the audit log is encrypted, with
  the key of the report for the entries pertaining to a report and with the
  key of the logs of the site for the others; the column crypto_key of an
  entry tells which. The key of the logs is held by the administrators and the
  auditors and kept for the escrow. On a site that encrypts, the migration
  gives the keys the site misses to whoever can receive them, the accounts
  holding a key and the escrow: the key of the logs to the administrators and
  the auditors, the statistical key to the analysts; then it encrypts the
  entries. A site that does not encrypt keeps its logs in the clear and
  receives the keys when the encryption or the escrow is enabled; a site where
  nobody can receive a key yet receives it with its first holder.
"""
from sqlalchemy import func

from globaleaks.db.migrations.update import MigrationBase
from globaleaks.handlers.admin import tenant
from globaleaks.handlers.auditlog import db_encrypt_clear_logs
from globaleaks.handlers.user.keys import db_create_site_keys
from globaleaks.models import Model, admin_permissions
from globaleaks.models.config import ConfigFactory, db_set_config_variable, get_default
from globaleaks.models.enums import EnumFieldInstance, EnumStateFile, EnumUserRole, EnumVisibility
from globaleaks.models.properties import *
from globaleaks.utils.utility import datetime_never, datetime_now, datetime_null


# The threshold of the report expiration alert is expressed in days and is
# chosen among a fixed set of values, where it used to be a free number of
# hours. The configured values are converted rather than reset, so that a
# platform keeps alerting on the same horizon it was set to: leaving them
# untouched would read 72 hours as 72 days and silence the alert for good.
EXPIRATION_ALERT_DAYS = [3, 7, 14, 28]


class AuditLog_v_70(Model):
    __tablename__ = 'auditlog'
    __table_args__ = {'sqlite_autoincrement': True}

    id = Column(Integer, primary_key=True)
    tid = Column(Integer, default=1)
    date = Column(DateTime, default=datetime_now, nullable=False)
    type = Column(UnicodeText(24), default='', nullable=False)
    user_id = Column(UnicodeText(36))
    object_id = Column(UnicodeText(36))
    data = Column(JSON)


class ReceiverTip_v_70(Model):
    __tablename__ = 'receivertip'

    id = Column(UnicodeText(36), primary_key=True)
    internaltip_id = Column(UnicodeText(36), nullable=False, index=True)
    receiver_id = Column(UnicodeText(36), nullable=False, index=True)
    access_date = Column(DateTime, default=datetime_null, nullable=False)
    last_access = Column(DateTime, default=datetime_null, nullable=False)
    last_notification = Column(DateTime, default=datetime_null, nullable=False)
    new = Column(Boolean, default=True, nullable=False)
    enable_notifications = Column(Boolean, default=True, nullable=False)
    crypto_tip_prv_key = Column(UnicodeText(84), default='', nullable=False)
    deprecated_crypto_files_prv_key = Column(UnicodeText(84), default='', nullable=False)


class InternalTipTransmission_v_70(Model):
    __tablename__ = 'internaltip_forwarding'

    internaltip_id = Column(UnicodeText(36), nullable=False, primary_key=True)
    forwarding_internaltip_id = Column(UnicodeText(36), nullable=False, primary_key=True)


class Tenant_v_70(Model):
    __tablename__ = 'tenant'
    __table_args__ = {'sqlite_autoincrement': False}

    id = Column(Integer, primary_key=True, autoincrement=False)
    creation_date = Column(DateTime, default=datetime_now, nullable=False)
    active = Column(Boolean, default=False, nullable=False)


class Comment_v_70(Model):
    __tablename__ = 'comment'

    id = Column(UnicodeText(36), primary_key=True, default=uuid4)
    creation_date = Column(DateTime, default=datetime_now, nullable=False)
    internaltip_id = Column(UnicodeText(36), nullable=False, index=True)
    author_id = Column(UnicodeText(36))
    content = Column(UnicodeText, nullable=False)
    visibility = Column(Enum(EnumVisibility), default='public', nullable=False)
    new = Column(Boolean, default=True, nullable=False)


class InternalTipAnswers_v_70(Model):
    __tablename__ = 'internaltipanswers'

    internaltip_id = Column(UnicodeText(36), primary_key=True)
    questionnaire_hash = Column(UnicodeText(64), primary_key=True)
    creation_date = Column(DateTime, default=datetime_now, nullable=False)
    answers = Column(JSON, default=dict, nullable=False)
    stat_answers = Column(JSON, default=dict, nullable=False)


class InternalTipData_v_70(Model):
    __tablename__ = 'internaltipdata'

    internaltip_id = Column(UnicodeText(36), primary_key=True)
    key = Column(UnicodeText, primary_key=True)
    creation_date = Column(DateTime, default=datetime_now, nullable=False)
    value = Column(JSON, default=dict, nullable=False)


class InternalFile_v_70(Model):
    __tablename__ = 'internalfile'

    id = Column(UnicodeText(36), primary_key=True, default=uuid4)
    creation_date = Column(DateTime, default=datetime_now, nullable=False)
    internaltip_id = Column(UnicodeText(36), nullable=False, index=True)
    name = Column(UnicodeText, nullable=False)
    content_type = Column(JSON, default='', nullable=False)
    size = Column(JSON, default='', nullable=False)
    new = Column(Boolean, default=True, nullable=False)
    reference_id = Column(UnicodeText(36), default='', nullable=False)
    verification_date = Column(DateTime, nullable=True)
    state = Column(Enum(EnumStateFile), default='pending', nullable=False)


class ReceiverFile_v_70(Model):
    __tablename__ = 'receiverfile'

    id = Column(UnicodeText(36), primary_key=True, default=uuid4)
    internaltip_id = Column(UnicodeText(36), nullable=False, index=True)
    author_id = Column(UnicodeText(36))
    name = Column(UnicodeText, nullable=False)
    size = Column(Integer, nullable=False)
    content_type = Column(UnicodeText, nullable=False)
    creation_date = Column(DateTime, default=datetime_now, nullable=False)
    access_date = Column(DateTime, default=datetime_null, nullable=False)
    description = Column(UnicodeText, default="", nullable=False)
    visibility = Column(Enum(EnumVisibility), default='public', nullable=False)
    new = Column(Boolean, default=True, nullable=False)


class Context_v_70(Model):
    __tablename__ = 'context'

    id = Column(UnicodeText(36), primary_key=True, default=uuid4)
    tid = Column(Integer, default=1, nullable=False)
    show_steps_navigation_interface = Column(Boolean, default=True, nullable=False)
    allow_recipients_selection = Column(Boolean, default=False, nullable=False)
    maximum_selectable_receivers = Column(Integer, default=0, nullable=False)
    select_all_receivers = Column(Boolean, default=True, nullable=False)
    tip_timetolive = Column(Integer, default=90, nullable=False)
    tip_reminder = Column(Integer, default=0, nullable=False)
    name = Column(JSON, default=dict, nullable=False)
    description = Column(JSON, default=dict, nullable=False)
    show_receivers_in_alphabetical_order = Column(Boolean, default=True, nullable=False)
    score_threshold_high = Column(Integer, default=0, nullable=False)
    score_threshold_medium = Column(Integer, default=0, nullable=False)
    questionnaire_id = Column(UnicodeText(36), default='default', nullable=False, index=True)
    additional_questionnaire_id = Column(UnicodeText(36), index=True)
    hidden = Column(Boolean, default=False, nullable=False)
    order = Column(Integer, default=0, nullable=False)


class Field_v_70(Model):
    __tablename__ = 'field'

    id = Column(UnicodeText(128), primary_key=True, default=uuid4)
    tid = Column(Integer, default=1, nullable=False)
    x = Column(Integer, default=0, nullable=False)
    y = Column(Integer, default=0, nullable=False)
    width = Column(Integer, default=0, nullable=False)
    label = Column(JSON, default=dict, nullable=False)
    description = Column(JSON, default=dict, nullable=False)
    hint = Column(JSON, default=dict, nullable=False)
    placeholder = Column(JSON, default=dict, nullable=False)
    required = Column(Boolean, default=False, nullable=False)
    multi_entry = Column(Boolean, default=False, nullable=False)
    triggered_by_score = Column(Integer, default=0, nullable=False)
    step_id = Column(UnicodeText(36), index=True)
    fieldgroup_id = Column(UnicodeText(128), index=True)
    type = Column(UnicodeText, default='inputbox', nullable=False)
    instance = Column(Enum(EnumFieldInstance), default='instance', nullable=False)
    template_id = Column(UnicodeText(128), index=True)
    template_override_id = Column(UnicodeText(128), index=True)
    statistical = Column(Boolean, default=False, nullable=False)


class InternalTip_v_70(Model):
    __tablename__ = 'internaltip'

    id = Column(UnicodeText(36), primary_key=True, default=uuid4)
    tid = Column(Integer, default=1, nullable=False)
    creation_date = Column(DateTime, default=datetime_now, nullable=False)
    update_date = Column(DateTime, default=datetime_now, nullable=False)
    context_id = Column(UnicodeText(36), nullable=False)
    operator_id = Column(UnicodeText(33), default='', nullable=False)
    progressive = Column(Integer, default=0, nullable=False)
    access_count = Column(Integer, default=0, nullable=False)
    tor = Column(Boolean, default=False, nullable=False)
    mobile = Column(Boolean, default=False, nullable=False)
    score = Column(Integer, default=0, nullable=False)
    expiration_date = Column(DateTime, default=datetime_never, nullable=False)
    reminder_date = Column(DateTime, default=datetime_never, nullable=False)
    enable_whistleblower_identity = Column(Boolean, default=False, nullable=False)
    important = Column(Boolean, default=False, nullable=False)
    label = Column(UnicodeText, default='', nullable=False)
    last_access = Column(DateTime, default=datetime_now, nullable=False)
    status = Column(UnicodeText(36))
    substatus = Column(UnicodeText(36))
    receipt_change_needed = Column(Boolean, default=False, nullable=False)
    receipt_hash = Column(UnicodeText(64), nullable=False)
    crypto_prv_key = Column(UnicodeText(84), default='', nullable=False)
    crypto_pub_key = Column(UnicodeText(56), default='', nullable=False)
    crypto_tip_pub_key = Column(UnicodeText(56), default='', nullable=False)
    crypto_tip_prv_key = Column(UnicodeText(84), default='', nullable=False)
    deprecated_crypto_files_pub_key = Column(UnicodeText(56), default='', nullable=False)


class User_v_70(Model):
    """
    This model keeps track of users.
    """
    __tablename__ = 'user'

    id = Column(UnicodeText(36), primary_key=True, default=uuid4)
    tid = Column(Integer, default=1, nullable=False)
    creation_date = Column(DateTime, default=datetime_now, nullable=False)
    username = Column(UnicodeText, default='', nullable=False)
    salt = Column(UnicodeText(24), default='', nullable=False)
    hash = Column(UnicodeText(64), default='', nullable=False)
    name = Column(UnicodeText, default='', nullable=False)
    description = Column(JSON, default=dict, nullable=False)
    public_name = Column(UnicodeText, default='', nullable=False)
    role = Column(Enum(EnumUserRole), default='receiver', nullable=False)
    enabled = Column(Boolean, default=True, nullable=False)
    last_login = Column(DateTime, default=datetime_null, nullable=False)
    mail_address = Column(UnicodeText, default='', nullable=False)
    language = Column(UnicodeText(12), nullable=False)
    password_change_needed = Column(Boolean, default=True, nullable=False)
    password_change_date = Column(DateTime, default=datetime_null, nullable=False)
    crypto_prv_key = Column(UnicodeText(84), default='', nullable=False)
    crypto_pub_key = Column(UnicodeText(56), default='', nullable=False)
    crypto_rec_key = Column(UnicodeText(80), default='', nullable=False)
    crypto_bkp_key = Column(UnicodeText(84), default='', nullable=False)
    crypto_escrow_prv_key = Column(UnicodeText(84), default='', nullable=False)
    crypto_escrow_bkp1_key = Column(UnicodeText(84), default='', nullable=False)
    crypto_escrow_bkp2_key = Column(UnicodeText(84), default='', nullable=False)
    crypto_global_stat_prv_key = Column(UnicodeText(84), default='', nullable=True)
    change_email_address = Column(UnicodeText, default='', nullable=False)
    change_email_token = Column(UnicodeText, unique=True)
    change_email_date = Column(DateTime, default=datetime_null, nullable=False)
    notification = Column(Boolean, default=True, nullable=False)
    forcefully_selected = Column(Boolean, default=False, nullable=False)
    can_delete_submission = Column(Boolean, default=False, nullable=False)
    can_postpone_expiration = Column(Boolean, default=True, nullable=False)
    can_grant_access_to_reports = Column(Boolean, default=False, nullable=False)
    can_transfer_access_to_reports = Column(Boolean, default=False, nullable=False)
    can_redact_information = Column(Boolean, default=False, nullable=False)
    can_mask_information = Column(Boolean, default=True, nullable=False)
    can_reopen_reports = Column(Boolean, default=True, nullable=False)
    can_edit_general_settings = Column(Boolean, default=False, nullable=False)
    readonly = Column(Boolean, default=False, nullable=False)
    two_factor_secret = Column(UnicodeText(32), default='', nullable=False)
    reminder_date = Column(DateTime, default=datetime_null, nullable=False)
    pgp_key_fingerprint = Column(UnicodeText, default='', nullable=False)
    pgp_key_public = Column(UnicodeText, default='', nullable=False)
    pgp_key_expiration = Column(DateTime, default=datetime_null, nullable=False)
    accepted_privacy_policy = Column(DateTime, default=datetime_null, nullable=False)
    clicked_recovery_key = Column(Boolean, default=False, nullable=False)


class MigrationScript(MigrationBase):
    default_tenant_keys = ["subdomain", "onionservice", "https_admin", "https_analyst", "https_cert" ,"wizard_done", "uuid", "mode", "default_language", "name"]

    # The forwarding of a report became its transmission: the table and the
    # column naming the report it transmits keep the values they held and take
    # the name of what they hold.
    renamed_attrs = {
        'InternalTipTransmission': {
            'transmitting_internaltip_id': 'forwarding_internaltip_id'
        }
    }

    skip_count_check = {
        'Config': True,
        'ConfigL10N': True,
        'EnabledLanguage': True,
        'SubmissionStatus': True
    }

    # The permissions of a user moved from columns on the account to a profile
    # of its own: each existing account keeps its exact permissions by receiving
    # a personal profile that replicates them, so the migration changes where the
    # permissions are stored, never which ones an account holds.
    PROFILE_PERMISSIONS = [
        'can_delete_submission',
        'can_postpone_expiration',
        'can_grant_access_to_reports',
        'can_transfer_access_to_reports',
        'can_redact_information',
        'can_mask_information',
        'can_reopen_reports'
    ]

    # Per-area administrative permissions: the permission letting a recipient
    # edit the general settings is the area permission of the settings.
    RENAMED_PERMISSIONS = {
        'can_edit_general_settings': 'can_manage_settings'
    }

    # Auditor role: before 71 the role 4 is the accreditor of the ANAC fork.
    ACCREDITOR_ROLE = EnumUserRole.auditor.name
    ACCREDITOR_PERMISSIONS = ['can_manage_sites']

    # Statistical report templates: composing them becomes a permission of the
    # analysts, that every analyst held so far.
    ANALYST_PERMISSIONS = ['can_configure_statistical_report_templates']

    def user_permissions(self, old_obj):
        """
        Return the permissions the profile of an account is granted
        """
        if old_obj.role == self.ACCREDITOR_ROLE:
            return self.ACCREDITOR_PERMISSIONS

        if old_obj.role == EnumUserRole.analyst.name:
            return self.ANALYST_PERMISSIONS

        permissions = [p for p in self.PROFILE_PERMISSIONS if getattr(old_obj, p, False)]

        permissions += [new for old, new in self.RENAMED_PERMISSIONS.items() if getattr(old_obj, old, False)]

        if old_obj.role == EnumUserRole.admin.name:
            permissions += admin_permissions

        return permissions

    def migrate_user(self):
        from globaleaks.models import UserProfile, UserProfileRole, UserProfilePermission

        for old_obj in self.session_old.query(self.model_from['User']):
            new_obj = self.copy('User', old_obj)

            if old_obj.role == self.ACCREDITOR_ROLE:
                new_obj.role = EnumUserRole.admin.name

            # The personal profile carries the id of the account it belongs to,
            # so the account and its profile are bound one to one.
            new_obj.profile_id = old_obj.id
            new_obj.status = 'active'
            new_obj.idp_id = ''
            new_obj.crypto_support_prv_key = ''

            # The statistical key is held by the analysts alone
            if new_obj.role != EnumUserRole.analyst.name:
                new_obj.crypto_global_stat_prv_key = ''

            profile = UserProfile()
            profile.id = old_obj.id
            profile.tid = old_obj.tid
            profile.name = old_obj.name
            profile.role = new_obj.role
            self.session_new.add(profile)

            role = UserProfileRole()
            role.profile_id = old_obj.id
            role.role = new_obj.role
            self.session_new.add(role)

            for permission in self.user_permissions(old_obj):
                p = UserProfilePermission()
                p.profile_id = old_obj.id
                p.permission = permission
                self.session_new.add(p)

            self.session_new.add(new_obj)

    converted_config = {
        'tip_expiration_threshold': lambda v: MigrationScript.hours_to_alert_days(v)
    }

    @staticmethod
    def hours_to_alert_days(hours):
        """
        Convert a threshold expressed in hours into the closest of the values
        the interface now offers. A threshold of 0 keeps disabling the alert.
        """
        try:
            hours = int(hours)
        except (TypeError, ValueError):
            return 3

        if hours <= 0:
            return 0

        days = hours / 24

        return min(EXPIRATION_ALERT_DAYS, key=lambda d: abs(d - days))

    def elect_additional_questionnaires(self, context_model, known):
        """
        Turn the additional questionnaire each channel names into its election, joining the set it
        is elected from

        :param context_model: The model of the channels
        :param known: The questionnaires that exist
        :return: The questionnaire composing the reports and the automatic one, by channel
        """
        from globaleaks.models import ContextAdditionalQuestionnaire

        questionnaires = {}
        for context in self.session_new.query(context_model):
            automatic = context.additional_questionnaire_id or ''

            # A channel could name a questionnaire that is no longer there: the
            # column carried no foreign key. Such an election is dropped rather
            # than turned into an association that would not hold
            if automatic not in known:
                automatic = ''
                context.additional_questionnaire_id = ''

            questionnaires[context.id] = (context.questionnaire_id, automatic)

            if not automatic:
                continue

            entry = ContextAdditionalQuestionnaire()
            entry.context_id = context.id
            entry.questionnaire_id = automatic
            self.add_entry('ContextAdditionalQuestionnaire', entry)

        return questionnaires

    def migrate_additional_questionnaires(self):
        """
        Give the additional questionnaires the shape the channels and the
        reports now hold them in

        A channel used to name a single additional questionnaire, asked of
        every report filed on it. It now names a set of them, that the
        recipients choose from of a single report, and elects one of the set as
        the automatic one: the questionnaire it had is that election, and joins
        the set it is elected from.

        The election is asked of a report by the report itself and no longer by
        its channel: the reports that have not answered it yet carry it from
        here on, so that asking and answering read the same field.

        The answers used to name the schema they were archived against and not
        the questionnaire they were given to: the first answers of a report are
        the ones of the questionnaire composing it, the following ones those of
        the additional questionnaire its channel asked.
        """
        internal_tip_model = self.model_to['InternalTip']
        internal_tip_answers_model = self.model_to['InternalTipAnswers']
        questionnaire_model = self.model_to['Questionnaire']

        known = {questionnaire.id for questionnaire in self.session_new.query(questionnaire_model)}

        questionnaires = self.elect_additional_questionnaires(self.model_to['Context'], known)

        answers = {}
        for row in self.session_new.query(internal_tip_answers_model) \
                                   .order_by(internal_tip_answers_model.internaltip_id,
                                             internal_tip_answers_model.creation_date):
            answers.setdefault(row.internaltip_id, []).append(row)

        for itip in self.session_new.query(internal_tip_model):
            main, automatic = questionnaires.get(itip.context_id, ('', ''))

            filled = answers.get(itip.id, [])
            for i, row in enumerate(filled):
                row.questionnaire_id = main if i == 0 else automatic

            # A report that has answered nothing beyond the questionnaire
            # composing it is still being asked the automatic one
            if automatic and len(filled) < 2 and itip.status != 'closed':
                itip.additional_questionnaire_id = automatic

    def migrate_site_names(self):
        """
        Name after its organization a site that has no name of its own

        Without a name the site would be called as the profile it inherits from.
        """
        config, subscriber = self.model_to['Config'], self.model_to['Subscriber']

        self.session_new.flush()

        names = dict(self.session_new.query(config.tid, config.value).filter(config.var_name == 'name'))

        for tid, organization_name in self.session_new.query(subscriber.tid, subscriber.organization_name):
            if tid != 1 and organization_name and not names.get(tid):
                db_set_config_variable(self.session_new, tid, 'name', organization_name)

    def migrate_demo(self):
        """
        The demo mode became a variable of its own

        A site in the demo mode is a demo site, deleted some time after its creation. The root
        tenant in the demo mode was not deleted: the mode made demo sites of the platforms the
        registration created, which is now said by a variable of the registration.
        """
        config = self.model_from['Config']

        for tid, in self.session_old.query(config.tid).filter(config.var_name == 'mode',
                                                               config.value == 'demo'):
            db_set_config_variable(self.session_new, tid, 'signup_demo' if tid == 1 else 'demo', True)

    # The types email and number were accepted by the API but never had a
    # descriptor nor a rendering of their own: the questions holding them are
    # single-line text inputs validated as an email address or a number.
    LEGACY_FIELD_TYPES = ['email', 'number']

    INPUTBOX_ATTRS = {
        'min_len': ('int', '0'),
        'max_len': ('int', '100'),
        'input_validation': ('unicode', 'none'),
        'regexp': ('unicode', '')
    }

    def migrate_legacy_field_types(self):
        """
        Turn the questions of type email and number into inputboxes validating the same input
        """
        field_attr = self.model_to['FieldAttr']

        fields = self.session_new.query(self.model_to['Field']) \
                                 .filter(self.model_to['Field'].type.in_(self.LEGACY_FIELD_TYPES))

        for field in fields:
            validation = field.type
            field.type = 'inputbox'

            present = {name for name, in self.session_new.query(field_attr.name).filter(field_attr.field_id == field.id)}

            for name, (attr_type, value) in self.INPUTBOX_ATTRS.items():
                if name == 'input_validation':
                    value = validation

                if name in present:
                    continue

                attr = field_attr()
                attr.field_id = field.id
                attr.name = name
                attr.type = attr_type
                attr.value = value
                self.add_entry('FieldAttr', attr)

    def migrate_redaction_logs(self):
        """
        Name by its correct key the temporary redaction the entries of the audit log say was replaced
        """
        audit_log = self.model_to['AuditLog']

        for entry in self.session_new.query(audit_log).filter(audit_log.type == 'update_redaction'):
            if entry.data and 'old_remporary_redaction' in entry.data:
                data = dict(entry.data)
                data['old_temporary_redaction'] = data.pop('old_remporary_redaction')
                entry.data = data

    # The entries of the audit log about a file, a comment or a redaction of a report, and the key
    # their data names it by
    REPORT_LOG_OBJECTS = {
        'upload_file': 'file_id',
        'access_file': 'file_id',
        'whistleblower_upload_file': 'file_id',
        'whistleblower_access_file': 'file_id',
        'add_comment': 'comment_id',
        'whistleblower_add_comment': 'comment_id',
        'update_redaction': 'redaction_id'
    }

    def migrate_report_logs(self):
        """
        Name the report as the object of the entries of the audit log about a file, a comment or a
        redaction of it, and these in their data, that the entries of a report are found, and kept
        by the cleaning, by its id; the entries of a redaction since deleted name no report and stay
        """
        m = self.model_to

        reports = {}
        for model in ('InternalFile', 'ReceiverFile', 'Comment', 'Redaction'):
            reports.update(self.session_new.query(m[model].id, m[model].internaltip_id))

        reports.update(self.session_new.query(m['WhistleblowerFile'].id, m['InternalFile'].internaltip_id)
                                       .filter(m['WhistleblowerFile'].internalfile_id == m['InternalFile'].id))

        audit_log = m['AuditLog']
        for entry in self.session_new.query(audit_log).filter(audit_log.type.in_(list(self.REPORT_LOG_OBJECTS))):
            data = dict(entry.data) if isinstance(entry.data, dict) else {}
            itip_id = data.pop('internaltip_id', None) or reports.get(entry.object_id)
            if not entry.object_id or not itip_id or itip_id == entry.object_id:
                continue

            data[self.REPORT_LOG_OBJECTS[entry.type]] = entry.object_id
            entry.object_id = itip_id
            entry.data = data

    def migrate_statistical_keys(self):
        """
        A site whose statistical key no analyst holds and the escrow does not keep forgets it: its
        first analyst gives it a new one
        """
        config_model, user_model = self.model_to['Config'], self.model_to['User']

        holders = {tid for tid, key in self.session_new.query(user_model.tid, user_model.crypto_global_stat_prv_key) if key}

        escrowed = {c.tid for c in self.session_new.query(config_model).filter(config_model.var_name == 'crypto_stat_prv_key') if c.value}

        for config in self.session_new.query(config_model).filter(config_model.var_name == 'crypto_stat_pub_key',
                                                                   config_model.tid < tenant.DEFAULT_PROFILE_ID):
            if config.value and config.tid not in holders and config.tid not in escrowed:
                config.value = ''

    def migrate_site_keys(self):
        """
        A site that encrypts receives the keys it misses, the key of the logs and the statistical
        key, and its entries of the audit log are encrypted
        """
        self.session_new.flush()

        for t in self.session_new.query(self.model_to['Tenant']).filter(self.model_to['Tenant'].id < tenant.DEFAULT_PROFILE_ID):
            if not ConfigFactory(self.session_new, t.id).get_val('encryption'):
                continue

            db_create_site_keys(self.session_new, t.id)
            db_encrypt_clear_logs(self.session_new, t.id)

    def epilogue(self):
        tenant.db_create(self.session_new, {'active': False, 'mode': 'default', 'profile': 'default', 'name': 'GLOBALEAKS', 'subdomain': ''}, False)
        self.entries_count['SubmissionStatus'] += 3
        self.entries_count['Tenant'] += 1

        # The tenants counter is introduced along the profiles counter but is
        # not written by the creation of the default profile: initialize it to
        # the highest ordinary tenant id, so that the tenants created after the
        # migration are not assigned the id of an existing tenant
        max_tid = self.session_new.query(func.max(self.model_to['Tenant'].id)) \
                                  .filter(self.model_to['Tenant'].id < tenant.DEFAULT_PROFILE_ID).scalar()
        db_set_config_variable(self.session_new, 1, 'counter_tenants', max_tid or 1)

        self.migrate_demo()

        self.migrate_site_names()

        self.migrate_legacy_field_types()

        self.migrate_additional_questionnaires()

        self.migrate_redaction_logs()

        # Before the encryption of the entries, that takes the key of the report they name
        self.migrate_report_logs()

        self.migrate_statistical_keys()

        self.migrate_site_keys()
