# Handlers dealing with tip interface for whistleblowers (wbtip)
from io import BytesIO
import json
import mimetypes
import os

from globaleaks.utils.securetempfile import SecureTemporaryFile
from globaleaks.utils.zipstream import ZipStream
from twisted.internet.threads import deferToThread
from twisted.internet.defer import inlineCallbacks

from globaleaks import models
from globaleaks.handlers.auditlog import db_get_report_audit_log, decrypt_report_log
from globaleaks.handlers.admin.node import db_admin_serialize_node
from globaleaks.handlers.admin.notification import db_get_notification
from globaleaks.handlers.public import db_get_submission_statuses
from globaleaks.handlers.auth import db_get_receipt_key, legacy_derive_receipt_keys
from globaleaks.handlers.base import BaseHandler, db_tip_key, open_tip_file_and_metadata, with_tip_key
from globaleaks.handlers.whistleblower.submission import decrypt_tip, \
    db_set_internaltip_answers, db_archive_questionnaire_schema, \
    db_set_internaltip_data, db_validate_answers
from globaleaks.handlers.user import user_serialize_user
from globaleaks.models import serializers
from globaleaks.orm import db_get, db_log, db_write_lock, transact
from globaleaks.rekeying import release_tip_files, use_tip_files
from globaleaks.rest import errors, requests
from globaleaks.state import State
from globaleaks.transactions import db_complete_report_key_copies
from globaleaks.utils.antivirus import enqueue_antivirus_scan, enqueue_tip_files_for_rescan, get_av_result, prepare_file_download, serialize_files_metadata_csv
from globaleaks.utils.crypto import GCE, sha256, sha512
from globaleaks.utils.fs import directory_traversal_check
from globaleaks.utils.json import JSONEncoder
from globaleaks.utils.templating import Templating, mail_uses_smtp2
from globaleaks.utils.utility import datetime_now, datetime_null
from globaleaks.utils.websocket import db_push_report_update
from globaleaks.models.config import db_get_config_variable

@transact
def get_report_audit_log(session, tid, user_id):
    itip = db_get(session, models.InternalTip, models.InternalTip.id == user_id)

    return db_get_report_audit_log(session, tid, user_id), itip.crypto_tip_prv_key


def db_notify_report_update(session, user, rtip, itip):
    """
    :param session: An ORM session
    :param user: An user ORM object
    :param rtip: A rtip ORM object
    :param itip: A itip ORM object
    """
    notif = State.tenants[user.tid].cache.notification
    if (notif and not notif.enable_receiver_notification_emails) or not user.notification or not rtip.enable_notifications:
        return

    data = {
      'type': 'tip_update',
      'user': user_serialize_user(session, user, user.language),
      'node': db_admin_serialize_node(session, user.tid, user.language),
      'tip': serializers.serialize_rtip(session, itip, rtip, user.language),
    }

    data['notification'] = db_get_notification(session, user.tid, user.language)

    data['submission_statuses'] = db_get_submission_statuses(session, user.tid, user.language)

    subject, body = Templating().get_mail_subject_and_body(data)

    session.add(models.Mail({
        'address': data['user']['mail_address'],
        'subject': subject,
        'body': body,
        'tid': user.tid,
        'secondary_smtp': mail_uses_smtp2(data['notification'], data['type'])
    }))

def db_notify_recipients_of_tip_update(session, itip_id):
    db_push_report_update(session, itip_id)

    for user, rtip, itip in session.query(models.User, models.ReceiverTip, models.InternalTip) \
                                   .filter(models.User.id == models.ReceiverTip.receiver_id,
                                           models.ReceiverTip.internaltip_id == models.InternalTip.id,
                                           models.ReceiverTip.last_notification < models.ReceiverTip.last_access,
                                           models.InternalTip.id == itip_id):
        db_notify_report_update(session, user, rtip, itip)


def db_get_wbtip(session, itip_id, language, user_cc=None):
    # Under the write lock the key of the report and its content are read
    # consistently, and never in the middle of an upgrade of the key
    db_write_lock(session)

    itip = db_get(session, models.InternalTip, models.InternalTip.id == itip_id)

    itip.last_access = datetime_now()

    db_complete_report_key_copies(session, itip, itip.crypto_tip_prv_key, user_cc)

    db_log(session, tid=itip.tid, type='whistleblower_access_report', user_id=itip_id, object_id=itip.id)

    return serializers.serialize_wbtip(session, itip, language), itip.crypto_tip_prv_key


