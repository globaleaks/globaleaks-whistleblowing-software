# Handlers dealing with tip interface for receivers (rtip)
import copy
import json
import mimetypes
import os
import re
import time

from datetime import datetime

from sqlalchemy import and_, event, or_
from sqlalchemy.orm import aliased
from twisted.internet.threads import deferToThread
from twisted.internet.defer import inlineCallbacks

from globaleaks import models
from globaleaks.handlers.auditlog import db_get_report_audit_log, decrypt_report_log
from globaleaks.handlers.admin.context import admin_serialize_context
from globaleaks.handlers.admin.node import db_admin_serialize_node
from globaleaks.handlers.admin.notification import db_get_notification
from globaleaks.handlers.base import BaseHandler, db_tip_key, open_tip_file_and_metadata, with_tip_key
from globaleaks.handlers.custodian import db_get_custodians
from globaleaks.handlers.operation import OperationHandler
from globaleaks.handlers.public import db_get_submission_statuses
from globaleaks.handlers.whistleblower.submission import db_create_receivertip, decrypt_tip, index_answers, MAX_ANSWERS_DEPTH
from globaleaks.handlers.user import serialize_user
from globaleaks.models import serializers

from globaleaks.orm import db_get, db_del, db_log, db_write_lock, transact
from globaleaks.rekeying import release_tip_files, use_tip_files
from globaleaks.rest import errors, requests
from globaleaks.sessions import Sessions
from globaleaks.state import State
from globaleaks.transactions import db_complete_report_key_copies
from globaleaks.utils.antivirus import enqueue_antivirus_scan, enqueue_tip_files_for_rescan, get_av_result, prepare_file_download, serialize_files_metadata_csv
from globaleaks.utils.crypto import GCE, sha256, sha512
from globaleaks.utils.fs import directory_traversal_check
from globaleaks.utils.templating import Templating, mail_uses_smtp2
from globaleaks.utils.utility import datetime_now, datetime_null, datetime_never, get_expiration
from globaleaks.utils.websocket import db_push_report_update
from globaleaks.utils.json import JSONEncoder
from globaleaks.models.config import db_get_config_variable
from io import BytesIO
from globaleaks.utils.securetempfile import SecureTemporaryFile
from globaleaks.utils.zipstream import ZipStream
from globaleaks.handlers.whistleblower.wbtip import db_file_is_masked

@transact
def get_report_audit_log(session, tid, user_id, itip_id):
    _, rtip, _ = db_access_rtip(session, tid, user_id, itip_id)

    return db_get_report_audit_log(session, tid, itip_id), rtip.crypto_tip_prv_key


def db_notify_grant_access(session, user):
    """
    Transaction for the creation of notifications related to grant of access to report
    :param session: An ORM session
    :param user: A user to which send the notification
    """
    notif = State.tenants[user.tid].cache.notification
    if (notif and not notif.enable_receiver_notification_emails) or not user.notification:
        return

    data = {
        'type': 'tip_access'
    }

    data['user'] = serialize_user(session, user, user.language)
    data['node'] = db_admin_serialize_node(session, user.tid, user.language)

    data['notification'] = db_get_notification(session, user.tid, user.language)

    subject, body = Templating().get_mail_subject_and_body(data)

    session.add(models.Mail({
        'address': data['user']['mail_address'],
        'subject': subject,
        'body': body,
        'tid': user.tid,
        'secondary_smtp': mail_uses_smtp2(data['notification'], data['type'])
    }))


def db_grant_tip_access(session, tid, user_session, itip, rtip, receiver_id, tip_keys=None):
    """
    Transaction for granting a user access to a report

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_session: A user session
    :param itip: An itip on which to perform operation
    :param rtip: An rtip on which to perform operation
    :param receiver_id: A user ID of the the user to which grant access to the report
    :param tip_keys: The copies of the key of the report decrypted (see with_tip_key)
    """
    user_cc = user_session.cc

    existing = session.query(models.ReceiverTip).filter(models.ReceiverTip.receiver_id == receiver_id,
                                                        models.ReceiverTip.internaltip_id == itip.id).one_or_none()

    if existing:
        return None, None

    new_receiver = db_get(session,
                          models.User,
                          (models.User.tid == tid,
                           models.User.id == receiver_id,
                           models.User.role == 'receiver',
                           models.User.enabled.is_(True)))

    if itip.crypto_tip_pub_key and not new_receiver.crypto_pub_key:
        # Access to encrypted submissions could be granted only if the recipient is fully activated with encryption keys
        return None, None

    _tip_key = b''
    if itip.crypto_tip_pub_key:
        if tip_keys is not None:
            _tip_key = db_tip_key(tip_keys, rtip.crypto_tip_prv_key)
        else:
            # The grants of many reports at once (see recipient.perform_tips_operation) and the
            # ones of the clone of a user decrypt the key here
            _tip_key = GCE.asymmetric_decrypt_b64(user_cc, rtip.crypto_tip_prv_key)

        if not GCE.check_public_key(_tip_key, itip.crypto_tip_pub_key):
            raise ValueError("The key of the report does not match its public key")

        _tip_key = GCE.asymmetric_encrypt(new_receiver.crypto_pub_key, _tip_key)

    new_rtip = db_create_receivertip(session, new_receiver, itip, _tip_key)
    new_rtip.new = False
    if itip.deprecated_crypto_files_pub_key:
        _files_key = GCE.asymmetric_decrypt_b64(user_cc, rtip.deprecated_crypto_files_prv_key)
        new_rtip.deprecated_crypto_files_prv_key = GCE.asymmetric_encrypt_b64(new_receiver.crypto_pub_key, _files_key)

    wbfiles = session.query(models.WhistleblowerFile) \
                     .filter(models.WhistleblowerFile.receivertip_id == rtip.id)

    for wbfile in wbfiles:
        wf = models.WhistleblowerFile()
        wf.internalfile_id = wbfile.internalfile_id
        wf.receivertip_id = new_rtip.id
        wf.new = False
        session.add(wf)

    return new_receiver, new_rtip


def db_revoke_tip_access(session, tid, user_id, itip, receiver_id):
    """
    Transaction for revoking a user access to a report

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_id: A user ID of the user performing the operation
    :param itip: An itip on which to perform operation
    :param receiver_id: A user ID of the the user to which revoke access to the report
    """
    # Access is revoked within the tenant of the operator only: on a transmitted report neither
    # tenant removes the recipients of the other
    rtip = session.query(models.ReceiverTip) \
        .filter(models.ReceiverTip.internaltip_id == itip.id,
                models.ReceiverTip.receiver_id == receiver_id,
                models.User.id == models.ReceiverTip.receiver_id,
                models.User.tid == tid).one_or_none()

    if rtip is None:
        return False

    session.delete(rtip)

    # The keys of the reports kept by the sessions of the user are removed
    # with the access: they would not be used, being of a report it has no
    # longer access to, and are not kept. They are removed once the access
    # is: a listing reading the database before would keep them again
    event.listen(session, 'after_commit', lambda _: Sessions.remove_tip_keys(receiver_id), once=True)

    return True


@transact
def _grant_tip_access(session, tid, user_session, itip_id, receiver_id, tip_keys=None):
    user_id = user_session.user_id

    db_write_lock(session)

    log_data = {
        'recipient_id': receiver_id
    }

    user, rtip, itip = db_access_rtip(session, tid, user_id, itip_id)

    if user_id == receiver_id or not user_session.permissions.can_grant_access_to_reports:
        raise errors.ForbiddenOperation

    new_receiver, _ = db_grant_tip_access(session, tid, user_session, itip, rtip, receiver_id, tip_keys)
    if new_receiver:
        db_notify_grant_access(session, new_receiver)
        db_push_report_update(session, itip.id, user_id)
        db_log(session, tid=tid, type='grant_access', user_id=user_id, object_id=itip.id, data=log_data)


def grant_tip_access(tid, user_session, itip_id, receiver_id):
    """
    Perform _grant_tip_access with the key of the report, decrypted before (see with_tip_key)
    """
    return with_tip_key(tid, 'receiver', user_session.user_id, itip_id, user_session.cc, _grant_tip_access, tid, user_session, itip_id, receiver_id)


@transact
def revoke_tip_access(session, tid, user_session, itip_id, receiver_id):
    user_id = user_session.user_id

    log_data = {
        'recipient_id': receiver_id
    }

    user, rtip, itip = db_access_rtip(session, tid, user_id, itip_id)

    if user_id == receiver_id or not user_session.permissions.can_grant_access_to_reports:
        raise errors.ForbiddenOperation

    db_push_report_update(session, itip.id, user_id)

    if db_revoke_tip_access(session, tid, user, itip, receiver_id):
        db_log(session, tid=tid, type='revoke_access', user_id=user_id, object_id=itip.id, data=log_data)


@transact
def _transfer_tip_access(session, tid, user_session, itip_id, receiver_id, tip_keys=None):
    user_id = user_session.user_id

    db_write_lock(session)

    log_data = {
        'recipient_id': receiver_id
    }

    user, rtip, itip = db_access_rtip(session, tid, user_id, itip_id)
    if user_id == receiver_id or not user_session.permissions.can_transfer_access_to_reports:
        raise errors.ForbiddenOperation

    new_receiver, _ = db_grant_tip_access(session, tid, user_session, itip, rtip, receiver_id, tip_keys)
    if new_receiver:
        db_push_report_update(session, itip.id, user_id)

        if not db_revoke_tip_access(session, tid, user, itip, user_id):
            raise errors.ForbiddenOperation

        db_notify_grant_access(session, new_receiver)
        db_log(session, tid=tid, type='transfer_access', user_id=user_id, object_id=itip.id, data=log_data)


def transfer_tip_access(tid, user_session, itip_id, receiver_id):
    """
    Perform _transfer_tip_access with the key of the report, decrypted before (see with_tip_key)
    """
    return with_tip_key(tid, 'receiver', user_session.user_id, itip_id, user_session.cc, _transfer_tip_access, tid, user_session, itip_id, receiver_id)


def db_get_ttl(session, orm_object_model, orm_object_id):
    """
    Transaction for retrieving the data retention

    :param session: An ORM session
    :param orm_object_model: An ORM object type
    :param orm_object_id: The ORM object id
    """
    # we exploit the fact that we have the same "tip_timetolive" name in
    # the SubmissionSubStatus, SubmissionStatus and Context tables
    row = (
        session.query(orm_object_model.tip_timetolive)
        .filter(orm_object_model.id == orm_object_id)
        .one_or_none()
    )

    # row is either a tuple-like result (ttl,) or None
    return row[0] if row and row[0] is not None else 365


def db_recalculate_data_retention(session, itip, report_reopen_request):
    """
    Transaction for recaulating the data retention after a status change

    :param session: An ORM session
    :param itip: The internaltip ORM object
    """
    prev_expiration_date = itip.expiration_date
    if report_reopen_request:
        # use the context-defined data retention
        ttl = db_get_ttl(session, models.Context, itip.context_id)
        if ttl > 0:
            itip.expiration_date = get_expiration(ttl)
        else:
            itip.expiration_date = datetime_never()
    elif itip.status == "closed" and itip.substatus is not None:
        ttl = db_get_ttl(session, models.SubmissionSubStatus, itip.substatus)
        if ttl > 0:
            itip.expiration_date = get_expiration(ttl)

    return prev_expiration_date, itip.expiration_date


