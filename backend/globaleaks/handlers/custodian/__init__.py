# Handlers dealing with custodian user functionalities

from nacl.encoding import Base64Encoder
from nacl.exceptions import CryptoError

from globaleaks import models
from globaleaks.handlers.admin.context import admin_serialize_context
from globaleaks.handlers.admin.node import db_admin_serialize_node
from globaleaks.handlers.admin.notification import db_get_notification
from globaleaks.handlers.base import BaseHandler, db_tip_key, with_tip_key
from globaleaks.handlers.public import db_get_submission_statuses
from globaleaks.handlers.user import user_serialize_user
from globaleaks.models import serializers
from globaleaks.orm import db_log, db_write_lock, transact
from globaleaks.rest import requests
from globaleaks.state import State
from globaleaks.utils.crypto import GCE
from globaleaks.utils.templating import Templating, mail_uses_smtp2
from globaleaks.utils.utility import datetime_now


def db_get_custodians(session, tid):
    """
    Return the custodians of a site that answer the identity access requests

    :param session: An ORM session
    :param tid: A tenant ID
    """
    return session.query(models.User).filter(models.User.tid == tid,
                                             models.User.role == 'custodian',
                                             models.User.enabled.is_(True))


def db_share_identity_access_requests(session, tid, custodian_id, cc, custodians):
    """
    Give some custodians the identity access requests a custodian holds and they miss, with the key
    of each report passed from the private key of the holder to theirs; a custodian not holding a key
    yet takes them at a later round

    :param session: An ORM session
    :param tid: A tenant ID
    :param custodian_id: The ID of the custodian holding the requests
    :param cc: The private key of the custodian holding the requests
    :param custodians: The custodians to give the requests to
    """
    custodians = [c for c in custodians if c.id != custodian_id]
    if not custodians:
        return

    for iarc in session.query(models.IdentityAccessRequestCustodian) \
                       .filter(models.IdentityAccessRequestCustodian.custodian_id == custodian_id,
                               models.IdentityAccessRequestCustodian.identityaccessrequest_id == models.IdentityAccessRequest.id,
                               models.IdentityAccessRequest.internaltip_id == models.InternalTip.id,
                               models.InternalTip.tid == tid).all():
        if iarc.crypto_tip_prv_key and not cc:
            continue

        held = {x[0] for x in session.query(models.IdentityAccessRequestCustodian.custodian_id)
                                     .filter(models.IdentityAccessRequestCustodian.identityaccessrequest_id == iarc.identityaccessrequest_id)}

        missing = [c for c in custodians
                   if c.id not in held and (c.crypto_pub_key or not iarc.crypto_tip_prv_key)]
        if not missing:
            continue

        crypto_tip_prv_key = None
        if iarc.crypto_tip_prv_key:
            try:
                crypto_tip_prv_key = GCE.asymmetric_decrypt(cc, Base64Encoder.decode(iarc.crypto_tip_prv_key))
            except (ValueError, CryptoError):
                # A key the holder no longer opens, as after a reset without recovery
                continue

        for custodian in missing:
            new_iarc = models.IdentityAccessRequestCustodian()
            new_iarc.identityaccessrequest_id = iarc.identityaccessrequest_id
            new_iarc.custodian_id = custodian.id
            if crypto_tip_prv_key is not None:
                new_iarc.crypto_tip_prv_key = Base64Encoder.encode(GCE.asymmetric_encrypt(custodian.crypto_pub_key, crypto_tip_prv_key))
            session.add(new_iarc)


@transact
def get_identityaccessrequest_list(session, tid, user_id, user_key):
    ret = []

    # The key of the user is deserialized once for all the requests
    decrypt = GCE.asymmetric_decryptor_b64(user_key) if user_key else None

    for iarc, iar, itip in session.query(models.IdentityAccessRequestCustodian, models.IdentityAccessRequest, models.InternalTip) \
                            .filter(models.IdentityAccessRequestCustodian.identityaccessrequest_id == models.IdentityAccessRequest.id,
                                    models.IdentityAccessRequestCustodian.custodian_id == user_id,
                                    models.IdentityAccessRequest.internaltip_id == models.InternalTip.id,
                                    models.InternalTip.tid == tid) \
                            .order_by(models.IdentityAccessRequest.request_date.desc()):
        elem = serializers.serialize_identityaccessrequest(session, iar)
        elem['submission_progressive'] = itip.progressive
        elem['submission_date'] = itip.creation_date

        if iarc.crypto_tip_prv_key:
            crypto_tip_prv_key = decrypt(iarc.crypto_tip_prv_key)

            if elem['request_motivation']:
                elem['request_motivation'] = GCE.content_decrypt_b64(crypto_tip_prv_key, elem['request_motivation']).decode()

            if elem['reply_motivation']:
                elem['reply_motivation'] = GCE.content_decrypt_b64(crypto_tip_prv_key, elem['reply_motivation']).decode()

        ret.append(elem)

    return ret


