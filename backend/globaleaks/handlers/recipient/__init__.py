# API handling recipient user functionalities
import json

from datetime import datetime

from sqlalchemy.orm import aliased
from sqlalchemy.sql.expression import and_, or_
from twisted.internet.defer import DeferredLock, inlineCallbacks, succeed
from twisted.internet.threads import deferToThread

import globaleaks.handlers.recipient.export
import globaleaks.handlers.exchange
import globaleaks.handlers.recipient.insertion

from globaleaks import models
from globaleaks.handlers.base import BaseHandler
from globaleaks.handlers.recipient.rtip import db_grant_tip_access, db_revoke_tip_access, db_notify_grant_access, db_user_can_bypass_masking, redact_answers
from globaleaks.handlers.whistleblower.submission import index_answers, MAX_ANSWERS_DEPTH
from globaleaks.models import get_localized_values
from globaleaks.orm import db_log, transact
from globaleaks.rest import requests, errors
from globaleaks.sessions import Sessions, tip_key_copy_hash
from globaleaks.utils.crypto import GCE
from globaleaks.utils.log import log
from globaleaks.utils.utility import datetime_never, shield
from globaleaks.utils.websocket import db_push_report_update
from globaleaks.handlers.exchange import db_get_presented_context_id


def _db_context_info(session, context_id, language, context_cache):
    """
    Describe a channel as the list of the reports names it, once per channel
    """
    if context_id in context_cache:
        return context_cache[context_id]

    context = session.query(models.Context).filter(models.Context.id == context_id).one_or_none()
    if context is None:
        context_cache[context_id] = {
            'name': '',
            'order': 0,
            'slug': ''
        }
        return context_cache[context_id]

    name = get_localized_values({}, context, ['name'], language)['name']
    context_cache[context_id] = {
        'name': name,
        'order': context.order or 0,
        'slug': context.slug
    }
    return context_cache[context_id]


def _db_receiver_ids_by_itip(session):
    """
    Return the recipients that have access to each report
    """
    receiver_ids_by_itip = {}

    for itip_id, receiver_id in session.query(models.ReceiverTip.internaltip_id,
                                              models.ReceiverTip.receiver_id) \
                                       .filter(models.User.id == models.ReceiverTip.receiver_id,
                                               models.User.tid == models.InternalTip.tid,
                                               models.InternalTip.id == models.ReceiverTip.internaltip_id):
        receiver_ids_by_itip.setdefault(itip_id, []).append(receiver_id)

    return receiver_ids_by_itip


def _db_exchange_listed(session, tid, user_id):
    """
    The report of an exchange is listed to the owning site, and to the other side only where it
    cannot reach it through the origin
    """
    # Reached from its origin by whoever holds it: the report it was filed from, or the request
    origin_rtip = aliased(models.ReceiverTip)
    origin_held = session.query(models.InternalTipTransmission) \
                         .filter(models.InternalTipTransmission.transmitting_internaltip_id == models.InternalTip.id,
                                 origin_rtip.internaltip_id == models.InternalTipTransmission.internaltip_id,
                                 origin_rtip.receiver_id == user_id) \
                         .exists()

    return or_(models.InternalTip.type != 'exchange',
               models.InternalTip.tid == tid,
               ~origin_held)


def _db_listed_reports(session, tid, user_id, updated_after, updated_before):
    """
    Return the reports a recipient is shown: the ones it received and the ones of the channels it
    is on whose recipients are not selectable, paired with the identity of the whistleblower and
    never with their answers (see search_receivertips)
    """
    receiver_contexts = [
        context_id[0] for context_id in session.query(models.Context.id)
                                               .join(models.ReceiverContext,
                                                     models.Context.id == models.ReceiverContext.context_id)
                                               .filter(models.Context.allow_recipients_selection == False,
                                                       models.ReceiverContext.receiver_id == user_id
                                                      ).all()
    ]

    return session.query(models.ReceiverTip,
                         models.InternalTip,
                         models.InternalTipData) \
                  .join(models.InternalTipData,
                        and_(models.InternalTipData.internaltip_id == models.InternalTip.id,
                             models.InternalTipData.key == 'whistleblower_identity'),
                        isouter=True) \
                  .filter(or_(models.InternalTip.context_id.in_(receiver_contexts),
                              models.ReceiverTip.receiver_id == user_id),
                          _db_exchange_listed(session, tid, user_id),
                          models.InternalTip.update_date >= updated_after,
                          models.InternalTip.update_date <= updated_before,
                          models.InternalTip.id == models.ReceiverTip.internaltip_id) \
                  .group_by(models.ReceiverTip.id)


