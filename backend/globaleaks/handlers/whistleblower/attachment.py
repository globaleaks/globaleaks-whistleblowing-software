# Handler dealing with submissions file uploads and subsequent submissions attachments


from globaleaks import models
from globaleaks.handlers.base import BaseHandler, db_tip_key, with_tip_key
from globaleaks.models import serializers
from globaleaks.orm import db_log, db_write_lock, transact
from globaleaks.utils.crypto import GCE
from globaleaks.utils.utility import datetime_now
from globaleaks.utils.websocket import db_push_report_update


@transact
def _register_ifile_on_db(session, tid, internaltip_id, uploaded_file, tip_keys=None):
    """
    Register a file on the database

    :param session: An ORM session
    :param tid: A tenant id
    :param internaltip_id: A id of the submission on which attaching the file
    :param uploaded_file: A file to be attached
    :return: A descriptor of the file
    """
    db_write_lock(session)

    now = datetime_now()

    itip = session.query(models.InternalTip) \
                  .filter(models.InternalTip.id == internaltip_id,
                          models.InternalTip.status != 'closed',
                          models.InternalTip.tid == tid).one()

    itip.update_date = now
    itip.last_access = now
    db_push_report_update(session, itip.id)

    if itip.crypto_tip_pub_key:
        # Encrypted in a copy: the transaction may be performed again
        uploaded_file = dict(uploaded_file)
        tip_prv_key = db_tip_key(tip_keys, itip.crypto_tip_prv_key)
        for k in ['name', 'type', 'size', 'hash_sha256', 'hash_sha512']:
            uploaded_file[k] = GCE.content_encrypt_b64(itip.crypto_tip_pub_key, str(uploaded_file[k]), tip_prv_key)

    new_file = models.InternalFile()
    new_file.id = uploaded_file['filename']
    new_file.name = uploaded_file['name']
    new_file.content_type = uploaded_file['type']
    new_file.size = uploaded_file['size']
    new_file.reference_id = uploaded_file['reference_id']
    new_file.internaltip_id = internaltip_id
    new_file.hash_sha256 = uploaded_file['hash_sha256']
    new_file.hash_sha512 = uploaded_file['hash_sha512']

    if uploaded_file['submission']:
        new_file.creation_date = itip.creation_date

    session.add(new_file)

    db_log(session, tid=tid, type='whistleblower_upload_file', user_id=internaltip_id, object_id=internaltip_id, data={'file_id': new_file.id})

    return serializers.serialize_ifile(session, new_file)


def register_ifile_on_db(tid, internaltip_id, uploaded_file, user_cc=None):
    """
    Perform _register_ifile_on_db with the key of the report, decrypted in a thread (see with_tip_key)
    """
    return with_tip_key(tid, 'whistleblower', internaltip_id, internaltip_id, user_cc, _register_ifile_on_db, tid, internaltip_id, uploaded_file)


class SubmissionAttachment(BaseHandler):
    """
    Whistleblower interface to upload a new file for a non-finalized submission
    """
    check_roles = 'whistleblower'
    upload_handler = True

    def post(self):
        self.uploaded_file['submission'] = True
        self.session.files.append(self.uploaded_file)


class PostSubmissionAttachment(SubmissionAttachment):
    """
    Whistleblower interface to upload a new file for an existing submission
    """
    check_roles = 'whistleblower'
    upload_handler = True

    def post(self):
        self.uploaded_file['submission'] = False

        return register_ifile_on_db(self.request.tid, self.session.user_id, self.uploaded_file, self.session.cc)