def db_update_submission_status(session, tid, user_id, itip, status_id, substatus_id=None):
    """
    Transaction for registering a change of status of a submission

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_id: A user ID of the user changing the state
    :param itip:  The ID of the submission
    :param status_id:  The new status ID
    :param substatus_id: A new substatus ID
    """
    if status_id == 'new':
        return

    db_get(session,
           models.SubmissionStatus,
           (models.SubmissionStatus.tid == tid,
            models.SubmissionStatus.id == status_id))

    if substatus_id:
        db_get(session,
               models.SubmissionSubStatus,
               (models.SubmissionSubStatus.tid == tid,
                models.SubmissionSubStatus.submissionstatus_id == status_id,
                models.SubmissionSubStatus.id == substatus_id))

    report_close_request = itip.status != "closed" and status_id == "closed"
    report_reopen_request = itip.status == "closed" and status_id == "opened"

    itip.status = status_id
    itip.substatus = substatus_id or None

    log_data = {
      'status': itip.status,
      'substatus': itip.substatus
    }

    db_log(session, tid=tid, type='update_report_status', user_id=user_id, object_id=itip.id, data=log_data)

    if report_close_request:
        itip.reminder_date = datetime_never()

    prev_expiration_date, currect_expiration_date = db_recalculate_data_retention(session, itip, report_reopen_request)

    if prev_expiration_date != itip.expiration_date:
       log_data = {
           'prev_expiration_date': int(datetime.timestamp(prev_expiration_date)),
           'curr_expiration_date': int(datetime.timestamp(itip.expiration_date))
       }

       db_log(session, tid=tid, type='update_report_expiration', user_id=user_id, object_id=itip.id, data=log_data)


def db_update_temporary_redaction(session, tid, user_id, redaction, redaction_data):
    """
    Update the redaction data of a tip

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_id: A user ID of the user changing the state
    :param redaction: The redaction to be updated
    :param redaction_data: The updated redaction data
    """
    new_temporary_redaction = get_new_temporary_redaction(redaction_data['temporary_redaction'], redaction.permanent_redaction)

    log_data = {
        'redaction_id': redaction.id,
        'old_temporary_redaction': redaction.temporary_redaction,
        'new_temporary_redaction': new_temporary_redaction
    }

    db_log(session, tid=tid, type='update_redaction', user_id=user_id, object_id=redaction.internaltip_id, data=log_data)

    if len(new_temporary_redaction) == 0 and (not redaction.permanent_redaction or len(redaction.permanent_redaction) == 0):
        session.delete(redaction)
    else:
        redaction.temporary_redaction = new_temporary_redaction
        redaction.update_date = datetime.now()


def redact_content(content, ranges, character='0x2588'):
    # The redaction ranges are produced by the client from
    # textarea.selectionStart/selectionEnd, which are UTF-16 code-unit offsets.
    # Operate on UTF-16 code units here too, otherwise any astral character
    # (U+10000+, e.g. emoji) before a range would shift the applied mask and
    # leak the leading character(s) of the redacted value (the redaction is
    # destructive, so the mis-masked string becomes the only stored copy).
    mask = chr(int(character[2:], 16)).encode('utf-16-le')
    data = content.encode('utf-16-le')
    result = [data[i:i + 2] for i in range(0, len(data), 2)]
    length = len(result)

    normalized = []
    for r in ranges if isinstance(ranges, list) else []:
        # Ignore range elements that are not mappings: the stored value comes
        # from a JSON column with no descriptor, so a malformed redaction could
        # otherwise carry a non-dict element (e.g. an int, string or list) and
        # crash this consumption path for every non-privileged co-recipient.
        if not isinstance(r, dict):
            continue

        start, end = r.get('start', 0), r.get('end', 0)

        # Ignore ranges that are not expressed as plain integers (e.g. floats,
        # None or the '-inf'/'inf' sentinels used for file redactions) and clamp
        # the bounds to the actual content length so that a stored range can
        # never drive an allocation larger than the content itself.
        if isinstance(start, bool) or isinstance(end, bool) or \
                not isinstance(start, int) or not isinstance(end, int):
            continue

        start = max(0, min(start, length))
        end = max(0, min(end + 1, length))

        if start < end:
            normalized.append((start, end))

    for start, end in sorted(normalized):
        result[start:end] = [mask] * (end - start)

    return b''.join(result).decode('utf-16-le', 'replace')


def db_redact_data(session, tid, user_id, redaction, temporary_redaction, permanent_redaction):
    """
    Transaction for updating redaction data

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: The user ID of the user performing the operation
    :param redaction: Object used to update mask in database
    :param temporary_redaction: new permanent ranges that to be marked
    :param permanent_redaction: existing temporary ranges that are marked
    """
    log_data = {
        'redaction_id': redaction.id,
        'old_temporary_redaction': redaction.temporary_redaction,
        'new_temporary_redaction': temporary_redaction,
        'old_permanent_redaction': redaction.permanent_redaction,
        'new_permanent_redaction': permanent_redaction,
    }

    db_log(session, tid=tid, type='update_redaction', user_id=user_id, object_id=redaction.internaltip_id, data=log_data)

    redaction.temporary_redaction = temporary_redaction
    redaction.permanent_redaction = permanent_redaction
    redaction.update_date = datetime.now()


def validate_ranges(current_mask, new_mask):
    for new_range in new_mask:
        new_start, new_end = new_range['start'], new_range['end']
        is_within = False

        for current_range in current_mask:
            current_start, current_end = current_range['start'], current_range['end']
            if current_start <= new_start <= new_end <= current_end:
                is_within = True
                break

        if not is_within:
            return False

    return True


def merge_and_sort_ranges(list1, list2):
    """
    Merge the ranges of two lists, in whatever order they are given: a range
    preceding the one it follows in a request was lost, and its content was
    neither masked nor redacted
    """
    combined_ranges = sorted((dict(x) for x in list1 + list2), key=lambda x: x['start'])
    if not combined_ranges:
        return []

    merged_ranges = []
    current_range = combined_ranges[0]

    for range_item in combined_ranges[1:]:
        if range_item['start'] <= current_range['end'] + 1:
            current_range['end'] = max(current_range['end'], range_item['end'])
        else:
            merged_ranges.append(current_range)
            current_range = range_item

    merged_ranges.append(current_range)

    return merged_ranges


def get_new_temporary_redaction(current_mask, new_mask):
    result = []

    # Add the current mask ranges to the result list
    for range_ in current_mask:
        result.append(range_)

    # Iterate through the new mask ranges and remove overlapping ranges
    for new_range in new_mask:
        new_start, new_end = new_range['start'], new_range['end']
        updated_result = []

        # Check for overlaps with each range in the current mask
        for current_range in result:
            current_start, current_end = current_range['start'], current_range['end']

            # Case 1: No overlap, keep the current range
            if new_end < current_start or new_start > current_end:
                updated_result.append(current_range)

            # Case 2: Overlap, split the current range into two if needed
            else:
                if new_start > current_start:
                    updated_result.append({'start': current_start, 'end': new_start - 1})
                if new_end < current_end:
                    updated_result.append({'start': new_end + 1, 'end': current_end})

        result = updated_result

    return merge_and_sort_ranges(result, [])


def db_stored_redaction(redaction):
    """
    The ranges of a redaction as stored, read by the transaction changing them

    The report read by the request before the transaction is not considered:
    another redaction may have been applied meanwhile, and the content and
    the ranges of that copy written back would undo it.
    """
    return {
        'temporary_redaction': copy.deepcopy(redaction.temporary_redaction or []),
        'permanent_redaction': copy.deepcopy(redaction.permanent_redaction or [])
    }


def db_stored_content(itip, content, tip_prv_key, parse=False):
    """
    A content of a report as stored, read by the transaction redacting it (see db_stored_redaction)
    """
    if itip.crypto_tip_pub_key:
        content = GCE.content_decrypt_b64(tip_prv_key, content).decode()
        return json.loads(content) if parse else content

    return copy.deepcopy(content)


def db_redact_comment(session, tid, user_id, itip_id, redaction, redaction_data, tip_data, tip_prv_key=None):
    current_masked_data = db_stored_redaction(redaction)

    if not validate_ranges(current_masked_data['temporary_redaction'], redaction_data['permanent_redaction']):
        return

    new_temporary_redaction = get_new_temporary_redaction(current_masked_data['temporary_redaction'],
                                                          redaction_data['permanent_redaction'])

    new_permanent_redaction = merge_and_sort_ranges(current_masked_data['permanent_redaction'],
                                                    redaction_data['permanent_redaction'])

    comment = session.get(models.Comment, redaction.reference_id)
    if comment is None:
        return

    db_redact_data(session, tid, user_id, redaction, new_temporary_redaction, new_permanent_redaction)

    content = redact_content(db_stored_content(itip_id, comment.content, tip_prv_key), new_permanent_redaction)

    # The comments of a report without a key are stored in clear
    if itip_id.crypto_tip_pub_key:
        content = GCE.content_encrypt_b64(itip_id.crypto_tip_pub_key, content, tip_prv_key)

    comment.content = content


def db_redact_answers(answers, redaction, ranges=None, depth=0):
    """
    Redact the answer a redaction refers to

    :return: True if the answer has been found and redacted
    """
    if depth >= MAX_ANSWERS_DEPTH:
        return False

    if ranges is None:
        ranges = redaction.permanent_redaction

    for key in answers:
        if not re.match(requests.uuid_regexp, key) or \
                not isinstance(answers[key], list):
            continue

        for answer in answers[key]:
            if 'value' in answer:
                if key == redaction.reference_id and answer['index'] == redaction.entry:
                    answer['value'] = redact_content(answer['value'], ranges)
                    return True
            elif db_redact_answers(answer, redaction, ranges, depth + 1):
                return True

    return False


def db_redact_whistleblower_identities(whistleblower_identities, redaction, ranges=None, character='0x2588', depth=0):
    # The identity is stored/extracted as a fieldgroup answer keyed by field id
    # and, unlike questionnaire answers, is not indexed at read time; it is
    # therefore matched by reference id only (never by entry/index). The write
    # path masks it destructively with the permanent redaction; the consumption
    # path passes the temporary redaction and the lighter mask character.
    #
    # Returns True if the identity field has been found and redacted.
    if depth >= MAX_ANSWERS_DEPTH:
        return False

    if ranges is None:
        ranges = redaction.permanent_redaction

    for key in whistleblower_identities:
        # The identity entry carries, besides the answers of the identity
        # fields, scalar keys of its own (e.g. 'required_status', 'index'):
        # only the lists of answer entries are traversed, or a string value
        # would be iterated character by character and indexed as a mapping.
        if not isinstance(whistleblower_identities[key], list):
            continue
        for whistleblower_identity in whistleblower_identities[key]:
            if not isinstance(whistleblower_identity, dict):
                continue
            if 'value' in whistleblower_identity:
                if key == redaction.reference_id:
                    whistleblower_identity['value'] = redact_content(whistleblower_identity['value'], ranges, character)
                    return True
            elif db_redact_whistleblower_identities(whistleblower_identity, redaction, ranges, character, depth + 1):
                return True

    return False


