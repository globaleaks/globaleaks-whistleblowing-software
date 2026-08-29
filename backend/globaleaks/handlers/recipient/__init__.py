# API handling recipient user functionalities
import json

from datetime import datetime

from sqlalchemy.sql.expression import func
from twisted.internet.defer import DeferredLock, inlineCallbacks, succeed
from twisted.internet.threads import deferToThread

from globaleaks import models
from globaleaks.handlers.base import BaseHandler
from globaleaks.orm import transact
from globaleaks.rest import errors
from globaleaks.sessions import Sessions, tip_key_copy_hash
from globaleaks.utils.crypto import GCE
from globaleaks.utils.log import log
from globaleaks.utils.utility import shield

import globaleaks.handlers.recipient.export
import globaleaks.handlers.recipient.insertion

from globaleaks.handlers.recipient.rtip import db_user_can_bypass_masking, redact_answers
from globaleaks.handlers.whistleblower.submission import index_answers, MAX_ANSWERS_DEPTH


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


def db_visible_contexts(session, receiver_id):
    """
    The channels whose reports are listed to all their recipients: the ones
    whose recipients are not selected by the whistleblower
    """
    return [context_id for (context_id,) in session.query(models.Context.id)
                                                   .join(models.ReceiverContext,
                                                         models.Context.id == models.ReceiverContext.context_id)
                                                   .filter(models.Context.allow_recipients_selection == False,
                                                           models.ReceiverContext.receiver_id == receiver_id)]


