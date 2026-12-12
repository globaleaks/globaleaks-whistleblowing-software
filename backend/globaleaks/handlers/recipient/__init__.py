# API handling recipient user functionalities
import json

from datetime import datetime

from sqlalchemy.sql.expression import func, and_, or_

from globaleaks import models
from globaleaks.handlers.base import BaseHandler
from globaleaks.orm import transact
from globaleaks.rest import errors
from globaleaks.utils.crypto import GCE

import globaleaks.handlers.recipient.export
import globaleaks.handlers.recipient.insertion

from globaleaks.handlers.recipient.rtip import db_user_can_bypass_masking, redact_answers
from globaleaks.handlers.whistleblower.submission import index_answers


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


@transact
def get_receivertips(session, tid, receiver_id, user_key, language, args=None):
    """
    Return list of submissions received by the specified receiver

    :param session: An ORM session
    :param tid: The tenant ID
    :param receiver_id: The receiver ID
    :param user_key: The user key to be used for decrypting data
    :param language: The language to be used during data serialization
    :return: A list of submissions descriptors
    """
    if args is None:
        args = {}

    # The key of the user is deserialized once for all its reports
    decrypt = GCE.asymmetric_decryptor_b64(user_key) if user_key else None

    updated_after = get_timestamp_arg(args, b'updated_after', b'0')
    updated_before = get_timestamp_arg(args, b'updated_before', b'32503680000')

    # Retrieve all channels that include this recipient, but only if
    # the recipients of those channels are not selectable.
    receiver_contexts = [
        context_id[0] for context_id in session.query(models.Context.id)
                                               .join(models.ReceiverContext,
                                                     models.Context.id == models.ReceiverContext.context_id)
                                               .filter(models.Context.allow_recipients_selection == False,
                                                       models.ReceiverContext.receiver_id == receiver_id
                                                      ).all()
    ]

    dict_ret = dict()
    # Fetch rtip, internaltip and associated questionnaire schema
    for rtip, itip, answers, data in session.query(models.ReceiverTip,
                                                   models.InternalTip,
                                                   models.InternalTipAnswers,
                                                   models.InternalTipData) \
                                            .join(models.InternalTipData,
                                                  and_(models.InternalTipData.internaltip_id == models.InternalTip.id,
                                                       models.InternalTipData.key == 'whistleblower_identity'),
                                                  isouter=True) \
                                            .filter(or_(models.InternalTip.context_id.in_(receiver_contexts),
                                                        models.ReceiverTip.receiver_id == receiver_id),
                                                    models.InternalTip.tid == tid,
                                                    models.InternalTip.update_date >= updated_after,
                                                    models.InternalTip.update_date <= updated_before,
                                                    models.InternalTip.id == models.ReceiverTip.internaltip_id,
                                                    models.InternalTipAnswers.internaltip_id == models.ReceiverTip.internaltip_id) \
                                            .group_by(models.ReceiverTip.id):
        answers = answers.answers  # noqa: PLW2901
        label = itip.label
        accessible = rtip.receiver_id == receiver_id
        if not accessible:
            # redact contents of reports the current recipient is not assigned to
            answers = ""  # noqa: PLW2901
            label = ""
        elif itip.crypto_tip_pub_key:
            tip_key = decrypt(rtip.crypto_tip_prv_key)

            if label:
                label = GCE.content_decrypt_b64(tip_key, label).decode()

            answers = json.loads(GCE.content_decrypt_b64(tip_key, answers).decode())  # noqa: PLW2901
            # Index the answers as decrypt_tip does so that a temporary mask,
            # matched by field key and answer index, can be applied below.
            index_answers(answers)

        if data is None:
            subscription = 0
        elif data.creation_date == itip.creation_date:
            subscription = 1
        else:
            subscription = 2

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
                'subscription': subscription,
                'accessible': accessible
            }

    # Fetch number of receivers who have access to each visible report
    if dict_ret:
        for itip_id, count in session.query(models.ReceiverTip.internaltip_id,
                                            func.count(models.ReceiverTip.id)) \
                                     .filter(models.ReceiverTip.internaltip_id.in_(dict_ret.keys())) \
                                     .group_by(models.ReceiverTip.internaltip_id):
            dict_ret[itip_id]['receiver_count'] = count

    # Mask the returned answers
    if dict_ret and not db_user_can_bypass_masking(session, receiver_id):
        redactions_by_itip = {}
        for redaction in session.query(models.Redaction) \
                                .filter(models.Redaction.internaltip_id.in_(dict_ret.keys())):
            redactions_by_itip.setdefault(redaction.internaltip_id, []).append(redaction)

        for itip_id, entry in dict_ret.items():
            redactions = redactions_by_itip.get(itip_id)
            if redactions and isinstance(entry['answers'], dict):
                redact_answers(entry['answers'], redactions)

    return list(dict_ret.values())


class TipsCollection(BaseHandler):
    """

    Handler dealing with submissions fetch
    """
    check_roles = 'receiver'

    def get(self):
        return get_receivertips(self.request.tid,
                                self.session.user_id,
                                self.session.cc,
                                self.request.language,
                                self.request.args)