def db_redact_answers_recursively(session, tid, user_id, itip_id, redaction, redaction_data, tip_data, tip_prv_key=None):
    current_masked_data = db_stored_redaction(redaction)

    if not validate_ranges(current_masked_data['temporary_redaction'], redaction_data['permanent_redaction']):
        return

    index = next((i for i, q in enumerate(tip_data['questionnaires'])
                  if redaction.reference_id in json.dumps(q['answers'])), None)
    if index is None:
        return

    new_temporary_redaction = get_new_temporary_redaction(current_masked_data['temporary_redaction'],
                                                          copy.deepcopy(redaction_data['permanent_redaction']))

    new_permanent_redaction = merge_and_sort_ranges(current_masked_data['permanent_redaction'],
                                                    redaction_data['permanent_redaction'])

    itip_answers = session.query(models.InternalTipAnswers) \
                          .filter_by(internaltip_id=itip_id.id) \
                          .order_by(models.InternalTipAnswers.creation_date.asc()) \
                          .offset(index).limit(1).one_or_none()

    if itip_answers is None:
        return

    answers = db_stored_content(itip_id, itip_answers.answers, tip_prv_key, True)
    index_answers(answers)

    # The ranges become permanent only if the content has been redacted: a
    # mask turned into a deletion that never happened would show the content
    if not db_redact_answers(answers, redaction, new_permanent_redaction):
        return

    db_redact_data(session, tid, user_id, redaction, new_temporary_redaction, new_permanent_redaction)

    _content = answers

    if itip_id.crypto_tip_pub_key:
        _content = GCE.content_encrypt_b64(itip_id.crypto_tip_pub_key, json.dumps(_content, cls=JSONEncoder).encode(), tip_prv_key)

    itip_answers.answers = _content


def db_redact_whistleblower_identity(session, tid, user_id, itip_id, redaction, redaction_data, tip_data, tip_prv_key=None):
    current_masked_data = db_stored_redaction(redaction)

    if not validate_ranges(current_masked_data['temporary_redaction'], redaction_data['permanent_redaction']):
        return

    # The identity may be missing, or not disclosed to the recipients
    if not isinstance(tip_data['data'].get('whistleblower_identity'), dict):
        return

    itip_whistleblower_identity = session.query(models.InternalTipData) \
                        .filter_by(internaltip_id=itip_id.id,
                                   key='whistleblower_identity').first()
    if itip_whistleblower_identity is None:
        return

    whistleblower_identity = db_stored_content(itip_id, itip_whistleblower_identity.value, tip_prv_key, True)

    # As at its reading (see decrypt_tip, issue #2612)
    if isinstance(whistleblower_identity, list):
        whistleblower_identity = whistleblower_identity[0]

    if not isinstance(whistleblower_identity, dict):
        return

    new_temporary_redaction = get_new_temporary_redaction(current_masked_data['temporary_redaction'],
                                                          copy.deepcopy(redaction_data['permanent_redaction']))

    new_permanent_redaction = merge_and_sort_ranges(current_masked_data['permanent_redaction'],
                                                    redaction_data['permanent_redaction'])

    # As for the answers: no content redacted, no range made permanent
    if not db_redact_whistleblower_identities(whistleblower_identity, redaction, new_permanent_redaction):
        return

    db_redact_data(session, tid, user_id, redaction, new_temporary_redaction, new_permanent_redaction)

    _content = whistleblower_identity
    if itip_id.crypto_tip_pub_key:
        _content = GCE.content_encrypt_b64(itip_id.crypto_tip_pub_key, json.dumps(_content, cls=JSONEncoder).encode(), tip_prv_key)

    itip_whistleblower_identity.value = _content


@transact
def update_tip_submission_status(session, tid, user_id, rtip_id, status_id, substatus_id):
    """
    Transaction for registering a change of status of a submission

    :param session: An ORM session
    :param tid: The tenant ID
    :param user_id: A user ID of the user changing the state
    :param rtip_id: The ID of the rtip accessed by the user
    :param status_id:  The new status ID
    :param substatus_id: A new substatus ID
    """
    _, rtip, itip = db_access_rtip(session, tid, user_id, rtip_id)
    db_enforce_report_ownership(tid, itip)

    if itip.status != status_id or itip.substatus != substatus_id:
        itip.update_date = rtip.last_access = datetime_now()
        db_push_report_update(session, itip.id, user_id)

    # send mail notification to all users with access to the report excluding <user_id>
    for user in session.query(models.User) \
                       .filter(models.User.id == models.ReceiverTip.receiver_id,
                               models.ReceiverTip.internaltip_id == itip.id,
                               models.ReceiverTip.receiver_id != user_id,
                               models.ReceiverTip.last_notification < models.ReceiverTip.last_access):
        # imported here: the whistleblower module imports this one
        from globaleaks.handlers.whistleblower.wbtip import db_notify_report_update  # noqa: PLC0415
        db_notify_report_update(session, user, rtip, itip)

    db_update_submission_status(session, tid, user_id, itip, status_id, substatus_id)


def db_access_rtip(session, tid, user_id, itip_id):
    """
    Transaction retrieving an rtip and performing basic access checks

    :param session: An ORM session
    :param tid: A tenant ID of the user
    :param user_id: A user ID
    :param itip_id: the requested rtip ID
    :return: A model requested
    """
    user, rtip, itip = db_get(session,
                              (models.User, models.ReceiverTip, models.InternalTip),
                              (models.User.id == user_id,
                               models.User.tid == tid,
                               models.InternalTip.id == itip_id,
                               models.ReceiverTip.receiver_id == models.User.id,
                               models.ReceiverTip.internaltip_id == models.InternalTip.id))

    # A request is read by the site it is filed on, which decides it, and by the site that filed it,
    # which follows it
    if itip.type == 'request' and tid != itip.tid and \
            db_get_request_source_tid(session, itip) != tid:
        raise errors.ForbiddenOperation

    return user, rtip, itip


def db_access_rfile(session, tid, user_id, rfile_id):
    """
    Transaction retrieving an rfile and performing basic access checks

    :param session: An ORM session
    :param tid: A tenant ID of the user
    :param user_id: A user ID
    :param rfile_id: the requested rfile ID
    :return: A model requested
    """
    # The receivertip is the access across tenants on a transmitted report. A public file is
    # accessible to every recipient, an internal one to the recipients of the author's tenant, a
    # personal one to its author
    author = aliased(models.User)

    return (
        session.query(models.ReceiverFile)
        .join(
            models.ReceiverTip,
            models.ReceiverTip.internaltip_id == models.ReceiverFile.internaltip_id
        )
        .join(
            models.User,
            models.User.id == models.ReceiverTip.receiver_id
        )
        .filter(
            models.ReceiverFile.id == rfile_id,
            models.ReceiverTip.receiver_id == user_id,
            models.User.tid == tid,
            or_(
                models.ReceiverFile.visibility == 0,
                models.ReceiverFile.author_id == user_id,
                and_(
                    models.ReceiverFile.visibility == 1,
                    models.ReceiverFile.author_id.in_(
                        session.query(author.id).filter(author.tid == tid)
                    )
                )
            )
        )
        .one_or_none()
    )


@transact
def _register_rfile_on_db(session, tid, user_id, itip_id, uploaded_file, tip_keys=None):
    """
    Register a file on the database

    :param session: An ORM session
    :param tid: A tenant id
    :param itip_id: A id of the rtip on which attaching the file
    :param uploaded_file: A file to be attached
    :return: A descriptor of the file
    """
    # The visibility is a parameter of the upload, missing or of any value
    visibility = uploaded_file['visibility']
    if isinstance(visibility, bytes):
        visibility = visibility.decode(errors='replace')

    if visibility not in ('public', 'internal', 'personal'):
        raise errors.InputValidationError

    db_write_lock(session)

    rtip, itip = session.query(models.ReceiverTip, models.InternalTip) \
                        .filter(models.InternalTip.id == itip_id,
                                models.ReceiverTip.receiver_id == user_id,
                                models.ReceiverTip.internaltip_id == models.InternalTip.id,
                                models.User.id == user_id,
                                models.User.tid == tid).one()

    rtip.last_access = datetime_now()
    if visibility == 'public':
        itip.update_date = rtip.last_access

    if visibility != 'personal':
        db_push_report_update(session, itip.id, user_id)

    if itip.crypto_tip_pub_key:
        # Encrypted in a copy: the transaction may be performed again
        uploaded_file = dict(uploaded_file)
        tip_prv_key = db_tip_key(tip_keys, rtip.crypto_tip_prv_key)
        for k in ['name', 'description', 'type', 'size', 'hash_sha256', 'hash_sha512']:
            if k == 'size':
                uploaded_file[k] = str(uploaded_file[k])
            uploaded_file[k] = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, uploaded_file[k], tip_prv_key)

    new_file = models.ReceiverFile()
    new_file.id = uploaded_file['filename']
    new_file.author_id = user_id
    new_file.name = uploaded_file['name']
    new_file.description = uploaded_file['description']
    new_file.content_type = uploaded_file['type']
    new_file.size = uploaded_file['size']
    new_file.internaltip_id = itip.id
    new_file.visibility = visibility
    new_file.hash_sha256 = uploaded_file['hash_sha256']
    new_file.hash_sha512 = uploaded_file['hash_sha512']

    session.add(new_file)

    db_log(session, tid=tid, type='upload_file', user_id=user_id, object_id=itip.id, data={'file_id': new_file.id})

    return serializers.serialize_rfile(session, new_file), itip.crypto_tip_pub_key


def register_rfile_on_db(tid, user_id, itip_id, uploaded_file, user_cc=None):
    """
    Perform _register_rfile_on_db with the key of the report, decrypted in a thread (see with_tip_key)
    """
    return with_tip_key(tid, 'receiver', user_id, itip_id, user_cc, _register_rfile_on_db, tid, user_id, itip_id, uploaded_file)


def db_get_rtip(session, tid, user_id, itip_id, language, user_cc=None):
    """
    Transaction retrieving an rtip

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: A user ID of the user opening the submission
    :param itip_id: An itip ID to accessed
    :param language: A language to be used for the serialization
    :param user_cc: The private key of the user, completing the copies of the key of the report
    :return:  The serialized descriptor of the rtip
    """
    # Under the write lock the key of the report and its content are read
    # consistently, and never in the middle of an upgrade of the key
    db_write_lock(session)

    _, rtip, itip = db_access_rtip(session, tid, user_id, itip_id)

    db_complete_report_key_copies(session, itip, rtip.crypto_tip_prv_key, user_cc)

    updated = rtip.access_date != datetime_null() and rtip.last_access < itip.update_date

    rtip.last_access = datetime_now()
    if rtip.access_date == datetime_null():
        rtip.access_date = rtip.last_access

    # The reminder belongs to the owning tenant: a read from the other side of a transmission does
    # not resolve it
    if itip.is_owned_by(tid) and \
            itip.reminder_date < rtip.last_access:
        itip.reminder_date = datetime_never()

    # A transmitted report is opened by the recipients of the receiving tenant only; the sender
    # reads that in the status
    if itip.status == 'new' and itip.is_owned_by(tid):
        itip.update_date = rtip.last_access
        db_update_submission_status(session, tid, user_id, itip, 'opened')
        db_push_report_update(session, itip.id, user_id)

    db_log(session, tid=tid, type='access_report', user_id=user_id, object_id=itip.id)

    report = serializers.serialize_rtip(session, itip, rtip, language)
    report['updated'] = updated
    if itip.crypto_tip_pub_key and not rtip.crypto_tip_prv_key:
        request_data = report.get('data', {}).get('request')
        report['data'] = {}
        if request_data:
            report['data']['request'] = request_data
        report['label'] = ''
        for questionnaire in report['questionnaires']:
            questionnaire['answers'] = {}

    from globaleaks.handlers import exchange  # noqa: PLC0415

    # presented on the channel the reader's site knows the exchange by
    report['context_id'] = exchange.db_get_presented_context_id(session, tid, itip)

    presented = session.get(models.Context, report['context_id'])
    if presented is not None:
        report['context_name'] = models.get_localized_values({}, presented,
                                                             ['name'], language)['name']

    # allow_transmission is the authorization of a request; whether the report can be handed over is
    # computed
    report['can_communicate'] = exchange.db_can_communicate_report(session, tid, itip)

    # Decided by the site the request is filed on, never by the asking one; the recipient that
    # composed it never grants it
    report['can_decide_request'] = itip.type == 'request' and \
        itip.tid == tid and \
        itip.operator_id != user_id

    # The receipt stays valid until the whistleblower replaces it with one of their own
    if itip.type == 'request':
        report['receipt_valid'] = db_receipt_is_valid(session, itip)

    return report, rtip.crypto_tip_prv_key