def db_create_identity_access_reply_notifications(session, itip, iar):
    """
    Transaction for the creation of notifications related to identity access replies
    :param session: An ORM session
    :param itip: A itip ID of the tip involved in the request
    :param iar: A identity access request model
    """
    notif = State.tenants[itip.tid].cache.notification
    if notif and not notif.enable_receiver_notification_emails:
        return

    for user, rtip in session.query(models.User, models.ReceiverTip) \
                             .filter(models.User.id == models.ReceiverTip.receiver_id,
                                     models.ReceiverTip.internaltip_id == itip.id,
                                     models.ReceiverTip.enable_notifications.is_(True),
                                     models.User.notification.is_(True)):
        context = session.query(models.Context).filter(models.Context.id == itip.context_id).one()

        data = {
            'type': 'identity_access_authorized' if iar.reply == 'authorized' else 'identity_access_denied'
        }

        data['user'] = user_serialize_user(session, user, user.language)
        data['tip'] = serializers.serialize_rtip(session, itip, rtip, user.language)
        data['context'] = admin_serialize_context(session, context, user.language)
        data['iar'] = serializers.serialize_identityaccessrequest(session, iar)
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


@transact
def _update_identityaccessrequest(session, tid, user_id, identityaccessrequest_id, request, tip_keys=None):
    db_write_lock(session)

    iar, iarc, itip = session.query(models.IdentityAccessRequest, models.IdentityAccessRequestCustodian, models.InternalTip) \
                             .filter(models.IdentityAccessRequest.id == identityaccessrequest_id,
                                     models.IdentityAccessRequestCustodian.identityaccessrequest_id == models.IdentityAccessRequest.id,
                                     models.IdentityAccessRequestCustodian.custodian_id == user_id,
                                     models.InternalTip.id == models.IdentityAccessRequest.internaltip_id,
                                     models.InternalTip.tid == tid).one()

    if request['reply_motivation'] and itip.crypto_tip_pub_key:
        # Encrypted in a copy: the transaction may be performed again
        request = dict(request)
        tip_prv_key = db_tip_key(tip_keys, iarc.crypto_tip_prv_key)
        request['reply_motivation'] = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, request['reply_motivation'], tip_prv_key)

    if iar.reply == 'pending':
        iar.reply_date = datetime_now()
        iar.reply_user_id = user_id
        iar.reply = request['reply']
        iar.reply_motivation = request['reply_motivation']

        if request['reply'] == 'authorized':
            db_log(session, tid=tid, type='authorize_identity_access', user_id=user_id, object_id=itip.id)
        elif request['reply'] == 'denied':
            db_log(session, tid=tid, type='deny_identity_access', user_id=user_id, object_id=itip.id)

        db_create_identity_access_reply_notifications(session, itip, iar)

    return serializers.serialize_identityaccessrequest(session, iar)


def update_identityaccessrequest(tid, user_id, identityaccessrequest_id, request, user_cc=None):
    """
    Perform _update_identityaccessrequest with the key of the report, decrypted in a thread (see with_tip_key)
    """
    return with_tip_key(tid, 'custodian', user_id, identityaccessrequest_id, user_cc, _update_identityaccessrequest, tid, user_id, identityaccessrequest_id, request)


class IdentityAccessRequestInstance(BaseHandler):
    """
    This handler allow custodians to manage an identity access request by a receiver
    """
    check_roles = 'custodian'

    def put(self, identityaccessrequest_id):
        request = self.validate_request(self.request.content.read(), requests.CustodianIdentityAccessRequestDesc)
        return update_identityaccessrequest(self.request.tid,
                                            self.session.user_id,
                                            identityaccessrequest_id,
                                            request,
                                            self.session.cc)


class IdentityAccessRequestsCollection(BaseHandler):
    """
    This handler allow custodians to manage an identity access request by a receiver
    """
    check_roles = 'custodian'

    def get(self):
        return get_identityaccessrequest_list(self.request.tid, self.session.user_id, self.session.cc)