@transact
def get_wbtip(session, itip_id, language, user_cc=None):
    return db_get_wbtip(session, itip_id, language, user_cc)


@transact
def _create_comment(session, tid, user_id, content, tip_keys=None):
    db_write_lock(session)

    itip = db_get(session,
                  models.InternalTip,
                  (models.InternalTip.id == user_id,
                   models.InternalTip.tid == tid))

    itip.update_date = itip.last_access = datetime_now()
    db_push_report_update(session, itip.id)

    _content = content
    hash_sha256 = sha256(content)
    hash_sha512 = sha512(content)
    _hash_sha256 = hash_sha256.decode()
    _hash_sha512 = hash_sha512.decode()
    if itip.crypto_tip_pub_key:
        tip_prv_key = db_tip_key(tip_keys, itip.crypto_tip_prv_key)
        _content = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, content, tip_prv_key)
        _hash_sha256 = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, hash_sha256, tip_prv_key)
        _hash_sha512 = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, hash_sha512, tip_prv_key)

    comment = models.Comment()
    comment.internaltip_id = itip.id
    comment.content = _content
    comment.hash_sha256 = _hash_sha256
    comment.hash_sha512 = _hash_sha512
    session.add(comment)
    session.flush()

    # The whistleblower is identified by the report it holds the session of,
    # as for any other action it performs on it
    db_log(session, tid=tid, type='whistleblower_add_comment', user_id=itip.id, object_id=itip.id, data={'comment_id': comment.id})

    ret = serializers.serialize_comment(session, comment)
    ret['content'] = content
    ret['hash_sha256'] = hash_sha256
    ret['hash_sha512'] = hash_sha512

    return ret


def create_comment(tid, user_id, content, user_cc=None):
    """
    Perform _create_comment with the key of the report, decrypted in a thread (see with_tip_key)
    """
    return with_tip_key(tid, 'whistleblower', user_id, user_id, user_cc, _create_comment, tid, user_id, content)


@transact
def _update_identity_information(session, tid, user_id, identity_field_id, wbi, language, tip_keys=None):
    db_write_lock(session)

    itip, context = session.query(models.InternalTip, models.Context) \
                           .filter(models.InternalTip.id == user_id,
                                   models.InternalTip.status != 'closed',
                                   models.InternalTip.tid == tid,
                                   models.Context.id == models.InternalTip.context_id).one()

    whistleblower_identity = session.query(models.Field) \
                                    .filter(models.Field.template_id == 'whistleblower_identity',
                                            models.Field.step_id == models.Step.id,
                                            models.Step.questionnaire_id == context.questionnaire_id).one_or_none()

    if whistleblower_identity is None or identity_field_id != whistleblower_identity.id:
        raise errors.InputValidationError("Invalid whistleblower identity field")

    # The identity answers are the entry of the whistleblower identity field,
    # so they are validated exactly as the initial submission validates the
    answers = {whistleblower_identity.id: [wbi]}
    db_validate_answers(session, tid, context.questionnaire_id, answers, True)

    identity_data = answers[whistleblower_identity.id][0]

    wbi = identity_data
    tip_prv_key = None
    if itip.crypto_tip_pub_key:
        tip_prv_key = db_tip_key(tip_keys, itip.crypto_tip_prv_key)
        wbi = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, json.dumps(wbi).encode(), tip_prv_key)

    db_set_internaltip_data(session, itip.id, 'whistleblower_identity', wbi, None, identity_data, itip.crypto_tip_pub_key, tip_prv_key)

    db_log(session, tid=tid, type='whistleblower_provide_identity', user_id=itip.id, object_id=itip.id)

    now = datetime_now()
    itip.update_date = now
    itip.last_access = now

    db_notify_recipients_of_tip_update(session, itip.id)


def update_identity_information(tid, user_id, identity_field_id, wbi, language, user_cc=None):
    """
    Perform _update_identity_information with the key of the report, decrypted in a thread (see with_tip_key)
    """
    return with_tip_key(tid, 'whistleblower', user_id, user_id, user_cc, _update_identity_information, tid, user_id, identity_field_id, wbi, language)