def _subscription_level(data, itip):
    """
    Return how the whistleblower is identified: not at all, from the filing, or later on
    """
    if data is None:
        return 0

    if data.creation_date == itip.creation_date:
        return 1

    return 2


def _number_reports_by_channel(session, ret, language, context_cache):
    """
    Number the reports of each channel in the order they were filed
    """
    reports_by_context = {}
    for report in ret:
        reports_by_context.setdefault(report['context_id'], []).append(report)

    for reports in reports_by_context.values():
        reports.sort(key=lambda r: (r['creation_date'], r['progressive']))
        for index, report in enumerate(reports, start=1):
            context_order = _db_context_info(session, report['context_id'], language, context_cache)['order']
            report['channel_progressive'] = index
            report['context_count'] = index
            report['channel_progressive_sort_key'] = f'{context_order:08d}-{index:08d}'


def get_timestamp_arg(args, name, default):
    """
    Return the date of a timestamp in seconds passed as argument of a request

    :param args: The arguments of the request
    :param name: The name of the argument
    :param default: The value used when the argument is missing
    :return: A datetime
    """
    try:
        return datetime.fromtimestamp(int(args.get(name, [default])[0]))
    except (ValueError, OverflowError, OSError):
        # What is not a number or is not a date is an error of who sends it
        raise errors.InputValidationError


# The search term: longer terms are refused
MAX_SEARCH_TERM_LENGTH = 256

# The searches of a user waiting for the one in progress: the following ones are refused
MAX_WAITING_SEARCHES = 2


def open_tip_keys(user_key, cache, rows, complete):
    """
    Open the keys of the reports of a user

    :param cache: The keys kept for the session (see SessionsFactory.load_tip_keys), None if it keeps none
    :param rows: tuples (report id, copy of the key)
    :param complete: True if the rows are all the reports of the user: the
                     keys kept of the others are not kept anymore
    :return: a dictionary of the keys by report id, and the keys to be
             kept for the session, None if unchanged
    """
    decrypt = None
    keys = {}
    entries = {} if complete or cache is None else dict(cache)
    changed = False

    for itip_id, copy in rows:
        h = tip_key_copy_hash(copy)

        cached = cache.get(itip_id) if cache else None
        if cached is not None and cached[0] == h:
            tip_key = cached[1]
        else:
            if decrypt is None:
                decrypt = GCE.asymmetric_decryptor_b64(user_key)

            tip_key = decrypt(copy)
            changed = True

        keys[itip_id] = tip_key
        entries[itip_id] = (h, tip_key)

    if cache is None or not (changed or len(entries) != len(cache)):
        return keys, None

    return keys, entries


