from twisted.internet.defer import inlineCallbacks

from globaleaks import models
from globaleaks.handlers.recipient import rtip
from globaleaks.handlers.whistleblower import attachment, wbtip
from globaleaks.jobs.delivery import Delivery
from globaleaks.orm import transact
from globaleaks.rest import errors
from globaleaks.tests import helpers
from globaleaks.utils import rekeying

file_content = b'Hello World'


@transact
def mask_receiverfile(session, itip_id, rfile_id):
    redaction = models.Redaction()
    redaction.reference_id = rfile_id
    redaction.entry = '0'
    redaction.internaltip_id = itip_id
    redaction.temporary_redaction = [{'start': '-inf', 'end': 'inf'}]
    redaction.permanent_redaction = []
    session.add(redaction)


@transact
def set_redaction_privileges(session, user_id, value):
    user = session.query(models.User).get(user_id)
    user.can_mask_information = value
    user.can_redact_information = value


class TestWBFileWorkFlow(helpers.TestHandlerWithPopulatedDB):
    _handler = None

    @inlineCallbacks
    def test_get(self):
        yield self.perform_full_submission_actions()

        self._handler = rtip.ReceiverFileUpload
        rtips_desc = yield self.get_rtips()
        for rtip_desc in rtips_desc:
            attachment = self.get_dummy_attachment(content=file_content)
            handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'], attachment=attachment)
            yield handler.post(rtip_desc['id'])

        yield Delivery().run()

        # The whistleblower can download recipient files until they are masked.
        self._handler = wbtip.ReceiverFileDownload
        wbtips_desc = yield self.get_wbtips()
        for wbtip_desc in wbtips_desc:
            rfiles_desc = yield self.get_rfiles(wbtip_desc['id'])
            for rfile_desc in rfiles_desc:
                handler = self.request(role='whistleblower', user_id=wbtip_desc['id'])
                yield handler.get(rfile_desc['id'])
                self.assertEqual(handler.request.getResponseBody(), file_content)

        # A recipient masks every recipient file.
        rtips_desc = yield self.get_rtips()
        for rtip_desc in rtips_desc:
            for rfile_desc in rtip_desc['rfiles']:
                yield mask_receiverfile(rtip_desc['id'], rfile_desc['id'])

        # The whistleblower can no longer download the masked files.
        self._handler = wbtip.ReceiverFileDownload
        wbtips_desc = yield self.get_wbtips()
        for wbtip_desc in wbtips_desc:
            rfiles_desc = yield self.get_rfiles(wbtip_desc['id'])
            for rfile_desc in rfiles_desc:
                handler = self.request(role='whistleblower', user_id=wbtip_desc['id'])
                yield self.assertFailure(handler.get(rfile_desc['id']), errors.ForbiddenOperation)

        # A recipient entitled to mask/redact keeps access to the masked file
        # (the populated recipient holds both permissions).
        self._handler = rtip.ReceiverFileDownload
        rtips_desc = yield self.get_rtips()
        for rtip_desc in rtips_desc:
            for rfile_desc in rtip_desc['rfiles']:
                handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
                yield handler.get(rfile_desc['id'])
                self.assertTrue(handler.request.getResponseBody())

        # The keys of the files of the reports can be upgraded again
        self.assertFalse(rekeying.files_in_use)

        # A recipient without the permission cannot download the masked file.
        rtips_desc = yield self.get_rtips()
        for rtip_desc in rtips_desc:
            yield set_redaction_privileges(rtip_desc['receiver_id'], False)
            for rfile_desc in rtip_desc['rfiles']:
                handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
                yield self.assertFailure(handler.get(rfile_desc['id']), errors.ForbiddenOperation)

    @inlineCallbacks
    def test_personal_rfile_not_accessible_to_other_recipients(self):
        yield self.perform_full_submission_actions()

        # Receiver1 uploads a recipient file marked personal on a shared report.
        self._handler = rtip.ReceiverFileUpload
        rtips_desc = yield self.get_rtips()
        rtip_desc = rtips_desc[0]
        attachment = self.get_dummy_attachment(content=file_content)
        attachment['visibility'] = b'personal'
        handler = self.request(role='receiver', user_id=self.dummyReceiver_1['id'], attachment=attachment)
        yield handler.post(rtip_desc['id'])

        rtips_desc = yield self.get_rtips()
        rfile_id = rtips_desc[0]['rfiles'][0]['id']

        # The author can download their own personal file.
        self._handler = rtip.ReceiverFileDownload
        handler = self.request(role='receiver', user_id=self.dummyReceiver_1['id'])
        yield handler.get(rfile_id)
        self.assertTrue(handler.request.getResponseBody())

        # Another recipient on the same report cannot, even knowing its UUID.
        handler = self.request(role='receiver', user_id=self.dummyReceiver_2['id'])
        yield self.assertFailure(handler.get(rfile_id), errors.ResourceNotFound)

    @inlineCallbacks
    def test_upload_requires_a_valid_visibility(self):
        # The visibility is a parameter of the upload: missing, or of a value
        # that is not a visibility, it is refused in place of failing.
        yield self.perform_full_submission_actions()

        self._handler = rtip.ReceiverFileUpload
        rtip_desc = (yield self.get_rtips())[0]

        for visibility in ['', b'', b'invalid', b'\xff']:
            attachment = self.get_dummy_attachment(content=file_content)
            attachment['visibility'] = visibility
            handler = self.request(role='receiver', user_id=self.dummyReceiver_1['id'], attachment=attachment)
            yield self.assertFailure(handler.post(rtip_desc['id']), errors.InputValidationError)

        rtip_desc = (yield self.get_rtips())[0]
        self.assertEqual(rtip_desc['rfiles'], [])

    @inlineCallbacks
    def test_upload_not_written_is_not_registered(self):
        # A file registered and not written to disk would be offered to the
        # whistleblower and never served
        yield self.perform_full_submission_actions()

        def write_rfile_to_disk(uploaded_file, crypto_key):
            raise OSError("No space left on device")

        self.patch(rtip, 'write_rfile_to_disk', write_rfile_to_disk)

        self._handler = rtip.ReceiverFileUpload
        rtip_desc = (yield self.get_rtips())[0]

        attachment = self.get_dummy_attachment(content=file_content)
        handler = self.request(role='receiver', user_id=self.dummyReceiver_1['id'], attachment=attachment)
        yield self.assertFailure(handler.post(rtip_desc['id']), OSError)

        rtip_desc = (yield self.get_rtips())[0]
        self.assertEqual(rtip_desc['rfiles'], [])


