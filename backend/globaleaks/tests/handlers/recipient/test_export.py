import io
import os
import sqlite3
import zipfile

from globaleaks import models, rekeying
from globaleaks.handlers.recipient import export, rtip
from globaleaks.jobs.delivery import Delivery
from globaleaks.orm import transact
from globaleaks.settings import Settings
from globaleaks.state import State
from globaleaks.tests import helpers
from globaleaks.utils.crypto import GCE
from twisted.internet.defer import DeferredList, inlineCallbacks
from twisted.trial.unittest import SkipTest


@transact
def mask_internalfile(session, itip_id, ifile_id):
    redaction = models.Redaction()
    redaction.reference_id = ifile_id
    redaction.entry = '0'
    redaction.internaltip_id = itip_id
    redaction.temporary_redaction = [{'start': '-inf', 'end': 'inf'}]
    redaction.permanent_redaction = []
    session.add(redaction)


@transact
def set_redaction_privileges(session, user_id, value):
    user = session.get(models.User, user_id)
    # The permissions are read from the profile of the user
    for permission in ('can_mask_information', 'can_redact_information'):
        row = session.query(models.UserProfilePermission) \
                     .filter(models.UserProfilePermission.profile_id == user.profile_id,
                             models.UserProfilePermission.permission == permission).one_or_none()
        if value and row is None:
            session.add(models.UserProfilePermission({'profile_id': user.profile_id,
                                                      'permission': permission}))
        elif not value and row is not None:
            session.delete(row)


class TestUniqueName(helpers.TestGL):
    def test_unique_name(self):
        # The names are compared ignoring the case, as some file systems do,
        # and a name already made unique is made unique again
        names = {'files/a.pdf', 'files/a (2).pdf'}
        self.assertEqual(export.unique_name(names, 'files/A.PDF'), 'files/A (3).PDF')
        self.assertEqual(export.unique_name(names, 'files/a (2).pdf'), 'files/a (2) (2).pdf')
        self.assertEqual(export.unique_name(names, 'files/a'), 'files/a')
        self.assertEqual(export.unique_name(names, 'files/a'), 'files/a (2)')

    def test_archive_name(self):
        # Made unique as the archive writes them: without the NUL and what
        # follows it, the separators and the dots
        names = set()
        self.assertEqual([export.archive_name(names, 'files', x) for x in ['a.pdf', '..\\a.pdf', 'a.pdf\x00.exe', '..', '']],
                         ['files/a.pdf', 'files/a (2).pdf', 'files/a (3).pdf', 'files/file', 'files/file (2)'])


class TestPDFReport(helpers.TestGL):
    """
    The PDF of a report: the text written from right to left, shaped when the
    package of the Arabic script is available, and the indentation of the lines
    """
    texts = {
        'latin': 'Question\n  Answer\n    Comment\n\n  Another answer',
        'arabic': 'Question\n  \u0645\u0631\u062d\u0628\u0627 \u0628\u0627\u0644\u0639\u0627\u0644\u0645\n    \u0627\u0644\u0639\u0631\u0628\u064a\u0629',
        'hebrew': 'Question\n  \u05e9\u05dc\u05d5\u05dd \u05e2\u05d5\u05dc\u05dd\n\n',
        'mixed': '  Answer \u0645\u0631\u062d\u0628\u0627 and \u05e9\u05dc\u05d5\u05dd',
    }

    def setUp(self):
        if export.REPORTPDF is None:
            raise SkipTest('fpdf is not available')

        return helpers.TestGL.setUp(self)

    def create_pdf(self, text):
        pdf = export.create_pdf_report(text, {'tip': {'progressive': 1, 'id': 'id'}})
        content = pdf.read()
        self.assertTrue(content.startswith(b'%PDF'))
        return content

    def test_the_text_is_written(self):
        for text in self.texts.values():
            self.create_pdf(text)

    def test_the_text_is_written_without_the_package_of_the_arabic_script(self):
        self.patch(export, 'ARABIC_RESHAPER', None)

        for text in self.texts.values():
            self.create_pdf(text)