@transact
def get_rtip(session, tid, user_id, itip_id, language, user_cc=None):
    """
    Transaction retrieving an rtip

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: A user ID of the user opening the submission
    :param itip_id: An itip ID to accessed
    :param language: A language to be used for the serialization
    :param user_cc: The private key of the user, completing the copies of the key of the report
    :return:  The serialized descriptor of the rtip
    """
    return db_get_rtip(session, tid, user_id, itip_id, language, user_cc)


def redact_answers(answers, redactions, depth=0):
    if depth >= MAX_ANSWERS_DEPTH:
        return

    for key in answers:
        if not re.match(requests.uuid_regexp, key) or \
                not isinstance(answers[key], list):
            continue

        for answer in answers[key]:
            if 'value' in answer:
                for redaction in redactions:
                    if key == redaction.reference_id and answer['index'] == redaction.entry:
                        answer['value'] = redact_content(answer['value'], redaction.temporary_redaction, '0x2591')
            else:
                redact_answers(answer, redactions, depth + 1)


def mask_report_files(report, masked_ids, hide_name=True):
    """
    Flag as masked the files referenced by an active masking so that the client
    renders a placeholder and download/export of their content is blocked. The
    file name is hidden from viewers not entitled to mask/redact (and the
    whistleblower); recipients holding the permission keep seeing it, otherwise
    they could not tell what has been masked nor decide to unmask it.

    :param report: A serialized (and decrypted) report
    :param masked_ids: The set of file reference ids that are masked
    :param hide_name: Whether the file name must be masked as well
    """
    for f in report.get('wbfiles', []):
        if f.get('ifile_id', f.get('id')) in masked_ids:
            if hide_name:
                f['name'] = chr(0x2591) * len(f['name'])
            f['masked'] = True

    for f in report.get('rfiles', []):
        if f.get('id') in masked_ids:
            if hide_name:
                f['name'] = chr(0x2591) * len(f['name'])
            f['masked'] = True


def db_user_can_bypass_masking(session, user_id):
    # Viewers holding the masking/redaction permission read unmasked content to
    # moderate it; a missing user record (the whistleblower) is never privileged.
    user = session.get(models.User, user_id)
    if user is None:
        return False

    return user.has_permission('can_mask_information') or \
        user.has_permission('can_redact_information')


@transact
def redact_report(session, user_session, report, enforce=False):
    # The answers of a report without a key are not indexed at their reading,
    # as the ones decrypted are (see decrypt_tip): every reader needs the index,
    # also the ones holding the permission to redact, to refer to an answer
    for q in report['questionnaires']:
        index_answers(q['answers'])

    redactions = session.query(models.Redaction).filter(models.Redaction.internaltip_id == report['id']).all()

    if not len(redactions):
        return report

    # Text content (answers, identity and comments) is masked only for viewers
    # without the masking/redaction permission (recipients without it and the
    # whistleblower); the content of a masked file is instead never downloadable
    # by anyone, so masked files are flagged and their name is hidden for everyone.
    # An export or a transmission enforces the redactions regardless of the viewer's permission.
    privileged = not enforce and db_user_can_bypass_masking(session, user_session.user_id)

    if not privileged:
        redactions_by_reference_id = {}
        for redaction in redactions:
            redactions_by_reference_id.setdefault(redaction.reference_id, []).append(redaction)

        for q in report['questionnaires']:
            redact_answers(q['answers'], redactions)

        # The whistleblower identity is extracted from the questionnaire answers
        # and not indexed, so it is masked by its own reference-id-only traversal.
        identity = report.get('data', {}).get('whistleblower_identity')
        if isinstance(identity, dict):
            for redaction in redactions:
                db_redact_whistleblower_identities(identity, redaction, redaction.temporary_redaction, '0x2591')

        for comment in report['comments']:
            # Apply every redaction targeting the comment, not just the first:
            # redact_content is length-preserving, so the masks compose.
            for redaction in redactions_by_reference_id.get(comment['id'], []):
                comment['content'] = redact_content(comment['content'], redaction.temporary_redaction, '0x2591')

    mask_report_files(report, {r.reference_id for r in redactions if r.entry == '0'}, hide_name=not privileged)

    return report


def db_delete_itip(session, itip_id):
    """
    Transaction for deleting a submission

    :param session: An ORM session
    :param itip_id: A submission ID
    """
    db_del(session, models.InternalTip, models.InternalTip.id == itip_id)


def db_receipt_is_valid(session, itip):
    """
    Check whether the receipt handed over on a request is still valid

    :param session: An ORM session
    :param itip: The internaltip of the request
    :return: True when the receipt still grants the access to the report
    """
    transmitted = session.query(models.InternalTip) \
                       .join(models.InternalTipTransmission,
                             models.InternalTipTransmission.transmitting_internaltip_id == models.InternalTip.id) \
                       .filter(models.InternalTipTransmission.internaltip_id == itip.id) \
                       .one_or_none()

    return transmitted is not None and transmitted.receipt_change_needed


def db_get_request_source_tid(session, itip):
    data = session.query(models.InternalTipData) \
                  .filter(models.InternalTipData.internaltip_id == itip.id,
                          models.InternalTipData.key == 'request') \
                  .one_or_none()
    if data is None:
        return None

    try:
        return int(data.value.get('source_tid'))
    except (AttributeError, TypeError, ValueError):
        return None


def db_enforce_report_ownership(tid, itip):
    """
    Confine the operations on a report to the recipients of the tenant it
    """
    if not itip.is_owned_by(tid):
        raise errors.ForbiddenOperation
def datetime_from_timestamp_ms(value, maximum=None):
    """
    Return the date of a timestamp in milliseconds sent with a request

    :param value: The value sent with the request
    :param maximum: The timestamp in seconds that longer ones are limited to
    :return: A datetime
    """
    # What is not a number or is not a date is an error of who sends it
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise errors.InputValidationError

    try:
        value = value / 1000
        if maximum is not None:
            value = min(value, maximum)

        return datetime.fromtimestamp(value)
    except (ValueError, OverflowError, OSError):
        raise errors.InputValidationError


def db_postpone_expiration(session, itip, expiration_date):
    """
    Transaction for postponing the expiration of a submission

    :param session: An ORM session
    :param itip: A submission model to be postponed
    :param expiration_date: The date timestamp to be set in milliseconds
    """
    policy = db_get_ttl(session, models.Context, itip.context_id)

    expiration_date = datetime_from_timestamp_ms(expiration_date)

    # Enable to anticipate but not before 90 days since current day
    min_date = time.time() + 90 * 86400
    min_date = min_date - min_date % 86400
    min_date = datetime.fromtimestamp(min_date)
    min_date = min(itip.expiration_date, min_date)

    # Enable to postpone but not after max(365, 2 time the policy)
    if policy <= 0:
        max_date = datetime_never()
    else:
        max_date = time.time() + (max(365, 2 * policy) + 1) * 86400
        max_date = max_date - max_date % 86400
        max_date = datetime.fromtimestamp(max_date)

    if expiration_date <= min_date:
        expiration_date = min_date
    elif expiration_date >= max_date:
        expiration_date = max_date

    prev_expiration_date = itip.expiration_date
    itip.expiration_date = expiration_date

    itip.update_date = datetime_now()

    return prev_expiration_date, expiration_date


def db_set_reminder(session, itip, reminder_date):
    """
    Transaction for setting a reminder for a report

    :param session: An ORM session
    :param itip: A submission model to be postponed
    :param reminder_date: The date timestamp to be set in milliseconds
    """
    itip.reminder_date = datetime_from_timestamp_ms(reminder_date, 32503680000)


@transact
def delete_rtip(session, tid, user_session, itip_id):
    """
    Transaction for deleting a submission

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_session: The session of the user performing the operation
    :param itip_id: An itip ID of the submission object of the operation
    """
    user, rtip, itip = db_access_rtip(session, tid, user_session.user_id, itip_id)

    if not user_session.permissions.can_delete_submission:
        raise errors.ForbiddenOperation

    db_enforce_report_ownership(tid, itip)

    db_push_report_update(session, itip.id, user_session.user_id)

    db_delete_itip(session, itip.id)

    db_log(session, tid=tid, type='delete_report', user_id=user_session.user_id, object_id=itip.id)


def db_log_file_deletion(session, tid, user_id, itip_id, file):
    """
    Register the deletion of a file of a report, keeping its fingerprints

    The entry names the **report**, and not the file: the identifier of a
    deleted file belongs to nothing any more, and the log of a report is
    gathered from the objects the report is made of. Naming the report is what
    keeps the entry in the log once the row it attests is gone; the file is
    named inside the entry, together with the fingerprints of its content,
    sealed to the report exactly as the content was, so that recipients and
    whistleblower verify afterwards what is no longer there.

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: The user ID of the user performing the deletion
    :param itip_id: The ID of the report the file belonged to
    :param file: The file being deleted
    """
    def as_text(value):
        # The fingerprint is bytes; the log entry is JSON text
        return value.decode() if isinstance(value, bytes) else (value or '')

    db_log(session, tid=tid, type='delete_file', user_id=user_id, object_id=itip_id,
           data={'file_id': file.id,
                 'hash_sha256': as_text(file.hash_sha256),
                 'hash_sha512': as_text(file.hash_sha512)})


def delete_wbfile(session, tid, user_id, file_id):
    """
    Transaction for deleting a wbfile
    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: The user ID of the user performing the operation
    :param file_id: The file ID of the wbfile to be deleted
    """
    ifile = (
        session.query(models.InternalFile)
               .filter(models.InternalFile.id == file_id,
                       models.WhistleblowerFile.internalfile_id == models.InternalFile.id,
                       models.ReceiverTip.id == models.WhistleblowerFile.receivertip_id,
                       models.ReceiverTip.receiver_id == user_id,
                       models.InternalTip.id == models.ReceiverTip.internaltip_id,
                       models.InternalTip.tid == tid)
               .first()
    )

    if ifile:
        db_log_file_deletion(session, tid, user_id, ifile.internaltip_id, ifile)

        session.delete(ifile)