@transact
def get_receivertips(session, tid, receiver_id, user_key, language, args=None, cache=None):
    """
    Return the list of the reports of a recipient

    The list holds the label and the data in clear of each report, never its
    answers: they are searched by the server (see search_receivertips).

    :param session: An ORM session
    :param tid: The tenant ID
    :param receiver_id: The receiver ID
    :param user_key: The user key to be used for decrypting data
    :param language: The language to be used during data serialization
    :param cache: The keys kept for the session (see open_tip_keys)
    :return: A tuple (list of the reports, keys to be kept for the session or None)
    """
    if args is None:
        args = {}

    updated_after = get_timestamp_arg(args, b'updated_after', b'0')
    updated_before = get_timestamp_arg(args, b'updated_before', b'32503680000')

    filters = (models.InternalTip.tid == tid,
               models.InternalTip.update_date >= updated_after,
               models.InternalTip.update_date <= updated_before)

    I, R = models.InternalTip, models.ReceiverTip

    # The reports of the recipient
    own = session.query(R.id, R.access_date, R.last_access, R.crypto_tip_prv_key,
                        I.id, I.creation_date, I.last_access, I.update_date, I.expiration_date,
                        I.reminder_date, I.progressive, I.important, I.label, I.context_id, I.tor,
                        I.score, I.status, I.substatus, I.crypto_tip_pub_key) \
                 .filter(R.receiver_id == receiver_id, R.internaltip_id == I.id, *filters).all()

    ret = {}
    for row in own:
        ret[row[4]] = row

    # The other reports of its channels, listed without their contents, with
    # the dates of access of one of their recipients
    contexts = db_visible_contexts(session, receiver_id)
    others = {}
    if contexts:
        for row in session.query(I.id, I.creation_date, I.last_access, I.update_date, I.expiration_date,
                                 I.reminder_date, I.progressive, I.important, I.context_id, I.tor,
                                 I.score, I.status, I.substatus, R.access_date, R.last_access) \
                          .filter(I.context_id.in_(contexts), R.internaltip_id == I.id, *filters):
            if row[0] not in ret:
                others.setdefault(row[0], row)

        if accessible or itip.id not in dict_ret:
            dict_ret[itip.id] = {
                'id': itip.id,
                'creation_date': itip.creation_date,
                'access_date': rtip.access_date,
                'last_access': itip.last_access,
                'update_date': itip.update_date,
                'expiration_date': itip.expiration_date,
                'reminder_date': itip.reminder_date,
                'progressive': itip.progressive,
                'important': itip.important,
                'label': label,
                'updated': rtip.last_access < itip.update_date,
                'context_id': itip.context_id,
                'tor': itip.tor,
                'answers': answers,
                'score': itip.score,
                'status': itip.status,
                'substatus': itip.substatus,
                'receiver_count': 0,
                'receiver_ids': [],
                'subscription': subscription,
                'accessible': accessible
            }

    # Fetch the receivers who have access to each visible report: the
    # aggregation stays scoped to the reports being listed
    if dict_ret:
        for itip_id, rcv_id in session.query(models.ReceiverTip.internaltip_id,
                                             models.ReceiverTip.receiver_id) \
                                      .filter(models.ReceiverTip.internaltip_id.in_(dict_ret.keys())):
            dict_ret[itip_id]['receiver_ids'].append(rcv_id)
            dict_ret[itip_id]['receiver_count'] += 1

    identities = {itip_id: creation_date for itip_id, creation_date in
                  session.query(models.InternalTipData.internaltip_id, models.InternalTipData.creation_date)
                         .filter(models.InternalTipData.key == 'whistleblower_identity',
                                 models.InternalTipData.internaltip_id.in_([row[4] for row in own] + [x[0] for x in others]))}

    def subscription(itip_id, creation_date):
        if itip_id not in identities:
            return 0

        return 1 if identities[itip_id] == creation_date else 2

    tips = []
    for (_, access_date, rtip_last_access, _, itip_id, creation_date, last_access, update_date,
         expiration_date, reminder_date, progressive, important, label, context_id, tor,
         score, status, substatus, crypto_tip_pub_key) in own:
        if label and crypto_tip_pub_key:
            label = GCE.content_decrypt_b64(keys[itip_id], label).decode()

        tips.append({
            'id': itip_id,
            'creation_date': creation_date,
            'access_date': access_date,
            'last_access': last_access,
            'update_date': update_date,
            'expiration_date': expiration_date,
            'reminder_date': reminder_date,
            'progressive': progressive,
            'important': important,
            'label': label,
            'updated': rtip_last_access < update_date,
            'context_id': context_id,
            'tor': tor,
            'score': score,
            'status': status,
            'substatus': substatus,
            'receiver_count': 0,
            'subscription': subscription(itip_id, creation_date),
            'accessible': True
        })

    for (itip_id, creation_date, last_access, update_date, expiration_date, reminder_date,
         progressive, important, context_id, tor, score, status, substatus,
         access_date, rtip_last_access) in others:
        tips.append({
            'id': itip_id,
            'creation_date': creation_date,
            'access_date': access_date,
            'last_access': last_access,
            'update_date': update_date,
            'expiration_date': expiration_date,
            'reminder_date': reminder_date,
            'progressive': progressive,
            'important': important,
            'label': '',
            'updated': rtip_last_access < update_date,
            'context_id': context_id,
            'tor': tor,
            'score': score,
            'status': status,
            'substatus': substatus,
            'receiver_count': 0,
            'subscription': subscription(itip_id, creation_date),
            'accessible': False
        })

    # The number of recipients having access to each report
    if tips:
        counts = dict(session.query(R.internaltip_id, func.count(R.id))
                             .filter(R.internaltip_id.in_([tip['id'] for tip in tips]))
                             .group_by(R.internaltip_id))
        for tip in tips:
            tip['receiver_count'] = counts.get(tip['id'], 0)

    return tips, wraps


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
    check_roles = 'receiver'

    @inlineCallbacks
    def get(self):
        cache = yield self.load_tip_keys()

        tips, entries = yield get_receivertips(self.request.tid,
                                               self.session.user_id,
                                               self.session.cc,
                                               self.request.language,
                                               self.request.args,
                                               cache)

        yield self.store_tip_keys(entries)

        return tips


class TipsSearch(TipKeysCacheMixin, BaseHandler):
    """
    Handler searching the label and the answers of the reports of a recipient

    A search decrypts the answers of all the reports of the user, in a thread
    of the transactions: the searches of a user are run one at a time, the
    following ones waiting for it, so that a user does not hold more than
    one of those threads (see also SEARCHES_PER_MINUTE_PER_USER).
    """
    check_roles = 'receiver'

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