@transact
def _store_additional_questionnaire_answers(session, tid, user_id, answers, language, tip_keys=None):
    db_write_lock(session)

    itip = session.query(models.InternalTip) \
                  .filter(models.InternalTip.id == user_id,
                          models.InternalTip.status != 'closed',
                          models.InternalTip.tid == tid).one()

    # The additional questionnaire asked of the report: the automatic one of the channel, or the one
    # the recipients asked
    questionnaire_id = itip.additional_questionnaire_id
    if not questionnaire_id:
        return

    steps, _ = db_validate_answers(session, tid, questionnaire_id, answers, True)
    questionnaire_hash = db_archive_questionnaire_schema(session, steps)

    plaintext_answers = answers

    if itip.crypto_tip_pub_key:
        tip_prv_key = db_tip_key(tip_keys, itip.crypto_tip_prv_key)
        answers = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, json.dumps(answers, cls=JSONEncoder).encode(), tip_prv_key)
    else:
        tip_prv_key = None

    db_set_internaltip_answers(session, itip.id, questionnaire_id, questionnaire_hash, answers, None, plaintext_answers, itip.crypto_tip_pub_key, tip_prv_key)

    # The questionnaire has been answered and is no longer asked: the report
    # carries no request until the recipients make another one
    itip.additional_questionnaire_id = ''
    itip.update_date = datetime_now()

    db_log(session, tid=tid, type='whistleblower_add_answers', user_id=itip.id, object_id=itip.id, data={'questionnaire_hash': questionnaire_hash})

    db_notify_recipients_of_tip_update(session, itip.id)


def store_additional_questionnaire_answers(tid, user_id, answers, language, user_cc=None):
    """
    Perform _store_additional_questionnaire_answers with the key of the report, decrypted in a thread (see with_tip_key)
    """
    return with_tip_key(tid, 'whistleblower', user_id, user_id, user_cc, _store_additional_questionnaire_answers, tid, user_id, answers, language)


@transact
def report_exists(session, itip_id):
    return session.query(models.InternalTip.id).filter(models.InternalTip.id == itip_id).one_or_none() is not None


@transact
def change_receipt(session, itip_id, cc, receipt, receipt_keys=None):
    """
    Transaction for updating old receipt to a new one
    """
    tid = session.query(models.InternalTip.tid) \
                 .filter(models.InternalTip.id == itip_id).scalar()
    if tid is None:
        return

    # Before the lock: the derivation of the key of a receipt takes seconds
    key = db_get_receipt_key(session, tid, receipt, receipt_keys)

    db_write_lock(session)

    # The report may have been deleted meanwhile
    itip = session.query(models.InternalTip) \
                  .filter(models.InternalTip.id == itip_id).one_or_none()
    if itip is None:
        return

    # The key of a session preceding the upgrade of the key of the
    # whistleblower, performed by a later login, would replace the upgraded one
    if cc and not GCE.check_public_key(cc, itip.crypto_pub_key):
        raise errors.ForbiddenOperation

    itip.receipt_hash = sha256(key).decode()

    itip.receipt_change_needed = False

    if cc:
        itip.crypto_prv_key = GCE.symmetric_encrypt_b64(key, cc)


class Operations(BaseHandler):
    """
    This interface expose some utility methods for the Whistleblower Tip.
    """
    check_roles = "whistleblower"

    @inlineCallbacks
    def put(self):
        request = self.validate_request(self.request.content.read(), requests.OpsDesc)
        if request["operation"] != "change_receipt":
            raise errors.InputValidationError("Invalid command")

        receipt = request["args"].get("receipt", "")
        if not receipt:
            raise errors.InputValidationError("Missing receipt")

        # The derivation of the key of the receipt takes seconds on the thread
        # shared with the logins of every tenant: it is performed only for a
        # report, one at a time per session, and refused as a login beyond
        # the pending ones, that a row of requests would refuse the logins
        if self.session.properties.get('receipt_change_pending'):
            raise errors.ForbiddenOperation

        # Marked before waiting for the transaction looking up the report,
        # that a second change sent meanwhile would find unmarked
        self.session.properties['receipt_change_pending'] = True
        try:
            if not (yield report_exists(self.session.user_id)):
                raise errors.ForbiddenOperation

            receipt_keys = yield legacy_derive_receipt_keys(self.session.tid, receipt, refusable=True)
        finally:
            self.session.properties.pop('receipt_change_pending', None)

        return (yield change_receipt(self.session.user_id, self.session.cc, receipt, receipt_keys))


def db_file_is_masked(session, itip_id, file_id):
    return session.query(models.Redaction) \
                  .filter(models.Redaction.internaltip_id == itip_id,
                          models.Redaction.reference_id == file_id,
                          models.Redaction.entry == '0').count() > 0