@transact
def reset_expiration(session, tid, user_session, itip_id):
    """
    Transaction for removing the expiration of a submission of a channel
    configured without data retention

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_session: A user session
    :param itip_id: An itip ID of the submission object of the operation
    """
    user_id = user_session.user_id

    user, rtip, itip = db_access_rtip(session, tid, user_id, itip_id)

    if not user_session.permissions.can_postpone_expiration or \
       db_get_ttl(session, models.Context, itip.context_id) > 0:
        raise errors.ForbiddenOperation

    db_enforce_report_ownership(tid, itip)

    prev_expiration_date = itip.expiration_date
    itip.expiration_date = datetime_never()
    itip.update_date = rtip.last_access = datetime_now()
    db_push_report_update(session, itip.id, user_id)

    log_data = {
      'prev_expiration_date': int(datetime.timestamp(prev_expiration_date)),
      'curr_expiration_date': int(datetime.timestamp(itip.expiration_date))
    }

    db_log(session, tid=tid, type='update_report_expiration', user_id=user_id, object_id=itip.id, data=log_data)


@transact
def postpone_expiration(session, tid, user_session, itip_id, expiration_date):
    """
    Transaction for postponing the expiration of a submission

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_session: A user session
    :param itip_id: An itip ID of the submission object of the operation
    :param expiration_date: A new expiration date
    """
    user_id = user_session.user_id

    user, rtip, itip = db_access_rtip(session, tid, user_id, itip_id)

    if not user_session.permissions.can_postpone_expiration:
        raise errors.ForbiddenOperation

    db_enforce_report_ownership(tid, itip)

    prev_expiration_date, curr_expiration_date = db_postpone_expiration(session, itip, expiration_date)
    rtip.last_access = itip.update_date
    db_push_report_update(session, itip.id, user_id)

    log_data = {
      'prev_expiration_date': int(datetime.timestamp(prev_expiration_date)),
      'curr_expiration_date': int(datetime.timestamp(curr_expiration_date))
    }

    db_log(session, tid=tid, type='update_report_expiration', user_id=user_id, object_id=itip.id, data=log_data)


@transact
def set_reminder(session, tid, user_id, itip_id, reminder_date):
    """
    Transaction for postponing the expiration of a submission

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_id: A user ID of the user performing the operation
    :param itip_id: An itip ID of the submission object of the operation
    :param reminder_date: A new reminder expiration date
    """
    user, rtip, itip = db_access_rtip(session, tid, user_id, itip_id)
    db_enforce_report_ownership(tid, itip)

    db_set_reminder(session, itip, reminder_date)


def db_notify_request_decision(session, user_id, itip):
    """
    Announce the decision of a request to the two sites it runs between: the recipient that
    presented it and the colleagues of the one that decided it; whoever decides is never announced
    its own decision

    :param session: An ORM session
    :param user_id: A user ID of the recipient that decided
    :param itip: The request decided
    """
    for user, rtip in session.query(models.User, models.ReceiverTip) \
                             .filter(models.User.id == models.ReceiverTip.receiver_id,
                                     models.ReceiverTip.internaltip_id == itip.id,
                                     models.ReceiverTip.receiver_id != user_id,
                                     models.ReceiverTip.enable_notifications.is_(True),
                                     models.User.notification.is_(True)):
        # The two sides read the request each on its own site: the site that does not notify keeps
        # its own recipients silent
        notif = State.tenants[user.tid].cache.notification
        if notif and not notif.enable_receiver_notification_emails:
            continue

        # A decision updates the request the two sides hold, and is announced as such
        data = {'type': 'tip_update'}

        data['user'] = serialize_user(session, user, user.language)
        data['tip'] = serializers.serialize_rtip(session, itip, rtip, user.language)
        data['node'] = db_admin_serialize_node(session, user.tid, user.language)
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


def db_decide_request(session, tid, user_id, itip, value):
    """
    Authorize or deny a request: decided by the recipients of the receiving site only; the issuing
    site follows the outcome and the recipient that composed the request never grants it

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_id: A user ID of the user performing the operation
    :param itip: The request
    :param value: Whether the request is authorized
    """
    if itip.type != 'request' or tid != itip.tid or \
            user_id == itip.operator_id:
        raise errors.ForbiddenOperation

    request_data = session.query(models.InternalTipData) \
                          .filter(models.InternalTipData.internaltip_id == itip.id,
                                  models.InternalTipData.key == 'request') \
                          .one_or_none()
    if request_data is None:
        raise errors.InputValidationError("Missing request metadata")

    try:
        source_tid = int(request_data.value.get('source_tid'))
    except (TypeError, ValueError):
        raise errors.InputValidationError("Invalid request source")

    # The authorization enables a single report; the request stays a request
    itip.allow_transmission = bool(value)
    itip.update_date = datetime_now()
    db_push_report_update(session, itip.id, user_id)

    # Denying closes the request and frees the issuer to file another; authorizing reopens it
    db_update_submission_status(session, tid, user_id, itip,
                                'opened' if itip.allow_transmission else 'closed')

    log_type = 'report_request_authorized' if itip.allow_transmission else \
        'report_request_denied'

    db_log(session, tid=tid, type=log_type,
           user_id=user_id, object_id=itip.id, data={'source_tid': source_tid})

    db_notify_request_decision(session, user_id, itip)

    if source_tid != tid:
        db_log(session, tid=source_tid, type=log_type,
               user_id=None, object_id=itip.id, data={'authorizing_tid': tid})


@transact
def _set_internaltip_variable(session, tid, user_id, itip_id, key, value, tip_keys=None):
    """
    Transaction for setting properties of a submission

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_id: A user ID of the user performing the operation
    :param itip_id: An itip ID of the submission object of the operation
    :param key: A key of the property to be set
    :param value: A value to be assigned to the property
    """
    db_write_lock(session)

    user, rtip, itip = db_access_rtip(session, tid, user_id, itip_id)

    if key == 'allow_transmission':
        db_decide_request(session, tid, user_id, itip, value)
        rtip.last_access = itip.update_date
        return

    if key in ('label', 'important'):
        db_enforce_report_ownership(tid, itip)

    if itip.crypto_tip_pub_key and value and key in ['label']:
        tip_prv_key = db_tip_key(tip_keys, rtip.crypto_tip_prv_key)
        value = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, value, tip_prv_key)

    setattr(itip, key, value)


def db_get_requestable_questionnaires(session, itip):
    """
    The additional questionnaires a report can still be asked to fill

    :param session: An ORM session
    :param itip: The report the questionnaire is asked of
    :return: The questionnaires the report can still be asked
    """
    answered = session.query(models.InternalTipAnswers.questionnaire_id) \
                      .filter(models.InternalTipAnswers.internaltip_id == itip.id)

    return session.query(models.Questionnaire) \
                  .filter(models.ContextAdditionalQuestionnaire.context_id == itip.context_id,
                          models.Questionnaire.id == models.ContextAdditionalQuestionnaire.questionnaire_id,
                          models.Questionnaire.id.notin_(answered))


@transact
def get_requestable_questionnaires(session, tid, user_id, itip_id):
    """
    Transaction returning the questionnaires a report can be asked to fill

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_id: A user ID of the user performing the operation
    :param itip_id: An itip ID of the report the questionnaire is asked of
    :return: The identifier and the name of each questionnaire
    """
    _, _, itip = db_access_rtip(session, tid, user_id, itip_id)

    questionnaires = [{'id': questionnaire.id, 'name': questionnaire.name}
                      for questionnaire in db_get_requestable_questionnaires(session, itip)]

    # The questionnaire already asked is offered even if the channel has stopped naming it
    if itip.additional_questionnaire_id and \
            itip.additional_questionnaire_id not in [q['id'] for q in questionnaires]:
        asked = session.query(models.Questionnaire) \
                       .filter(models.Questionnaire.id == itip.additional_questionnaire_id).one_or_none()

        if asked is not None:
            questionnaires.append({'id': asked.id, 'name': asked.name})

    return questionnaires


@transact
def request_additional_questionnaire(session, tid, user_id, itip_id, questionnaire_id):
    """
    Transaction asking an additional questionnaire of a single report

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_id: A user ID of the user performing the operation
    :param itip_id: An itip ID of the report the questionnaire is asked of
    :param questionnaire_id: The questionnaire the report is asked to fill,
    """
    _, rtip, itip = db_access_rtip(session, tid, user_id, itip_id)

    # Asked by the owning recipients only: the other side of an exchange operates nothing
    db_enforce_report_ownership(tid, itip)

    if itip.status == 'closed':
        raise errors.ForbiddenOperation

    if not questionnaire_id:
        if not itip.additional_questionnaire_id:
            return

        db_log(session, tid=tid, type='cancel_additional_questionnaire',
               user_id=user_id, object_id=itip.id,
               data={'questionnaire_id': itip.additional_questionnaire_id})

        itip.additional_questionnaire_id = ''
        itip.update_date = rtip.last_access = datetime_now()
        db_push_report_update(session, itip.id, user_id)

        return

    questionnaire = db_get_requestable_questionnaires(session, itip) \
                        .filter(models.Questionnaire.id == questionnaire_id).one_or_none()

    if questionnaire is None:
        raise errors.InputValidationError("Invalid questionnaire")

    itip.additional_questionnaire_id = questionnaire.id
    itip.update_date = rtip.last_access = datetime_now()
    db_push_report_update(session, itip.id, user_id)

    db_log(session, tid=tid, type='request_additional_questionnaire',
           user_id=user_id, object_id=itip.id,
           data={'questionnaire_id': questionnaire.id})


def set_internaltip_variable(tid, user_id, itip_id, key, value, user_cc=None):
    """
    Perform _set_internaltip_variable with the key of the report, decrypted in a thread (see with_tip_key)
    """
    return with_tip_key(tid, 'receiver', user_id, itip_id, user_cc, _set_internaltip_variable, tid, user_id, itip_id, key, value)


@transact
def set_receivertip_variable(session, tid, user_id, itip_id, key, value):
    """
    Transaction for setting properties of a submission

    :param session: An ORM session
    :param tid: A tenant ID of the user performing the operation
    :param user_id: A user ID of the user performing the operation
    :param itip_id: An itip ID of the submission object of the operation
    :param key: A key of the property to be set
    :param value: A value to be assigned to the property
    """
    _, rtip, _= db_access_rtip(session, tid, user_id, itip_id)
    setattr(rtip, key, value)


def db_create_identityaccessrequest_notifications(session, itip, rtip, iar, custodians):
    """
    Transaction for the creation of notifications related to identity access requests
    :param session: An ORM session
    :param itip: A itip ID of the tip involved in the request
    :param rtip: A rtip ID of the rtip involved in the request
    :param iar: A identity access request model
    :param custodians: The custodians the request is addressed to: the
                       others could not find it, nor reply to it
    """
    notif = State.tenants[itip.tid].cache.notification
    if notif and not notif.enable_custodian_notification_emails:
        return

    for user in custodians:
        if not user.notification:
            continue

        context = session.query(models.Context).filter(models.Context.id == itip.context_id).one()

        data = {
            'type': 'identity_access_request'
        }

        data['user'] = serialize_user(session, user, user.language)
        data['tip'] = serializers.serialize_rtip(session, itip, rtip, user.language)
        data['context'] = admin_serialize_context(session, context, user.language)
        data['iar'] = serializers.serialize_identityaccessrequest(session, iar)
        data['node'] = db_admin_serialize_node(session, itip.tid, user.language)

        data['notification'] = db_get_notification(session, itip.tid, user.language)

        subject, body = Templating().get_mail_subject_and_body(data)

        session.add(models.Mail({
            'address': data['user']['mail_address'],
            'subject': subject,
            'body': body,
            'tid': itip.tid,
            'secondary_smtp': mail_uses_smtp2(data['notification'], data['type'])
        }))