@transact
def get_logs_of_the_files_and_of_the_redactions(session):
    itip_ids = {itip_id for (itip_id,) in session.query(models.InternalTip.id)}

    return itip_ids, [(log.type, log.object_id, log.data) for log in session.query(models.AuditLog).filter(
        models.AuditLog.type.in_(['upload_file', 'access_file', 'whistleblower_upload_file',
                                  'whistleblower_access_file', 'update_redaction']))]


class TestLogsOfTheFilesAndOfTheRedactions(helpers.TestHandlerWithPopulatedDB):
    @inlineCallbacks
    def test_the_logs_name_the_report(self):
        # The logs of the files and of the redactions of a report name the
        # report, as every other log of it, and their object in the data: the
        # logs of a report are found, and kept by the cleaning, by its id
        yield self.perform_full_submission_actions()

        rtip_desc = (yield self.get_rtips())[0]

        self._handler = attachment.PostSubmissionAttachment
        yield self.request(role='whistleblower', user_id=rtip_desc['id']).post()

        self._handler = rtip.ReceiverFileUpload
        handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'],
                               attachment=self.get_dummy_attachment(content=file_content))
        yield handler.post(rtip_desc['id'])
        yield Delivery().run()

        rtip_desc = (yield self.get_rtips())[0]

        self._handler = rtip.ReceiverFileDownload
        yield self.request(role='receiver', user_id=rtip_desc['receiver_id']).get(rtip_desc['rfiles'][0]['id'])

        self._handler = rtip.WhistleblowerFileDownload
        yield self.request(role='receiver', user_id=rtip_desc['receiver_id']).get(rtip_desc['wbfiles'][0]['id'])

        self._handler = wbtip.ReceiverFileDownload
        yield self.request(role='whistleblower', user_id=rtip_desc['id']).get(rtip_desc['rfiles'][0]['id'])

        self._handler = rtip.RTipRedactionCollection
        yield self.request({'internaltip_id': rtip_desc['id'],
                            'reference_id': rtip_desc['questionnaires'][0]['steps'][0]['id'],
                            'entry': '0',
                            'permanent_redaction': [],
                            'temporary_redaction': [{'start': 0, 'end': 0}]},
                           role='receiver', user_id=rtip_desc['receiver_id']).post()

        itip_ids, logs = yield get_logs_of_the_files_and_of_the_redactions()

        self.assertEqual({log_type for log_type, _, _ in logs},
                         {'upload_file', 'access_file', 'whistleblower_upload_file',
                          'whistleblower_access_file', 'update_redaction'})

        for log_type, object_id, data in logs:
            self.assertIn(object_id, itip_ids)
            self.assertIn('redaction_id' if log_type == 'update_redaction' else 'file_id', data)