class WBTipInstance(BaseHandler):
    """
    This interface expose the Whistleblower Tip.
    """
    check_roles = 'whistleblower'

    @inlineCallbacks
    def get(self):
        # Local import to avoid a circular import with recipient.rtip.
        from globaleaks.handlers.recipient.rtip import redact_report  # noqa: PLC0415

        tip, crypto_tip_prv_key = yield get_wbtip(self.session.user_id, self.request.language, self.session.cc)

        if State.tenants[self.request.tid].cache.antivirus_enabled and crypto_tip_prv_key:
            enqueue_tip_files_for_rescan(tip, GCE.asymmetric_decrypt_b64(self.session.cc, crypto_tip_prv_key))

        tip = yield serializers.process_logs(tip, tip['id'], self.session.cc, crypto_tip_prv_key)

        if crypto_tip_prv_key:
            tip = yield deferToThread(decrypt_tip, self.session.cc, crypto_tip_prv_key, tip)

        tip = yield redact_report(self.session, tip)

        return tip


class WBTipCommentCollection(BaseHandler):
    """
    This interface expose the Whistleblower Tip Comments
    """
    check_roles = 'whistleblower'

    def post(self):
        request = self.validate_request(self.request.content.read(), requests.CommentDesc)
        return create_comment(self.request.tid, self.session.user_id, request['content'], self.session.cc)


class WhistleblowerFileDownload(BaseHandler):
    """
    This handler exposes wbfiles for download.
    """
    check_roles = 'whistleblower'
    handler_exec_time_threshold = 3600

    @transact
    def download_wbfile(self, session, tid, user_id, file_id):
        # The key of the report is read under the write lock, so that a
        # following upgrade of the keys of its files waits for the opening
        # of the file (see rekeying.use_tip_files)
        db_write_lock(session)

        ifile, itip = db_get(session,
                             (models.InternalFile,
                              models.InternalTip),
                             (models.InternalFile.id == file_id,
                              models.InternalFile.internaltip_id == models.InternalTip.id,
                              models.InternalTip.id == user_id,
                              models.InternalTip.tid == tid))

        if db_file_is_masked(session, ifile.internaltip_id, ifile.id):
            raise errors.ForbiddenOperation

        antivirus_enabled = db_get_config_variable(session, tid, 'antivirus_enabled')
        recheck_needed = prepare_file_download(ifile, antivirus_enabled)

        db_log(session, tid=tid, type='whistleblower_access_file', user_id=user_id, object_id=ifile.internaltip_id, data={'file_id': ifile.id})

        return ifile.name, ifile.id, itip.crypto_tip_prv_key, ifile.state, antivirus_enabled, recheck_needed, ifile.size

    @inlineCallbacks
    def get(self, wbfile_id):
        # Declared here and not by the transaction, performed in a thread: on
        # the disconnection of the client the request is cancelled and the
        # files are released while the transaction may still be running
        use_tip_files(self.session.user_id, self)

        try:
            name, ifile_id, tip_prv_key, state, antivirus_enabled, recheck_needed, size = yield self.download_wbfile(
                self.request.tid, self.session.user_id, wbfile_id)

            file_path = os.path.join(self.state.settings.attachments_path, ifile_id)
            directory_traversal_check(self.state.settings.attachments_path, file_path)
            self.check_file_presence(file_path)

            files = []

            if tip_prv_key:
                tip_prv_key, name, size, fo = yield deferToThread(open_tip_file_and_metadata, self.session.cc, tip_prv_key, name, size, file_path)
                files.append({'fo': fo, 'name': name})

                if recheck_needed:
                    enqueue_antivirus_scan(ifile_id, tip_prv_key)
            else:
                files.append({'path': file_path, 'name': name})
        finally:
            release_tip_files(self)

        mimetype, _ = mimetypes.guess_type(name)
        mimetype = mimetype or 'application/octet-stream'

        metadata = serialize_files_metadata_csv([{'name': name, 'type': mimetype,
                                                  'size': size, 'av_result': get_av_result(state)}])
        files.append({'fo': BytesIO(metadata), 'name': 'metadata.csv'})

        zipstream = ZipStream(files)
        stf = SecureTemporaryFile(self.state.settings.tmp_path)

        with stf.open('w') as f:
            for x in zipstream:
                f.write(x)

        zip_name = os.path.splitext(name)[0] + '.zip'
        with stf.open('r') as f:
            yield self.write_file_as_download(zip_name, f)