@transact
def _create_identityaccessrequest(session, tid, user_id, itip_id, request, tip_keys=None):
    """
    Transaction for the creation of notifications related to identity access requests
    :param session: An ORM session
    :param tid: A tenant ID of the user issuing the request
    :param user_session: The session of the user issuing the request
    :param itip_id: A itip_id ID of the rtip involved in the request
    :param request: The request data
    """
    db_write_lock(session)

    user, rtip, itip = db_access_rtip(session, tid, user_id, itip_id)

    # An authorization to access the whistleblower identity is granted at the
    # report level and is definitive: once any request has been authorized the
    # identity is disclosed to every recipient of the report, so a further
    # request must not be accepted. Allowing one would let a later pending
    # request re-hide an identity that was already, irrevocably, released.
    if session.query(models.IdentityAccessRequest) \
              .filter(models.IdentityAccessRequest.internaltip_id == itip.id,
                      models.IdentityAccessRequest.reply == 'authorized').count():
        raise errors.ForbiddenOperation

    # A pending request keeps another one from being issued, that a recipient
    # could otherwise repeat at will mailing every custodian each time, only
    # as long as one of the custodians it was addressed to is still there to
    # reply to it: the report would otherwise be left without a way to ask
    # for the identity.
    if session.query(models.IdentityAccessRequest) \
              .filter(models.IdentityAccessRequest.internaltip_id == itip.id,
                      models.IdentityAccessRequest.reply == 'pending',
                      models.IdentityAccessRequestCustodian.identityaccessrequest_id == models.IdentityAccessRequest.id,
                      models.User.id == models.IdentityAccessRequestCustodian.custodian_id,
                      models.User.tid == tid,
                      models.User.role == 'custodian',
                      models.User.enabled.is_(True)).count():
        raise errors.ForbiddenOperation

    crypto_tip_prv_key = db_tip_key(tip_keys, rtip.crypto_tip_prv_key)

    # The request is addressed to the custodians able to reply to it: the
    # ones still to perform their first login have no key to which the key
    # of the report could be given. With no one of them able to reply the
    # request is refused, that with no custodian at all is instead authorized
    custodians = db_get_custodians(session, tid).all()
    if itip.crypto_tip_pub_key:
        activated_custodians = [custodian for custodian in custodians if custodian.crypto_pub_key]
        if custodians and not activated_custodians:
            raise errors.ForbiddenOperation

        custodians = activated_custodians

    iar = models.IdentityAccessRequest()
    iar.internaltip_id = itip.id
    iar.request_user_id = user.id
    # A report without a key, created with the encryption disabled, keeps
    # the motivation in clear as its comments, and gives no key to the
    # custodians
    iar.request_motivation = request['request_motivation']
    if itip.crypto_tip_pub_key:
        iar.request_motivation = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, iar.request_motivation, crypto_tip_prv_key)

    session.add(iar)
    session.flush()

    db_log(session, tid=tid, type='request_identity_access', user_id=user_id, object_id=itip.id)

    for custodian in custodians:
        iarc = models.IdentityAccessRequestCustodian()
        iarc.identityaccessrequest_id = iar.id
        iarc.custodian_id = custodian.id
        if itip.crypto_tip_pub_key:
            iarc.crypto_tip_prv_key = GCE.asymmetric_encrypt_b64(custodian.crypto_pub_key, crypto_tip_prv_key)
        session.add(iarc)

    if not custodians:
        iar.reply_date = datetime_now()
        iar.reply_user_id = user_id
        iar.reply = 'authorized'
        db_log(session, tid=tid, type='authorize_identity_access', user_id=user_id, object_id=itip.id)

    db_create_identityaccessrequest_notifications(session, itip, rtip, iar, custodians)

    return serializers.serialize_identityaccessrequest(session, iar)


def create_identityaccessrequest(tid, user_session, itip_id, request):
    """
    Perform _create_identityaccessrequest with the key of the report, decrypted in a thread (see with_tip_key)
    """
    return with_tip_key(tid, 'receiver', user_session.user_id, itip_id, user_session.cc, _create_identityaccessrequest, tid, user_session.user_id, itip_id, request)


@transact
def _create_comment(session, tid, user_id, itip_id, content, visibility='public', tip_keys=None):
    """
    Transaction for registering a new comment
    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: The user id of the user creating the comment
    :param itip_id: The rtip associated to the comment to be created
    :param content: The content of the comment
    :param visibility: The visibility type of the comment
    :return: A serialized descriptor of the comment
    """
    if visibility not in ('public', 'internal', 'personal'):
        raise errors.InputValidationError

    db_write_lock(session)

    _, rtip, itip = db_access_rtip(session, tid, user_id, itip_id)

    rtip.last_access = datetime_now()
    if visibility == 'public':
        itip.update_date = rtip.last_access

    if visibility != 'personal':
        db_push_report_update(session, itip.id, user_id)

    hash_sha256 = sha256(content)
    hash_sha512 = sha512(content)
    _content = content
    _hash_sha256 = hash_sha256.decode()
    _hash_sha512 = hash_sha512.decode()
    if itip.crypto_tip_pub_key:
        tip_prv_key = db_tip_key(tip_keys, rtip.crypto_tip_prv_key)
        _content = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, content, tip_prv_key)
        _hash_sha256 = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, hash_sha256, tip_prv_key)
        _hash_sha512 = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, hash_sha512, tip_prv_key)

    comment = models.Comment()
    comment.internaltip_id = itip.id
    comment.type = 'receiver'
    comment.author_id = rtip.receiver_id
    comment.content = _content
    comment.visibility = visibility
    comment.hash_sha256 = _hash_sha256
    comment.hash_sha512 = _hash_sha512
    session.add(comment)
    session.flush()

    db_log(session, tid=tid, type='add_comment', user_id=user_id, object_id=itip.id, data={'comment_id': comment.id})

    ret = serializers.serialize_comment(session, comment)
    ret['content'] = content
    ret['hash_sha256'] = hash_sha256
    ret['hash_sha512'] = hash_sha512
    return ret


def create_comment(tid, user_id, itip_id, content, visibility='public', user_cc=None):
    """
    Perform _create_comment with the key of the report, decrypted in a thread (see with_tip_key)
    """
    return with_tip_key(tid, 'receiver', user_id, itip_id, user_cc, _create_comment, tid, user_id, itip_id, content, visibility)


def validate_redaction_ranges(ranges):
    # temporary_redaction/permanent_redaction reach the range math
    # (validate_ranges/merge_and_sort_ranges/get_new_temporary_redaction) and the
    # stored JSON columns straight from the client. Accept only a list of
    # {'start', 'end'} where each bound is an integer or the '-inf'/'inf' file
    # sentinel, so malformed input can never crash those helpers.
    if not isinstance(ranges, list):
        raise errors.InputValidationError

    for r in ranges:
        if not isinstance(r, dict):
            raise errors.InputValidationError

        for bound in ('start', 'end'):
            v = r.get(bound)
            if isinstance(v, bool) or not (isinstance(v, int) or v in ('-inf', 'inf')):
                raise errors.InputValidationError


def validate_redaction_request(data):
    for key in ('temporary_redaction', 'permanent_redaction'):
        if key in data:
            validate_redaction_ranges(data[key])


def is_file_range(r):
    return r.get('start') == '-inf' and r.get('end') == 'inf'


def is_text_range(r):
    return isinstance(r.get('start'), int) and isinstance(r.get('end'), int)


def check_redaction_ranges(content_type, *args):
    # The ranges of a file (the '-inf'/'inf' sentinel) and the ones of a text
    # are not comparable: the ones sent and the ones stored (a JSON column
    # with no descriptor) are of the kind of the content, or the range math
    # (validate_ranges/merge_and_sort_ranges/get_new_temporary_redaction) fails.
    check = is_file_range if content_type == 'file' else is_text_range

    for ranges in args:
        if not isinstance(ranges, list) or \
                not all(isinstance(r, dict) and check(r) for r in ranges) or \
                (content_type == 'file' and len(ranges) > 1):
            raise errors.InputValidationError


def has_identity_field(data, field_id, depth=0):
    """
    Return True if the identity of the whistleblower has an answer for a field
    """
    if depth >= MAX_ANSWERS_DEPTH or not isinstance(data, dict):
        return False

    for key, entries in data.items():
        if not isinstance(entries, list):
            continue

        if key == field_id:
            return True

        if any(has_identity_field(entry, field_id, depth + 1) for entry in entries):
            return True

    return False


def db_get_redaction_type(session, itip, redaction, tip_data):
    """
    Return the type of the content a redaction refers to.

    The type is the one of what the reference of the redaction points at in
    the report, and not the one sent with a request: a deletion performed as
    of another type would find no content to delete.
    """
    reference_id = redaction.reference_id

    if session.query(models.Comment.id) \
              .filter(models.Comment.id == reference_id,
                      models.Comment.internaltip_id == itip.id).count():
        return 'comment'

    # The ranges tell a file even when it does not exist anymore
    if any(isinstance(r, dict) and is_file_range(r) for r in redaction.temporary_redaction or []) or \
            session.query(models.ReceiverFile.id) \
                   .filter(models.ReceiverFile.id == reference_id,
                           models.ReceiverFile.internaltip_id == itip.id).count() or \
            session.query(models.InternalFile.id) \
                   .filter(models.InternalFile.id == reference_id,
                           models.InternalFile.internaltip_id == itip.id).count():
        return 'file'

    if has_identity_field(tip_data.get('data', {}).get('whistleblower_identity'), reference_id):
        return 'whistleblower_identity'

    return 'answer'