class TestExportOfFilesOfTheSameName(helpers.TestHandlerWithPopulatedDB):
    _handler = export.ExportHandler

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        self.patch(self, 'get_dummy_attachment', lambda **kwargs: helpers.get_dummy_attachment(name='a.pdf'))
        yield self.perform_minimal_submission_actions()
        yield Delivery().run()

    @inlineCallbacks
    def test_export(self):
        # The files of the same name would replace each other at the extraction
        rtip_desc = (yield self.get_rtips())[0]

        handler = self.request({}, role='receiver', user_id=rtip_desc['receiver_id'])
        yield handler.get(rtip_desc['id'])

        with zipfile.ZipFile(io.BytesIO(handler.request.getResponseBody())) as zf:
            self.assertEqual(sorted(n for n in zf.namelist() if n.startswith('files/')),
                             ['files/a (2).pdf', 'files/a.pdf'])


class TestExportOfAReportWithoutEncryption(helpers.TestHandlerWithPopulatedDB):
    _handler = export.ExportHandler

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        State.tenants[1].cache.encryption = False
        yield self.perform_minimal_submission_actions()
        yield Delivery().run()

    @inlineCallbacks
    def test_export(self):
        # The files of a report without a key are exported as the others
        rtip_desc = (yield self.get_rtips())[0]

        handler = self.request({}, role='receiver', user_id=rtip_desc['receiver_id'])
        yield handler.get(rtip_desc['id'])

        with zipfile.ZipFile(io.BytesIO(handler.request.getResponseBody())) as zf:
            names = [n for n in zf.namelist() if n.startswith('files/')]
            self.assertEqual(len(names), len(rtip_desc['wbfiles']))
            self.assertNotEqual(len(names), 0)