@transact
def get_receivertips(session, tid, user_session, language, args=None, cache=None):
    """
    Return the list of the reports of a recipient

    The list holds the label and the data in clear of each report, never its
    answers: they are searched by the server (see search_receivertips).

    :param session: An ORM session
    :param tid: The tenant ID
    :param user_session: The user session
    :param language: The language to be used during data serialization
    :param cache: The keys kept for the session (see open_tip_keys)
    :return: A tuple (list of the reports, keys to be kept for the session or None)
    """
    user_id = user_session.user_id
    user_key = user_session.cc

    if args is None:
        args = {}

    updated_after = get_timestamp_arg(args, b'updated_after', b'0')
    updated_before = get_timestamp_arg(args, b'updated_before', b'32503680000')

    receiver_ids_by_itip = _db_receiver_ids_by_itip(session)

    rows = _db_listed_reports(session, tid, user_id, updated_after, updated_before).all()

    # The keys of all the reports are opened, also of the ones without a
    # label: they are kept for the search
    keys, wraps = {}, None
    if user_key:
        keys, wraps = open_tip_keys(user_key, cache,
                                    [(itip.id, rtip.crypto_tip_prv_key) for rtip, itip, _ in rows
                                     if rtip.receiver_id == user_id and itip.crypto_tip_pub_key and rtip.crypto_tip_prv_key],
                                    b'updated_after' not in args and b'updated_before' not in args)

    dict_ret = dict()
    can_transmit = globaleaks.handlers.exchange.db_can_transmit(session, tid)

    context_cache = {}

    for rtip, itip, data in rows:
        label = itip.label
        important = itip.important
        reminder_date = itip.reminder_date

        # Importance, label and reminder belong to the owning tenant: not listed to the other side
        if not itip.is_owned_by(tid):
            label = ''
            important = False
            reminder_date = datetime_never()

        # The report of an exchange is presented to the recipients of each of
        # the two sites on the channel their own site knows it by
        context_id = db_get_presented_context_id(session, tid, itip)

        accessible = rtip.receiver_id == user_id

        if label and itip.crypto_tip_pub_key:
            # Unusable without the key of the report
            label = GCE.content_decrypt_b64(keys[itip.id], label).decode() if accessible and itip.id in keys else ''

        can_communicate = globaleaks.handlers.exchange.db_can_communicate_report(session, tid, itip)

        receiver_count = len(receiver_ids_by_itip.get(itip.id, []))
        if itip.type == 'request' and tid != itip.tid:
            receiver_count = 1

        context_info = _db_context_info(session, context_id, language, context_cache)
        if accessible or itip.id not in dict_ret:
            dict_ret[itip.id] = {
                'id': itip.id,
                'creation_date': itip.creation_date,
                'access_date': rtip.access_date,
                'last_access': itip.last_access,
                'update_date': itip.update_date,
                'expiration_date': itip.expiration_date,
                'reminder_date': reminder_date,
                'progressive': itip.progressive,
                'important': important,
                'label': label,
                'updated': rtip.last_access < itip.update_date,
                'context_id': context_id,
                'context_name': context_info['name'],
                'slug': context_info['slug'],
                'type': itip.type,
                'allow_transmission': itip.allow_transmission,
                'can_communicate': can_communicate,
                'can_transmit': can_transmit,
                'tor': itip.tor,
                'score': itip.score,
                'status': itip.status,
                'substatus': itip.substatus,
                'receiver_count': receiver_count,
                'receiver_ids': receiver_ids_by_itip.get(itip.id, []),
                'subscription': _subscription_level(data, itip),
                'accessible': accessible
            }

    ret = list(dict_ret.values())

    _number_reports_by_channel(session, ret, language, context_cache)

    return ret, wraps


def db_grant_tips_access(session, tid, user_session, tips, receiver_id, log_data):
    """
    Grant a recipient access to some reports, announcing it once

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_session: The session of the recipient that grants
    :param tips: The reports, paired with the access of the recipient that grants
    :param receiver_id: The recipient granted
    :param log_data: The data logged with each grant
    """
    notified = False
    for itip, rtip in tips:
        new_receiver, _ = db_grant_tip_access(session, tid, user_session, itip, rtip, receiver_id)
        if not new_receiver:
            continue

        db_push_report_update(session, itip.id, user_session.user_id)
        db_log(session, tid=tid, type='grant_access', user_id=user_session.user_id, object_id=itip.id, data=log_data)

        if not notified:
            db_notify_grant_access(session, new_receiver)
            notified = True


def db_revoke_tips_access(session, tid, user_id, tips, receiver_id, log_data):
    """
    Revoke from a recipient the access to some reports

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_id: The recipient that revokes
    :param tips: The reports, paired with the access of the recipient that revokes
    :param receiver_id: The recipient revoked
    :param log_data: The data logged with each revocation
    """
    for itip, _ in tips:
        db_push_report_update(session, itip.id, user_id)

        if db_revoke_tip_access(session, tid, user_id, itip, receiver_id):
            db_log(session, tid=tid, type='revoke_access', user_id=user_id, object_id=itip.id, data=log_data)