@transact
def create_redaction(session, tid, user_session, data):
    user_id = user_session.user_id

    user, rtip, itip = db_access_rtip(session, tid, user_id, data['internaltip_id'])
    db_enforce_report_ownership(tid, itip)

    if not user_session.has_permission('can_mask_information'):
        raise errors.ForbiddenOperation

    itip.update_date = rtip.last_access = datetime_now()
    db_push_report_update(session, itip.id, user_id)

    reference_id = data.get('reference_id')

    # A redaction must reference content belonging to its own report. File and
    # comment references are globally-unique row ids, so reject any reference_id
    # that resolves to another report's object. Answer and identity references
    # are questionnaire field keys (shared across reports that use the same
    # questionnaire, e.g. the default one), so there is no per-report row to
    # validate here; they are instead confined by the report-scoped redaction
    # loading at consumption time (see redact_report).
    #
    # In addition, a personal (visibility == 2) recipient file or comment
    # A personal file belongs to its author and an internal one to the recipients of the author's
    # tenant: reject references to objects the user is not shown
    author = aliased(models.User)
    same_tenant_authors = session.query(author.id).filter(author.tid == tid)

    if reference_id and \
            (session.query(models.InternalFile)
                    .filter(models.InternalFile.id == reference_id,
                            models.InternalFile.internaltip_id != itip.id).first() or
             session.query(models.ReceiverFile)
                    .filter(models.ReceiverFile.id == reference_id,
                            or_(models.ReceiverFile.internaltip_id != itip.id,
                                and_(models.ReceiverFile.visibility == 2,
                                     models.ReceiverFile.author_id != user_id),
                                and_(models.ReceiverFile.visibility == 1,
                                     models.ReceiverFile.author_id != user_id,
                                     ~models.ReceiverFile.author_id.in_(same_tenant_authors)))).first() or
             session.query(models.Comment)
                    .filter(models.Comment.id == reference_id,
                            or_(models.Comment.internaltip_id != itip.id,
                                and_(models.Comment.visibility == 2,
                                     models.Comment.author_id != user_id),
                                and_(models.Comment.visibility == 1,
                                     models.Comment.author_id != user_id,
                                     ~models.Comment.author_id.in_(same_tenant_authors)))).first()):
        raise errors.InputValidationError

    # A file of the identity of the whistleblower is not reachable while the
    # access to the identity is not authorized, as at its download
    identity_file = session.query(models.InternalFile.reference_id) \
                           .filter(models.InternalFile.id == reference_id,
                                   models.InternalFile.internaltip_id == itip.id).scalar()
    if identity_file and identity_file[:36] in serializers.db_get_denied_identity_files(session, itip.id):
        raise errors.ResourceNotFound

    # The ranges are of the kind of the content, as checked at every change
    # (see _update_redaction): stored of another kind, or mixed, the
    # redaction could never be changed nor removed
    is_file = session.query(models.ReceiverFile.id) \
                     .filter(models.ReceiverFile.id == reference_id,
                             models.ReceiverFile.internaltip_id == itip.id).count() or \
              session.query(models.InternalFile.id) \
                     .filter(models.InternalFile.id == reference_id,
                             models.InternalFile.internaltip_id == itip.id).count()

    check_redaction_ranges('file' if is_file else 'text', data['temporary_redaction'])

    redaction = models.Redaction()
    redaction.reference_id = data.get('reference_id')
    redaction.entry = data.get('entry', '0')
    redaction.internaltip_id = itip.id
    redaction.temporary_redaction = data.get('temporary_redaction')
    redaction.permanent_redaction = []
    session.add(redaction)
    session.flush()

    log_data = {
        'redaction_id': redaction.id,
        'old_temporary_redaction': [],
        'new_temporary_redaction': redaction.temporary_redaction,
        'old_permanent_redaction': [],
        'new_permanent_redaction': redaction.permanent_redaction,
    }

    db_log(session, tid=tid, type='update_redaction', user_id=user_id, object_id=redaction.internaltip_id, data=log_data)

    return serializers.serialize_redaction(session, redaction)


@transact
def _update_redaction(session, tid, user_session, redaction_id, redaction_data, tip_data, tip_keys=None):
    """
    Transaction for updating tip redaction

    :param session: An ORM session
    :param tid: The tenant ID
    :param user_session: A user session
    :param redaction_id: The ID of the mask to be updated
    """
    user_id = user_session.user_id

    db_write_lock(session)

    user, rtip, itip = db_access_rtip(session, tid, user_id, redaction_data['internaltip_id'])
    db_enforce_report_ownership(tid, itip)

    redaction = session.get(models.Redaction, redaction_id)

    operation = redaction_data['operation']

    if not redaction or redaction.internaltip_id != itip.id:
        return

    # A personal comment or file is read only by its author: the redactions of
    # its content, listed with the others of the report, are changed only by
    # the author, as they are created (see create_redaction)
    if session.query(models.Comment.id) \
              .filter(models.Comment.id == redaction.reference_id,
                      models.Comment.internaltip_id == itip.id,
                      models.Comment.visibility == 2,
                      models.Comment.author_id != user_id).count() or \
            session.query(models.ReceiverFile.id) \
                   .filter(models.ReceiverFile.id == redaction.reference_id,
                           models.ReceiverFile.internaltip_id == itip.id,
                           models.ReceiverFile.visibility == 2,
                           models.ReceiverFile.author_id != user_id).count():
        raise errors.ForbiddenOperation

    content_type = db_get_redaction_type(session, itip, redaction, tip_data)
    if redaction_data['content_type'] != content_type:
        raise errors.InputValidationError

    check_redaction_ranges(content_type,
                           redaction_data['temporary_redaction'],
                           redaction_data['permanent_redaction'],
                           redaction.temporary_redaction or [],
                           redaction.permanent_redaction or [])

    if operation.endswith('mask') and user_session.permissions.can_mask_information:
        db_update_temporary_redaction(session, tid, user_id, redaction, redaction_data)

        if operation == 'full-unmask':
            if redaction.permanent_redaction:
                redaction.temporary_redaction = []
            else:
                session.delete(redaction)

    elif operation == 'redact' and user_session.permissions.can_redact_information:
        tip_prv_key = db_tip_key(tip_keys, rtip.crypto_tip_prv_key) if itip.crypto_tip_pub_key else None

        if content_type == "answer":
            db_redact_answers_recursively(session, tid, user_id, itip, redaction, redaction_data, tip_data, tip_prv_key)
        elif content_type == "comment":
            db_redact_comment(session, tid, user_id, itip, redaction, redaction_data, tip_data, tip_prv_key)
        elif content_type == 'file':
            if len(redaction.temporary_redaction) == 1 and \
                    redaction.temporary_redaction[0].get('start', False) == '-inf' and \
                    redaction.temporary_redaction[0].get('end', False) == 'inf':
                log_data = {
                    'redaction_id': redaction.id,
                    'old_temporary_redaction': redaction.temporary_redaction,
                    'new_temporary_redaction': [],
                    'old_permanent_redaction': redaction.permanent_redaction,
                    'new_permanent_redaction': [],
                }

                db_log(session, tid=tid, type='update_redaction', user_id=user_id, object_id=redaction.internaltip_id, data=log_data)

                if session.query(models.ReceiverFile) \
                          .filter(models.ReceiverFile.id == redaction.reference_id).count():
                    db_delete_rfile(session, tid, user_id, redaction.reference_id)
                else:
                    delete_wbfile(session, tid, user_id, redaction.reference_id)

                session.delete(redaction)
        elif content_type == 'whistleblower_identity':
            db_redact_whistleblower_identity(session, tid, user_id, itip, redaction, redaction_data, tip_data, tip_prv_key)


def update_redaction(tid, user_session, redaction_id, redaction_data, tip_data):
    """
    Perform _update_redaction with the key of the report, decrypted in a thread (see with_tip_key)
    """
    return with_tip_key(tid, 'receiver', user_session.user_id, redaction_data['internaltip_id'], user_session.cc, _update_redaction, tid, user_session, redaction_id, redaction_data, tip_data)


def db_delete_rfile(session, tid, user_id, file_id):
    """
    Delete a rfile, from within a transaction of the caller

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: The user ID of the user performing the operation
    :param file_id: The file ID of the rfile to be deleted
    """
    rfile = db_access_rfile(session, tid, user_id, file_id)
    if rfile is None:
        raise errors.ResourceNotFound

    db_log_file_deletion(session, tid, user_id, rfile.internaltip_id, rfile)

    session.delete(rfile)


@transact
def delete_rfile(session, tid, user_id, file_id):
    """
    Transaction for deleting a rfile

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: The user ID of the user performing the operation
    :param file_id: The file ID of the rfile to be deleted
    """
    return db_delete_rfile(session, tid, user_id, file_id)


class RTipRedactionCollection(BaseHandler):
    """
    Interface used to handle rtip mask
    """
    check_roles = {'receiver', 'transmitter'}

    def operation_descriptors(self):
        return {
            'update_redaction': RTipRedactionCollection.update_redaction
        }

    def post(self):
        try:
            request = json.loads(self.request.content.read())
        except Exception:
            raise errors.InputValidationError

        # The entry is not sent for the answers of the identity of the
        # whistleblower, that are not indexed: they are the entry '0'
        if isinstance(request, dict):
            request.setdefault('entry', '0')

        data = self.validate_request(request, requests.RedactionDesc)
        validate_redaction_request(data)

        return create_redaction(self.request.tid, self.session, data)

    @inlineCallbacks
    def put(self, redaction_id):
        data = self.validate_request(self.request.content.read(), requests.RedactionUpdateDesc)
        validate_redaction_request(data)

        tip, crypto_tip_prv_key = yield get_rtip(self.request.tid, self.session.user_id, data['internaltip_id'], self.request.language)

        if crypto_tip_prv_key:
            tip = yield deferToThread(decrypt_tip, self.session.cc, crypto_tip_prv_key, tip)

        redaction = yield update_redaction(self.request.tid, self.session, redaction_id, data, tip)

        return redaction


class RTipInstance(OperationHandler):
    """
    This interface exposes the Receiver's Tip
    """
    check_roles = {'receiver', 'transmitter'}

    @inlineCallbacks
    def get(self, tip_id):
        tip, crypto_tip_prv_key = yield get_rtip(self.request.tid, self.session.user_id, tip_id, self.request.language, self.session.cc)

        # Decrypted once for the content and for the files (a hybrid decapsulation)
        tip_key = None
        if crypto_tip_prv_key:
            tip_key = yield deferToThread(GCE.asymmetric_decrypt_b64, self.session.cc, crypto_tip_prv_key)

        if State.tenants[self.request.tid].cache.antivirus_enabled and tip_key:
            enqueue_tip_files_for_rescan(tip, tip_key)

        tip = yield serializers.process_logs(tip, tip['id'], self.session.cc, crypto_tip_prv_key)

        if crypto_tip_prv_key:
            tip = yield deferToThread(decrypt_tip, self.session.cc, crypto_tip_prv_key, tip, tip_key)

        tip = yield redact_report(self.session, tip)

        return tip

    def operation_descriptors(self):
        return {
            'grant': RTipInstance.grant_tip_access,
            'revoke': RTipInstance.revoke_tip_access,
            'postpone': RTipInstance.postpone_expiration,
            'reset_expiration': RTipInstance.reset_expiration,
            'set_reminder': RTipInstance.set_reminder,
            'set': RTipInstance.set_tip_val,
            'update_status': RTipInstance.update_submission_status,
            'transfer': RTipInstance.transfer_tip,
            'request_additional_questionnaire': RTipInstance.request_additional_questionnaire
        }

    def set_tip_val(self, req_args, itip_id, *args, **kwargs):
        value = req_args.get('value')
        key = req_args.get('key')

        if not isinstance(key, str):
            raise errors.InputValidationError

        # The value is written as it is in the column of the key
        if key in ['enable_notifications', 'important', 'label'] and \
                not isinstance(value, str if key == 'label' else bool):
            raise errors.InputValidationError

        if key == 'enable_notifications':
            return set_receivertip_variable(self.request.tid, self.session.user_id, itip_id, key, value)

        elif key in ['important', 'label', 'allow_transmission']:
            return set_internaltip_variable(self.request.tid, self.session.user_id, itip_id, key, value, self.session.cc)

        raise errors.ForbiddenOperation


    def grant_tip_access(self, req_args, itip_id, *args, **kwargs):
        return grant_tip_access(self.request.tid, self.session, itip_id, req_args['receiver'])

    def revoke_tip_access(self, req_args, itip_id, *args, **kwargs):
        return revoke_tip_access(self.request.tid, self.session, itip_id, req_args['receiver'])

    def transfer_tip(self, req_args, itip_id, *args, **kwargs):
        return transfer_tip_access(self.request.tid, self.session, itip_id, req_args['receiver'])

    def postpone_expiration(self, req_args, itip_id, *args, **kwargs):
        return postpone_expiration(self.request.tid, self.session, itip_id, req_args.get('value'))

    def reset_expiration(self, req_args, itip_id, *args, **kwargs):
        return reset_expiration(self.request.tid, self.session, itip_id)

    def set_reminder(self, req_args, itip_id, *args, **kwargs):
        return set_reminder(self.request.tid, self.session.user_id, itip_id, req_args.get('value'))

    def request_additional_questionnaire(self, req_args, itip_id, *args, **kwargs):
        return request_additional_questionnaire(self.request.tid, self.session.user_id, itip_id,
                                                req_args.get('questionnaire', ''))

    def update_submission_status(self, req_args, rtip_id, *args, **kwargs):
        return update_tip_submission_status(self.request.tid, self.session.user_id, rtip_id,
                                            req_args['status'], req_args['substatus'])

    def delete(self, itip_id):
        """
        Remove the Internaltip and all the associated data
        """
        return delete_rtip(self.request.tid, self.session, itip_id)