class TestExportHandler(helpers.TestHandlerWithPopulatedDB):
    _handler = export.ExportHandler

    # All of the setup here is used by the templating that goes into the data.txt file.
    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)

        yield self.perform_full_submission_actions()

        # creates the receiver files
        yield Delivery().run()

    @inlineCallbacks
    def export_zip_names(self, itip_id, receiver_id):
        handler = self.request({}, role='receiver')
        handler.session.user_id = receiver_id

        yield handler.get(itip_id)

        body = handler.request.getResponseBody()
        self.assertNotEqual(body, b'')

        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            return zf.namelist()

    @inlineCallbacks
    def test_export(self):
        rtips_desc = yield self.get_rtips()

        handler = self.request({}, role='receiver')
        handler.session.user_id = rtips_desc[0]['receiver_id']

        yield handler.get(rtips_desc[0]['id'])
        self.assertNotEqual(handler.request.getResponseBody(), b'')

        # The keys of the files of the report can be upgraded again
        self.assertFalse(rekeying.files_in_use)

    @inlineCallbacks
    def test_concurrent_exports_same_user_serialized_and_cleaned_up(self):
        # Two concurrent exports from the same user must both succeed (queued,
        # not rejected) and the per-user lock must be dropped afterwards so the
        # download_locks mapping does not accumulate entries over time.
        rtips_desc = yield self.get_rtips()
        itip_id = rtips_desc[0]['id']
        receiver_id = rtips_desc[0]['receiver_id']

        self.assertEqual(self.state.download_locks, {})

        h1 = self.request({}, role='receiver')
        h1.session.user_id = receiver_id

        h2 = self.request({}, role='receiver')
        h2.session.user_id = receiver_id

        # Fire both before awaiting either, so they contend for the lock.
        d1 = h1.get(itip_id)
        d2 = h2.get(itip_id)

        # While both are in flight at most one lock exists for the user.
        self.assertEqual(list(self.state.download_locks), [receiver_id])

        yield DeferredList([d1, d2])

        self.assertNotEqual(h1.request.getResponseBody(), b'')
        self.assertNotEqual(h2.request.getResponseBody(), b'')

        # The lock is released and removed once the user's exports complete.
        self.assertEqual(self.state.download_locks, {})

    @inlineCallbacks
    def test_export_of_the_files_of_a_report_of_the_previous_encryption_models(self):
        # The files of the reports of the previous encryption models are
        # encrypted for the key of their files, held by the recipients encrypted
        # for their key: exported as the ones encrypted for the key of the report
        rtip_desc = (yield self.get_rtips())[0]
        files_prv_key, files_pub_key = helpers.GCE_orig_generate_keypair()

        @transact
        def get_tip_key(session):
            rtip = session.query(models.ReceiverTip).filter(models.ReceiverTip.internaltip_id == rtip_desc['id'],
                                                            models.ReceiverTip.receiver_id == rtip_desc['receiver_id']).one()
            return GCE.asymmetric_decrypt_b64(helpers.USER_PRV_KEY, rtip.crypto_tip_prv_key)

        tip_prv_key = yield get_tip_key()
        self.assertTrue(rtip_desc['wbfiles'])

        # The files, encrypted again for the key of the files
        plain = {}
        for wbfile in rtip_desc['wbfiles']:
            path = os.path.join(Settings.attachments_path, wbfile['id'])
            if not os.path.exists(path):
                path = os.path.join(Settings.attachments_path, wbfile['ifile_id'])

            with GCE.streaming_encryption_open('DECRYPT', tip_prv_key, path) as f:
                data = b''
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    data += chunk

            with GCE.streaming_encryption_open('ENCRYPT', files_pub_key, path) as f:
                f.encrypt_chunk(data, True)

            plain[wbfile['name']] = data

        # The key of the files, with a connection of its own as no code of the
        # application writes it but with the report
        connection = sqlite3.connect(Settings.db_file_path)
        connection.execute("UPDATE receivertip SET deprecated_crypto_files_prv_key = ? WHERE internaltip_id = ? AND receiver_id = ?",
                           (GCE.asymmetric_encrypt_b64(helpers.USER_PUB_KEY, files_prv_key), rtip_desc['id'], rtip_desc['receiver_id']))
        connection.commit()
        connection.close()

        handler = self.request({}, role='receiver')
        handler.session.user_id = rtip_desc['receiver_id']
        yield handler.get(rtip_desc['id'])

        with zipfile.ZipFile(io.BytesIO(handler.request.getResponseBody())) as zf:
            exported = [zf.read(n) for n in zf.namelist() if n.startswith('files/')]

        self.assertEqual(sorted(exported), sorted(plain.values()))

    @inlineCallbacks
    def test_export_never_includes_masked_wbfiles(self):
        # Regression test: a fully masked whistleblower file must never be
        # exported, regardless of the recipient's masking/redaction privileges.
        rtips_desc = yield self.get_rtips()
        itip_id = rtips_desc[0]['id']

        ifile_ids = yield self.get_ifiles_by_wbtip_id(itip_id)
        self.assertTrue(len(ifile_ids) > 0)

        # The privileged receiver fully masks every whistleblower file.
        for ifile_id in ifile_ids:
            yield mask_internalfile(itip_id, ifile_id)

        # The privileged receiver must not receive the masked files on export.
        names = yield self.export_zip_names(itip_id, self.dummy_receiver_1['id'])
        self.assertFalse(any(n.startswith('files/') for n in names))

        # The unprivileged receiver must not receive them either.
        yield set_redaction_privileges(self.dummy_receiver_2['id'], False)

        names = yield self.export_zip_names(itip_id, self.dummy_receiver_2['id'])
        self.assertFalse(any(n.startswith('files/') for n in names))

    @inlineCallbacks
    def test_export_never_includes_masked_rfiles(self):
        # A masked recipient file is listed in the report but its content must
        # never be exported.
        rtips_desc = yield self.get_rtips()
        itip_id = rtips_desc[0]['id']
        receiver_id = rtips_desc[0]['receiver_id']

        # The recipient attaches a public file to the report.
        self._handler = rtip.ReceiverFileUpload
        attachment = self.get_dummy_attachment()
        handler = self.request(role='receiver', user_id=receiver_id, attachment=attachment)
        yield handler.post(itip_id)

        # The upload only registers the file: the delivery job is what writes
        # it to the attachments, after the scan.
        yield Delivery().run()

        self._handler = export.ExportHandler

        rtips_desc = yield self.get_rtips()
        rfiles = rtips_desc[0]['rfiles']
        self.assertTrue(len(rfiles) > 0)

        # Before masking the file is part of the export.
        names = yield self.export_zip_names(itip_id, receiver_id)
        self.assertTrue(any(n.startswith('files_attached_from_recipients/') for n in names))

        # Once masked the file content must not be exported anymore.
        for rfile in rfiles:
            yield mask_internalfile(itip_id, rfile['id'])

        names = yield self.export_zip_names(itip_id, receiver_id)
        self.assertFalse(any(n.startswith('files_attached_from_recipients/') for n in names))