@transact
def perform_tips_operation(session, tid, user_session, user_cc, operation, args):
    """
    Transaction for performing operation on submissions (grant/revoke)

    :param session: An ORM session
    :param tid: A tenant ID
    :param user_session: The session of the recipient
    :param user_cc: A recipient crypto key
    :param operation: An operation command (grant/revoke)
    :param args: The operation arguments
    """
    if operation not in ('grant', 'revoke') or not user_session.permissions.can_grant_access_to_reports:
        raise errors.ForbiddenOperation

    user_id = user_session.user_id

    log_data = {
        'recipient_id': args['receiver']
    }

    tips = session.query(models.InternalTip, models.ReceiverTip) \
                  .filter(models.ReceiverTip.receiver_id == user_id,
                          models.InternalTip.id == models.ReceiverTip.internaltip_id,
                          models.InternalTip.id.in_(args['rtips']))

    if operation == 'grant':
        db_grant_tips_access(session, tid, user_session, tips, args['receiver'], log_data)
    else:
        db_revoke_tips_access(session, tid, user_id, tips, args['receiver'], log_data)


def match_values(value, term, depth=0):
    """
    Return True if the term is contained in a value, or in one of the values it contains
    """
    if depth >= MAX_ANSWERS_DEPTH:
        return False

    if isinstance(value, dict):
        return any(match_values(v, term, depth + 1) for v in value.values())

    if isinstance(value, list):
        return any(match_values(v, term, depth + 1) for v in value)

    if value is None:
        return False

    if isinstance(value, bool):
        value = 'true' if value else 'false'

    return term in str(value).lower()


@transact
def search_receivertips(session, tid, receiver_id, user_key, term, cache=None):
    """
    Return the ids of the reports of a recipient whose label or answers contain a term

    The answers are searched as the recipient reads them, with the temporary
    masks applied for the recipients that do not bypass them: a masked
    content is not to be found. They never leave the server.
    """
    I, R, A = models.InternalTip, models.ReceiverTip, models.InternalTipAnswers

    # The copies of the keys and the contents are read by one statement: read
    # apart, a key upgraded in between (see globaleaks.rekeying) would be the
    # previous one of contents already encrypted with the new one
    rows, answers = {}, {}
    for row in session.query(R.id, R.crypto_tip_prv_key,
                             I.id, I.progressive, I.label, I.crypto_tip_pub_key, I.type, I.tid, A.answers) \
                      .outerjoin(A, A.internaltip_id == I.id) \
                      .filter(R.receiver_id == receiver_id, R.internaltip_id == I.id,
                              _db_exchange_listed(session, tid, receiver_id)):
        rows.setdefault(row[2], row[:8])
        if row[8] is not None:
            answers.setdefault(row[2], []).append(row[8])

    rows = list(rows.values())

    keys, wraps = {}, None
    if user_key:
        keys, wraps = open_tip_keys(user_key, cache, [(row[2], row[1]) for row in rows if row[5] and row[1]], True)

    redactions = {}
    if not db_user_can_bypass_masking(session, receiver_id):
        for redaction in session.query(models.Redaction) \
                                .filter(models.Redaction.internaltip_id == R.internaltip_id,
                                        R.receiver_id == receiver_id):
            redactions.setdefault(redaction.internaltip_id, []).append(redaction)

    found = []
    for _, _, itip_id, progressive, label, crypto_tip_pub_key, itip_type, itip_tid in rows:
        tip_key = keys.get(itip_id)

        # The contents of a report are not readable without its key
        if crypto_tip_pub_key and tip_key is None:
            continue

        # The label belongs to the owning tenant: not searched by the other side
        if itip_type in ('request', 'exchange') and itip_tid != tid:
            label = ''

        if label and crypto_tip_pub_key:
            label = GCE.content_decrypt_b64(tip_key, label).decode()

        if term in str(progressive) or (label and term in label.lower()):
            found.append(itip_id)
            continue

        for content in answers.get(itip_id, []):
            if crypto_tip_pub_key:
                content = json.loads(GCE.content_decrypt_b64(tip_key, content).decode())

            if itip_id in redactions:
                index_answers(content)
                redact_answers(content, redactions[itip_id])

            if match_values(content, term):
                found.append(itip_id)
                break

    return found, wraps