class RTipQuestionnairesCollection(BaseHandler):
    """
    Handler serving the questionnaires a report can be asked to fill
    """
    check_roles = {'receiver', 'transmitter'}

    def get(self, itip_id):
        return get_requestable_questionnaires(self.request.tid, self.session.user_id, itip_id)


class RTipCommentCollection(BaseHandler):
    """
    Interface use to write rtip comments
    """
    check_roles = {'receiver', 'transmitter'}

    def post(self, itip_id):
        request = self.validate_request(self.request.content.read(), requests.CommentDesc)
        return create_comment(self.request.tid, self.session.user_id, itip_id, request['content'], request['visibility'], self.session.cc)


class WhistleblowerFileDownload(BaseHandler):
    """
    This handler exposes wbfiles for download.
    """
    check_roles = {'receiver', 'transmitter'}
    handler_exec_time_threshold = 3600

    @transact
    def get_itip_id(self, session, tid, user_id, file_id):
        ret = session.query(models.ReceiverTip.internaltip_id) \
                     .filter(models.WhistleblowerFile.id == file_id,
                             models.ReceiverTip.id == models.WhistleblowerFile.receivertip_id,
                             models.ReceiverTip.receiver_id == user_id,
                             models.InternalTip.id == models.ReceiverTip.internaltip_id,
                             models.InternalTip.tid == tid).one_or_none()
        if ret is None:
            raise errors.ResourceNotFound

        return ret[0]

    @transact
    def download_wbfile(self, session, tid, user_id, file_id):
        # The key of the report is read under the write lock, so that a
        # following upgrade of the keys of its files waits for the opening
        # of the file (see rekeying.use_tip_files)
        db_write_lock(session)

        user, ifile, wbfile, rtip = db_get(session,
                                           (models.User,
                                            models.InternalFile,
                                            models.WhistleblowerFile,
                                            models.ReceiverTip),
                                           (models.User.id == user_id,
                                            models.User.tid == tid,
                                            models.ReceiverTip.receiver_id == models.User.id,
                                            models.ReceiverTip.id == models.WhistleblowerFile.receivertip_id,
                                            models.InternalFile.id == models.WhistleblowerFile.internalfile_id,
                                            models.WhistleblowerFile.id == file_id))

        antivirus_enabled = db_get_config_variable(session, tid, 'antivirus_enabled')
        recheck_needed = prepare_file_download(ifile, antivirus_enabled)

        # The masker keeps access to the content; only recipients without the
        # masking/redaction permission are denied (the whistleblower is denied
        # in its own handler, having no such permission).
        from globaleaks.handlers.whistleblower.wbtip import db_file_is_masked  # noqa: PLC0415
        if db_file_is_masked(session, ifile.internaltip_id, ifile.id) and \
                not user.has_permission('can_mask_information') and \
                not user.has_permission('can_redact_information'):

            raise errors.ForbiddenOperation

        # The files of the identity of the whistleblower are not served while
        # the access to the identity is not authorized (see serialize_rtip)
        if (ifile.reference_id or '')[:36] in serializers.db_get_denied_identity_files(session, ifile.internaltip_id):
            raise errors.ResourceNotFound

        if wbfile.access_date == datetime_null():
            wbfile.access_date = datetime_now()

        db_log(session, tid=tid, type='access_file', user_id=user_id, object_id=ifile.internaltip_id, data={'file_id': wbfile.id})

        return (ifile.name, ifile.id, wbfile.id, rtip.crypto_tip_prv_key,
                rtip.deprecated_crypto_files_prv_key,
                ifile.state, recheck_needed, ifile.size)

    @inlineCallbacks
    def get(self, wbfile_id):
        itip_id = yield self.get_itip_id(self.request.tid, self.session.user_id, wbfile_id)

        # Declared here and not by the transaction, performed in a thread: on
        # the disconnection of the client the request is cancelled and the
        # files are released while the transaction may still be running
        use_tip_files(itip_id, self)

        try:
            (name, ifile_id, wbfile_id, tip_prv_key, tip_prv_key2,
             state, recheck_needed, size) = yield self.download_wbfile(
                self.request.tid, self.session.user_id, wbfile_id)

            filelocation = os.path.join(self.state.settings.attachments_path, wbfile_id)
            if not os.path.exists(filelocation):
                filelocation = os.path.join(self.state.settings.attachments_path, ifile_id)

            directory_traversal_check(self.state.settings.attachments_path, filelocation)
            self.check_file_presence(filelocation)

            files = []

            if tip_prv_key:
                tip_prv_key, name, size, fo = yield deferToThread(open_tip_file_and_metadata, self.session.cc,
                                                                  tip_prv_key, name, size, filelocation, tip_prv_key2)
                files.append({'fo': fo, 'name': name})

                if recheck_needed:
                    enqueue_antivirus_scan(ifile_id, tip_prv_key)
            else:
                files.append({'path': filelocation, 'name': name})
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



class ReceiverFileUpload(BaseHandler):
    """
    Receiver interface to upload a file intended for the whistleblower
    """
    check_roles = {'receiver', 'transmitter'}
    upload_handler = True

    @inlineCallbacks
    def post(self, itip_id):
        # The file is only registered here: the delivery job writes it to the
        # attachments, because that is where its content is scanned, and a copy
        # written before the scan would be reachable while still unverified.
        result, _ = yield register_rfile_on_db(self.request.tid, self.session.user_id, itip_id, self.uploaded_file, self.session.cc)
        return result


class ReceiverFileDownload(BaseHandler):
    """
    This handler lets the recipient download and delete rfiles, which are files
    intended for delivery to the whistleblower.
    """
    check_roles = {'receiver', 'transmitter'}
    handler_exec_time_threshold = 3600

    @transact
    def get_itip_id(self, session, tid, user_id, file_id):
        rfile = db_access_rfile(session, tid, user_id, file_id)
        if rfile is None:
            raise errors.ResourceNotFound

        return rfile.internaltip_id

    @transact
    def download_rfile(self, session, tid, user_id, file_id):
        # The key of the report is read under the write lock, so that a
        # following upgrade of the keys of its files waits for the opening
        # of the file (see rekeying.use_tip_files)
        db_write_lock(session)

        author = aliased(models.User)

        try:
            user, rfile, rtip = db_get(session,
                                       (models.User,
                                        models.ReceiverFile,
                                        models.ReceiverTip),
                                       (models.User.id == user_id,
                                        models.User.id == models.ReceiverTip.receiver_id,
                                        models.User.tid == tid,
                                        models.ReceiverFile.id == file_id,
                                        models.ReceiverFile.internaltip_id == models.ReceiverTip.internaltip_id,
                                        or_(models.ReceiverFile.visibility == 0,
                                            models.ReceiverFile.author_id == user_id,
                                            and_(models.ReceiverFile.visibility == 1,
                                                 models.ReceiverFile.author_id.in_(
                                                     session.query(author.id).filter(author.tid == tid))))))

            antivirus_enabled = db_get_config_variable(session, tid, 'antivirus_enabled')
            recheck_needed = prepare_file_download(rfile, antivirus_enabled)
        except Exception:
            raise errors.ResourceNotFound

        # The masker keeps access to the content; only recipients without the
        # masking/redaction permission are denied (the whistleblower is denied
        # in its own handler, having no such permission).
        if db_file_is_masked(session, rfile.internaltip_id, rfile.id) and \
                not user.has_permission('can_mask_information') and \
                not user.has_permission('can_redact_information'):
            raise errors.ForbiddenOperation

        db_log(session, tid=tid, type='access_file', user_id=user_id, object_id=rfile.internaltip_id, data={'file_id': rfile.id})

        return (rfile.name, rfile.id, rtip.crypto_tip_prv_key,
                rfile.state, recheck_needed, rfile.size)

    @inlineCallbacks
    def get(self, rfile_id):
        itip_id = yield self.get_itip_id(self.request.tid, self.session.user_id, rfile_id)

        # Declared here and not by the transaction (see WhistleblowerFileDownload)
        use_tip_files(itip_id, self)

        try:
            (name, filename, tip_prv_key,
             state, recheck_needed, size) = yield self.download_rfile(
                self.request.tid, self.session.user_id, rfile_id)

            filelocation = os.path.join(self.state.settings.attachments_path, filename)
            directory_traversal_check(self.state.settings.attachments_path, filelocation)
            self.check_file_presence(filelocation)

            files = []

            if tip_prv_key:
                tip_prv_key, name, size, fo = yield deferToThread(open_tip_file_and_metadata, self.session.cc,
                                                                  tip_prv_key, name, size, filelocation)
                files.append({'fo': fo, 'name': name})

                if recheck_needed:
                    enqueue_antivirus_scan(filename, tip_prv_key)
            else:
                files.append({'path': filelocation, 'name': name})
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

    def delete(self, file_id):
        """
        This interface allow the recipient to set the description of a ReceiverFile
        """
        return delete_rfile(self.request.tid, self.session.user_id, file_id)


class IdentityAccessRequestsCollection(BaseHandler):
    """
    Handler responsible of the creation of identity access requests
    """
    check_roles = {'receiver', 'transmitter'}

    def post(self, itip_id):
        request = self.validate_request(self.request.content.read(), requests.ReceiverIdentityAccessRequestDesc)

        return create_identityaccessrequest(self.request.tid,
                                            self.session,
                                            itip_id,
                                            request)


class ReportAuditLog(BaseHandler):
    """
    Handler that provides access to the audit log of a report
    """
    check_roles = {'receiver', 'transmitter'}

    @inlineCallbacks
    def get(self, itip_id):
        logs, crypto_tip_prv_key = yield get_report_audit_log(self.session.tid, self.session.user_id, itip_id)

        decrypt_report_log(self.session.cc, crypto_tip_prv_key, logs)

        return logs

