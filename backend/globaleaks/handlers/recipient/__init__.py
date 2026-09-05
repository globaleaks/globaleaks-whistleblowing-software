# API handling recipient user functionalities
import json

from datetime import datetime

from nacl.encoding import Base64Encoder
from sqlalchemy.orm import aliased
from sqlalchemy.sql.expression import and_, or_

import globaleaks.handlers.recipient.export
import globaleaks.handlers.exchange
import globaleaks.handlers.recipient.insertion

from globaleaks import models
from globaleaks.handlers.base import BaseHandler
from globaleaks.handlers.recipient.rtip import db_grant_tip_access, db_revoke_tip_access, db_notify_grant_access, db_user_can_bypass_masking, redact_answers
from globaleaks.handlers.whistleblower.submission import index_answers
from globaleaks.models import get_localized_values
from globaleaks.orm import db_log, transact
from globaleaks.rest import requests, errors
from globaleaks.utils.crypto import GCE
from globaleaks.utils.utility import datetime_never
from globaleaks.handlers.exchange import db_get_presented_context_id


@transact
def get_receivertips(session, tid, user_session, language, args=None):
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

    args = args or {}
    updated_after = datetime.fromtimestamp(int(args.get(b'updated_after', [b'0'])[0]))
    updated_before = datetime.fromtimestamp(int(args.get(b'updated_before', [b'32503680000'])[0]))

    receiver_ids_by_itip = {}

    # Fetch number of receivers ids who have access to each report
    for itip_id, receiver_id in session.query(models.ReceiverTip.internaltip_id,
                                              models.ReceiverTip.receiver_id) \
                                       .filter(models.User.id == models.ReceiverTip.receiver_id,
                                               models.User.tid == models.InternalTip.tid,
                                               models.InternalTip.id == models.ReceiverTip.internaltip_id):
        receiver_ids_by_itip.setdefault(itip_id, []).append(receiver_id)

    # Retrieve all channels that include this recipient, but only if
    # the recipients of those channels are not selectable.
    receiver_contexts = [
        context_id[0] for context_id in session.query(models.Context.id)
                                               .join(models.ReceiverContext,
                                                     models.Context.id == models.ReceiverContext.context_id)
                                               .filter(models.Context.allow_recipients_selection == False,
                                                       models.ReceiverContext.receiver_id == user_id
                                                      ).all()
    ]

    # Reached from its origin by whoever holds it: the report it was filed from, or the request
    origin_rtip = aliased(models.ReceiverTip)
    origin_held = session.query(models.InternalTipTransmission) \
                         .filter(models.InternalTipTransmission.transmitting_internaltip_id == models.InternalTip.id,
                                 origin_rtip.internaltip_id == models.InternalTipTransmission.internaltip_id,
                                 origin_rtip.receiver_id == user_id) \
                         .exists()

    dict_ret = dict()
    can_transmit = globaleaks.handlers.exchange.db_can_transmit(session, tid)

    context_cache = {}

    def get_context_info(context_id):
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

    # Fetch rtip, internaltip and associated questionnaire schema
    for rtip, itip, itip_answers, data in session.query(models.ReceiverTip,
                                                   models.InternalTip,
                                                   models.InternalTipAnswers,
                                                   models.InternalTipData) \
                                            .join(models.InternalTipData,
                                                  and_(models.InternalTipData.internaltip_id == models.InternalTip.id,
                                                       models.InternalTipData.key == 'whistleblower_identity'),
                                                  isouter=True) \
                                            .filter(or_(models.InternalTip.context_id.in_(receiver_contexts),
                                                        models.ReceiverTip.receiver_id == user_id),
                                                    # Listed to the owning site, and to the other
                                                    # side only where it cannot reach it through the
                                                    # origin
                                                    or_(models.InternalTip.type != 'exchange',
                                                        models.InternalTip.tid == tid,
                                                        ~origin_held),
                                                    models.InternalTip.update_date >= updated_after,
                                                    models.InternalTip.update_date <= updated_before,
                                                    models.InternalTip.id == models.ReceiverTip.internaltip_id,
                                                    models.InternalTipAnswers.internaltip_id == models.ReceiverTip.internaltip_id) \
                                            .group_by(models.ReceiverTip.id):
        answers = itip_answers.answers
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
        if itip.crypto_tip_pub_key and accessible and rtip.crypto_tip_prv_key:
            tip_key = GCE.asymmetric_decrypt(user_key, Base64Encoder.decode(rtip.crypto_tip_prv_key))

    # The reports of the recipient
    own = session.query(R.id, R.access_date, R.last_access, R.crypto_tip_prv_key,
                        I.id, I.creation_date, I.last_access, I.update_date, I.expiration_date,
                        I.reminder_date, I.progressive, I.important, I.label, I.context_id, I.tor,
                        I.score, I.status, I.substatus, I.crypto_tip_pub_key) \
                 .filter(R.receiver_id == receiver_id, R.internaltip_id == I.id, *filters).all()

            answers = json.loads(GCE.asymmetric_decrypt(tip_key, Base64Encoder.decode(answers.encode())).decode())
            index_answers(answers)
        elif itip.crypto_tip_pub_key:
            # remove useless and unusable crypted data
            answers = ""
            label = ""

        can_communicate = globaleaks.handlers.exchange.db_can_communicate_report(session, tid, itip)

        if data is None:
            subscription = 0
        elif data.creation_date == itip.creation_date:
            subscription = 1
        else:
            subscription = 2

        receiver_count = len(receiver_ids_by_itip.get(itip.id, []))
        if itip.type == 'request' and tid != itip.tid:
            receiver_count = 1

        context_info = get_context_info(context_id)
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
                'answers': answers,
                'score': itip.score,
                'status': itip.status,
                'substatus': itip.substatus,
                'receiver_count': receiver_count,
                'receiver_ids': receiver_ids_by_itip.get(itip.id, []),
                'subscription': subscription,
                'accessible': accessible
            }

    # The list shows the answers: the redactions apply here too
    if dict_ret and not db_user_can_bypass_masking(session, user_id):
        redactions_by_itip = {}
        for redaction in session.query(models.Redaction) \
                                .filter(models.Redaction.internaltip_id.in_(dict_ret.keys())):
            redactions_by_itip.setdefault(redaction.internaltip_id, []).append(redaction)

    def subscription(itip_id, creation_date):
        if itip_id not in identities:
            return 0

    ret = list(dict_ret.values())
    reports_by_context = {}
    for report in ret:
        reports_by_context.setdefault(report['context_id'], []).append(report)

    for reports in reports_by_context.values():
        reports.sort(key=lambda r: (r['creation_date'], r['progressive']))
        for index, report in enumerate(reports, start=1):
            context_order = get_context_info(report['context_id'])['order']
            report['channel_progressive'] = index
            report['context_count'] = index
            report['channel_progressive_sort_key'] = f'{context_order:08d}-{index:08d}'

    return ret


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
                             I.id, I.progressive, I.label, I.crypto_tip_pub_key, A.answers) \
                      .outerjoin(A, A.internaltip_id == I.id) \
                      .filter(R.receiver_id == receiver_id, R.internaltip_id == I.id, I.tid == tid):
        rows.setdefault(row[2], row[:6])
        if row[6] is not None:
            answers.setdefault(row[2], []).append(row[6])

    rows = list(rows.values())

    keys, wraps = {}, None
    if user_key:
        keys, wraps = open_tip_keys(user_key, cache, [(row[2], row[1]) for row in rows if row[5]], True)

    redactions = {}
    if not db_user_can_bypass_masking(session, receiver_id):
        for redaction in session.query(models.Redaction) \
                                .filter(models.Redaction.internaltip_id == R.internaltip_id,
                                        R.receiver_id == receiver_id):
            redactions.setdefault(redaction.internaltip_id, []).append(redaction)

    found = []
    for _, _, itip_id, progressive, label, crypto_tip_pub_key in rows:
        tip_key = keys.get(itip_id)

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
        return get_receivertips(self.request.tid,
                                self.session,
                                self.request.language,
                                self.request.args)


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