class TipKeysCacheMixin(object):
    def has_tip_keys(self):
        # A session presented without its id in clear (e.g. through a token) keeps none
        return bool(self.session_id_cleartext) and not self.session_from_token

    def load_tip_keys(self):
        if not self.has_tip_keys():
            return succeed(None)

        # Read before the database: see SessionsFactory.tip_keys_epoch
        self.tip_keys_epoch = Sessions.tip_keys_epoch(self.session.user_id)

        return deferToThread(Sessions.load_tip_keys, self.session_id_cleartext)

    def store_tip_keys(self, entries):
        if entries is None or not self.has_tip_keys() or \
                not Sessions.tip_keys_still_valid(self.session_id_cleartext, self.session.user_id, self.tip_keys_epoch):
            return succeed(None)

        def check(_):
            # The session ended, or the keys of the user were removed, while
            # they were being written
            Sessions.tip_keys_still_valid(self.session_id_cleartext, self.session.user_id, self.tip_keys_epoch)

        # Failing, the keys are opened again by the following requests
        return deferToThread(Sessions.store_tip_keys, self.session_id_cleartext, entries) \
            .addCallback(check) \
            .addErrback(lambda f: log.err("Unable to keep the keys of the reports: %s", f.getErrorMessage()))


class TipsCollection(TipKeysCacheMixin, BaseHandler):
    """
    Handler dealing with submissions fetch
    """
    check_roles = {'receiver', 'transmitter'}

    @inlineCallbacks
    def get(self):
        cache = yield self.load_tip_keys()

        tips, entries = yield get_receivertips(self.request.tid,
                                               self.session,
                                               self.request.language,
                                               self.request.args,
                                               cache)

        yield self.store_tip_keys(entries)

        return tips


class Operations(BaseHandler):
    """
    Handler that enables to issue operations on submissions
    """
    check_roles = {'receiver', 'transmitter'}

    def put(self):
        request = self.validate_request(self.request.content.read(), requests.OpsDesc)

        return perform_tips_operation(self.request.tid,
                                      self.session,
                                      self.session.cc,
                                      request['operation'],
                                      request['args'])


class TipsSearch(TipKeysCacheMixin, BaseHandler):
    """
    Handler searching the label and the answers of the reports of a recipient

    A search decrypts the answers of all the reports of the user, in a thread
    of the transactions: the searches of a user are run one at a time, the
    following ones waiting for it, so that a user does not hold more than
    one of those threads (see also SEARCHES_PER_MINUTE_PER_USER).
    """
    check_roles = {'receiver', 'transmitter'}

    # {user id: the lock of its searches}
    locks = {}

    @inlineCallbacks
    def post(self):
        request = self.validate_request(self.request.content.read(), {'term': str})

        term = request['term'].strip().lower()
        if not term or len(term) > MAX_SEARCH_TERM_LENGTH:
            raise errors.InputValidationError

        user_id = self.session.user_id
        lock = self.locks.setdefault(user_id, DeferredLock())
        if len(lock.waiting) >= MAX_WAITING_SEARCHES:
            raise errors.ForbiddenOperation

        def release(result):
            lock.release()
            if not lock.locked and not lock.waiting:
                self.locks.pop(user_id, None)

            return result

        # A client disconnecting cancels the waiting, and not the search in
        # progress, that releases the lock once over
        yield lock.acquire()

        try:
            cache = yield self.load_tip_keys()
        except BaseException:
            release(None)
            raise

        d = search_receivertips(self.request.tid,
                                user_id,
                                self.session.cc,
                                term,
                                cache)
        d.addBoth(release)

        found, entries = yield shield(d)

        yield self.store_tip_keys(entries)

        return found