class ReceiverFileDownload(BaseHandler):
    check_roles = 'whistleblower'
    handler_exec_time_threshold = 3600

    @transact
    def download_rfile(self, session, tid, file_id):
        # The key of the report is read under the write lock, so that a
        # following upgrade of the keys of its files waits for the opening
        # of the file (see rekeying.use_tip_files)
        db_write_lock(session)

        rfile, wbtip = db_get(session,
                               (models.ReceiverFile, models.InternalTip),
                               (models.ReceiverFile.id == file_id,
                                models.ReceiverFile.internaltip_id == models.InternalTip.id,
                                models.ReceiverFile.visibility == 'public',
                                models.InternalTip.id == self.session.user_id,
                                models.InternalTip.tid == tid))

        if not wbtip:
            raise errors.ResourceNotFound

        if db_file_is_masked(session, rfile.internaltip_id, rfile.id):
            raise errors.ForbiddenOperation

        if rfile.access_date == datetime_null():
            rfile.access_date = datetime_now()

        antivirus_enabled = db_get_config_variable(session, tid, 'antivirus_enabled')
        recheck_needed = prepare_file_download(rfile, antivirus_enabled)

        db_log(session, tid=tid, type='whistleblower_access_file', user_id=self.session.user_id, object_id=rfile.internaltip_id, data={'file_id': rfile.id})

        return (rfile.name, rfile.id, wbtip.crypto_tip_prv_key,
                rfile.state, recheck_needed, rfile.size)

    @inlineCallbacks
    def get(self, rfile_id):
        # Declared here and not by the transaction (see WhistleblowerFileDownload)
        use_tip_files(self.session.user_id, self)

        try:
            (name, filelocation, tip_prv_key,
             state, recheck_needed, size) = yield self.download_rfile(self.request.tid, rfile_id)

            file_path = os.path.join(self.state.settings.attachments_path, filelocation)
            directory_traversal_check(self.state.settings.attachments_path, file_path)

            files = []
            if tip_prv_key:
                tip_prv_key, name, size, fo = yield deferToThread(open_tip_file_and_metadata, self.session.cc, tip_prv_key, name, size, file_path)
                files.append({'fo': fo, 'name': name})

                if recheck_needed:
                    enqueue_antivirus_scan(filelocation, tip_prv_key)
            else:
                files.append({'path': file_path, 'name': name})
        finally:
            release_tip_files(self)

        mimetype, _ = mimetypes.guess_type(name)
        mimetype = mimetype or 'application/octet-stream'

        metadata = serialize_files_metadata_csv([{'name': name, 'type': mimetype,
                                                  'size': size, 'av_result': get_av_result(state)}])
        files.append({'fo': BytesIO(metadata), 'name': 'metadata.csv'})

        zipstream = ZipStream(files)
        stf = SecureTemporaryFile(self.state.settings.tmp_path)

        with stf.open('w') as f:
            for x in zipstream:
                f.write(x)

        with stf.open('r') as f:
            yield self.write_file_as_download(name + '.zip', f)


class WBTipIdentityHandler(BaseHandler):
    """
    This is the interface that securely allows the whistleblower to provide his identity
    """
    check_roles = 'whistleblower'

    def post(self):
        request = self.validate_request(self.request.content.read(), requests.WhisleblowerIdentityAnswers)

        return update_identity_information(self.request.tid,
                                           self.session.user_id,
                                           request['identity_field_id'],
                                           request['identity_field_answers'],
                                           self.request.language,
                                           self.session.cc)


class WBTipAdditionalQuestionnaire(BaseHandler):
    """
    This is the interface that securely allows the whistleblower to fill the additional questionnaire
    """
    check_roles = 'whistleblower'

    def post(self):
        request = self.validate_request(self.request.content.read(), requests.AdditionalQuestionnaireAnswers)
        return store_additional_questionnaire_answers(self.request.tid,
                                                      self.session.user_id,
                                                      request['answers'],
                                                      self.request.language,
                                                      self.session.cc)


class ReportAuditLog(BaseHandler):
    """
    Handler that provides access to the audit log of the report of the session
    """
    check_roles = 'whistleblower'

    @inlineCallbacks
    def get(self):
        logs, crypto_tip_prv_key = yield get_report_audit_log(self.session.tid, self.session.user_id)

        decrypt_report_log(self.session.cc, crypto_tip_prv_key or None, logs)

        return logs
