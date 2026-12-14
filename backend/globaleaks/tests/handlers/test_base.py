import base64
import json
import threading

from twisted.internet.defer import inlineCallbacks
from twisted.python.failure import Failure

from globaleaks.handlers.base import BaseHandler, content_disposition_attachment, serve_file
from globaleaks.rest.errors import FileTooBig, ForbiddenOperation, InputValidationError, ResourceNotFound
from globaleaks.sessions import Sessions
from globaleaks.tests import helpers
from globaleaks.utils.crypto import GCE

class BaseHandlerMock(BaseHandler):
    check_roles = 'any'


class TestBaseHandler(helpers.TestHandlerWithPopulatedDB):
    _handler = BaseHandlerMock

    def _upload_args(self, total_size, chunk=b'x', identifier=b'testfile',
                     chunk_number=b'1', total_chunks=b'2'):
        return {
            b'flowFilename': [b'test.txt'],
            b'flowTotalSize': [str(total_size).encode()],
            b'flowIdentifier': [identifier],
            b'flowChunkNumber': [chunk_number],
            b'flowTotalChunks': [total_chunks],
            b'file': [chunk],
        }

    @inlineCallbacks
    def test_check_confirmation_refuses_a_malformed_confirmation_as_a_wrong_one(self):
        from globaleaks.rest.errors import InvalidAuthentication

        for value in [b'YQ==', b'not base64!']:
            handler = self.request(role='admin', handler_cls=BaseHandlerMock, headers={'x-confirmation': value})
            yield self.assertFailure(BaseHandler.real_check_confirmation(handler), InvalidAuthentication)
            self.assertEqual(handler.session.properties.get('confirmation_failures'), 1)

    def test_process_file_upload_rejects_size_above_limit(self):
        # A file just under (max + 1) MiB previously slipped through because the
        # size was floor-divided to whole MiB before comparison; it must now be
        # rejected against the byte-exact limit.
        handler = self.request(handler_cls=BaseHandlerMock)
        self.state.tenants[1].cache.maximum_filesize = 1
        handler.request.args = self._upload_args(total_size=2 * 1024 * 1024 - 1,
                                                 identifier=b'oversized')
        self.assertRaises(FileTooBig, handler.process_file_upload)

    def test_process_file_upload_accepts_size_at_limit(self):
        # A file exactly at the configured limit must still be accepted.
        handler = self.request(handler_cls=BaseHandlerMock)
        self.state.tenants[1].cache.maximum_filesize = 1
        handler.request.args = self._upload_args(total_size=1024 * 1024,
                                                 identifier=b'atlimit')
        self.assertIsNone(handler.process_file_upload())

    def test_process_file_upload_refuses_the_chunks_of_an_expired_upload(self):
        # A chunk following the first one, of a file that is not there, is
        # not acknowledged: nothing of the upload would be kept
        handler = self.request(handler_cls=BaseHandlerMock)
        handler.request.args = self._upload_args(total_size=3, identifier=b'expired',
                                                 chunk_number=b'2', total_chunks=b'3')
        self.assertRaises(ResourceNotFound, handler.process_file_upload)
        self.assertNotIn('expired', self.state.TempUploadFiles)

    def test_process_file_upload_refuses_the_chunks_of_another_session_or_tenant(self):
        handler = self.request(role='whistleblower', handler_cls=BaseHandlerMock)
        handler.request.args = self._upload_args(total_size=3, identifier=b'owned', total_chunks=b'3')
        handler.process_file_upload()

        f = self.state.TempUploadFiles['owned']

        for role, tid in [('whistleblower', 1), (None, 1), (None, 2)]:
            other = self.request(role=role, handler_cls=BaseHandlerMock)
            other.request.tid = tid
            other.request.args = self._upload_args(total_size=3, identifier=b'owned', chunk_number=b'2', total_chunks=b'3')
            self.assertRaises(ResourceNotFound, other.process_file_upload)

        self.assertEqual(f.written_chunks, 1)

        handler.request.args = self._upload_args(total_size=3, identifier=b'owned', chunk_number=b'2', total_chunks=b'3')
        handler.process_file_upload()
        self.assertEqual(f.written_chunks, 2)

    def test_process_file_upload_renews_the_expiration_at_every_chunk(self):
        handler = self.request(handler_cls=BaseHandlerMock)
        handler.request.args = self._upload_args(total_size=2, identifier=b'renewed')
        handler.process_file_upload()

        f = self.state.TempUploadFiles['renewed']
        f.expireCall.reset(1)

        handler = self.request(handler_cls=BaseHandlerMock)
        handler.request.args = self._upload_args(total_size=2, identifier=b'renewed', chunk_number=b'2')
        handler.process_file_upload()

        self.assertGreater(f.expireCall.getTime() - self.state.TempUploadFiles.reactor.seconds(), 1)

    def test_the_files_of_a_session_are_kept_as_long_as_the_session(self):
        session = self.request(role='whistleblower').session

        handler = self.request(handler_cls=BaseHandlerMock)
        handler.request.args = self._upload_args(total_size=2, identifier=b'held')
        handler.process_file_upload()

        f = self.state.TempUploadFiles['held']
        session.files.append({'body': f})
        f.expireCall.reset(1)

        Sessions.reset_timeout(session)

        self.assertGreater(f.expireCall.getTime() - self.state.TempUploadFiles.reactor.seconds(), 1)

    def _upload_last_chunk(self, identifier, session=None):
        handler = self.request(handler_cls=BaseHandlerMock, role='whistleblower' if session else None)
        if session:
            handler.session = session
        handler.request.args = self._upload_args(total_size=1, identifier=identifier, total_chunks=b'1')
        handler.process_file_upload()
        return handler

    def test_process_file_upload_finalizes_again_a_file_whose_finalization_failed(self):
        # The last chunk hands the file to the handler
        handler = self._upload_last_chunk(b'refinalized')
        self.assertIsNotNone(handler.uploaded_file)

        f = self.state.TempUploadFiles['refinalized']

        # While the handler runs its re-send is refused: the handler may fail
        self.assertRaises(ForbiddenOperation, self._upload_last_chunk, b'refinalized')

        # The handler fails: the re-send hands the file again, written once
        handler.conclude_file_upload(Failure(Exception()))
        handler = self._upload_last_chunk(b'refinalized')
        self.assertIsNotNone(handler.uploaded_file)
        self.assertEqual(f.written_chunks, 1)
        self.assertEqual(f.size, 1)

        # The handler succeeds: the file is never handed again, nor extended
        handler.conclude_file_upload(None)
        self.assertIsNone(self._upload_last_chunk(b'refinalized').uploaded_file)

        handler = self.request(handler_cls=BaseHandlerMock)
        handler.request.args = self._upload_args(total_size=2, identifier=b'refinalized', chunk_number=b'2')
        handler.process_file_upload()
        self.assertIsNone(handler.uploaded_file)
        self.assertEqual(f.size, 1)

    def test_process_file_upload_finalizes_again_a_file_at_the_size_limit(self):
        # The chunk sent again is already counted in the size of the file

        self.state.tenants[1].cache.maximum_filesize = 1
        args = self._upload_args(total_size=1024 * 1024, chunk=b'x' * 1024 * 1024,
                                 identifier=b'atlimit', total_chunks=b'1')

        handler = self.request(handler_cls=BaseHandlerMock)
        handler.request.args = args
        handler.process_file_upload()
        handler.conclude_file_upload(Failure(Exception()))

        handler = self.request(handler_cls=BaseHandlerMock)
        handler.request.args = args
        handler.process_file_upload()
        self.assertIsNotNone(handler.uploaded_file)

    def test_process_file_upload_acknowledges_a_file_sent_again_once_consumed(self):
        # The response to the last chunk is lost: the client sends the file
        # again, with its identifier, after the delivery job has consumed its
        # temporary copy. The file is not attached twice nor received again.
        session = self.request(role='whistleblower').session

        handler = self._upload_last_chunk(b'consumed', session)
        handler.conclude_file_upload(None)
        self.state.TempUploadFiles.pop('consumed')

        self.assertIsNone(self._upload_last_chunk(b'consumed', session).uploaded_file)
        self.assertNotIn('consumed', self.state.TempUploadFiles)

        # A file whose handling failed is not one the session has uploaded
        handler = self._upload_last_chunk(b'failed', session)
        handler.conclude_file_upload(Failure(Exception()))
        self.assertNotIn('failed', session.uploaded_files)
        self.assertIsNotNone(self._upload_last_chunk(b'failed', session).uploaded_file)

    def test_process_file_upload_rejects_malformed_requests(self):
        # A malformed upload is answered with a validation error, not with an
        # unexpected exception (a 500 and an exception email).
        malformed = [
            {b'flowTotalChunks': None},
            {b'file': None},
            {b'flowTotalSize': [b'1', b'1']},
            {b'flowTotalSize': [b'abc']},
            {b'flowTotalSize': [b'-1']},
            {b'flowChunkNumber': [b'x']},
            {b'flowChunkNumber': [b'0']},
            {b'flowChunkNumber': [b'3']},
            {b'flowIdentifier': [b'']},
            {b'flowIdentifier': [b'\xff']},
            {b'flowFilename': [b'\xff']},
        ]

        for change in malformed:
            handler = self.request(handler_cls=BaseHandlerMock)
            args = self._upload_args(total_size=1, identifier=b'malformed')
            for key, value in change.items():
                if value is None:
                    del args[key]
                else:
                    args[key] = value

            handler.request.args = args
            self.assertRaises(InputValidationError, handler.process_file_upload)

    def test_content_disposition_plain_name(self):
        # A token-only ASCII name is emitted unquoted, with no filename*.
        self.assertEqual(content_disposition_attachment('normal.pdf'),
                         'attachment; filename=normal.pdf')

    def test_content_disposition_spoofing_is_neutralized(self):
        # An attacker-controlled name cannot break out of the quoted-string:
        # both `"` and `\` are backslash-escaped (Content-Disposition spoofing).
        self.assertEqual(content_disposition_attachment('evil"\\.pdf'),
                         'attachment; filename="evil\\"\\\\.pdf"')

    def test_content_disposition_unicode_gets_filename_star(self):
        # A non-ASCII name keeps an ASCII-folded fallback and a percent-encoded
        # RFC 5987 filename* for modern browsers.
        self.assertEqual(content_disposition_attachment('rapporto-€.pdf'),
                         "attachment; filename=rapporto-.pdf; filename*=UTF-8''rapporto-%E2%82%AC.pdf")

    def test_content_disposition_strips_crlf(self):
        # CR/LF must be removed to prevent HTTP response header injection.
        self.assertEqual(content_disposition_attachment('evil.pdf\r\nSet-Cookie: x=1'),
                         'attachment; filename="evil.pdfSet-Cookie: x=1"')

    def test_validate_request_valid1(self):
        dummy_message = {'spam': 'ham', 'firstd': {3: 4}, 'fields': "CIAOCIAO", 'nest': [{1: 2, 3: 4}]}
        dummy_request_template = {'spam': str, 'firstd': dict, 'fields': r'\w+', 'nest': [dict]}

        self.assertTrue(BaseHandler.validate_request(dummy_message, dummy_request_template))

    def test_validate_request_valid2(self):
        dummy_json = json.dumps({'spam': 'ham'})
        dummy_request_template = {'spam': str}

        self.assertEqual(json.loads(dummy_json), BaseHandler.validate_request(dummy_json, dummy_request_template))

    def test_validate_request_invalid(self):
        dummy_json = json.dumps({'spam': 'ham'})
        dummy_request_template = {'spam': dict}

        self.assertRaises(InputValidationError,
                          BaseHandler.validate_request, dummy_json, dummy_request_template)

    def test_validate_type_valid(self):
        self.assertTrue(BaseHandler.validate_type('foca', str))
        self.assertTrue(BaseHandler.validate_type(True, bool))
        self.assertTrue(BaseHandler.validate_type(4, int))
        self.assertTrue(BaseHandler.validate_type(u'foca', str))
        self.assertTrue(BaseHandler.validate_type(['foca', 'fessa'], list))
        self.assertTrue(BaseHandler.validate_type({'foca': 1}, dict))

    def test_validate_type_invalid(self):
        self.assertFalse(BaseHandler.validate_type(1, str))
        self.assertFalse(BaseHandler.validate_type(1, str))
        self.assertFalse(BaseHandler.validate_type(False, str))
        self.assertFalse(BaseHandler.validate_type({}, list))
        self.assertFalse(BaseHandler.validate_type(True, dict))

    def test_validate_type_wrong_container(self):
        # A value of the wrong JSON type fails the validation instead of raising
        self.assertFalse(BaseHandler.validate_type(['true'], bool))
        self.assertFalse(BaseHandler.validate_type(1, r'\w+'))
        self.assertFalse(BaseHandler.validate_type('abc', [str]))
        self.assertFalse(BaseHandler.validate_type({'a': 'b'}, [str]))

    def test_validate_request_wrong_container(self):
        for request, template in [([], {'spam': str}),
                                  ('"ham"', {'spam': str}),
                                  ('1', {'spam': str}),
                                  ({'spam': 'ham'}, [str]),
                                  ('"ham"', [str]),
                                  ({'spam': ['true']}, {'spam': bool}),
                                  ({'spam': 1}, {'spam': r'\w+'}),
                                  ({'spam': 'ham'}, {'spam': [str]})]:
            self.assertRaises(InputValidationError,
                              BaseHandler.validate_request, request, template)

    def test_validate_python_type_valid(self):
        self.assertTrue(BaseHandler.validate_python_type('foca', str))
        self.assertTrue(BaseHandler.validate_python_type(True, bool))
        self.assertTrue(BaseHandler.validate_python_type(4, int))
        self.assertTrue(BaseHandler.validate_python_type(u'foca', str))
        self.assertTrue(BaseHandler.validate_python_type(None, dict))

    def test_validate_regexp_valid(self):
        self.assertTrue(BaseHandler.validate_regexp('Foca', r'\w+'))
        self.assertFalse(BaseHandler.validate_regexp('Foca', r'\d+'))


class TestServeFile(helpers.TestGL):
    def test_the_file_of_a_request_already_ended_is_closed(self):
        request = helpers.forge_request()
        request.finished = True

        with open(__file__, 'rb') as fo:
            serve_file(request, fo)
            self.assertTrue(fo.closed)


class TestBaseHandlerWithServersideHashing(helpers.TestHandlerWithPopulatedDB):
    _handler = BaseHandlerMock
    clientside_hashing = False

    @inlineCallbacks
    def test_check_confirmation_derives_a_password_of_the_previous_kind_out_of_the_transactions(self):
        """
        The key of a password of the previous kind, taking a second, was
        derived on a thread of the transactions, that a few confirmations
        sent together held for every tenant
        """
        threads = []
        real = GCE.calculate_key_and_hash

        def calculate_key_and_hash(*args):
            threads.append(threading.current_thread().name)
            return real(*args)

        self.patch(GCE, 'calculate_key_and_hash', calculate_key_and_hash)

        handler = self.request(role='admin', handler_cls=BaseHandlerMock, headers={'x-confirmation': base64.b64encode(helpers.VALID_PASSWORD.encode('utf-16-le')).decode()})
        yield BaseHandler.real_check_confirmation(handler, True)

        self.assertEqual(len(threads), 1)
        self.assertIn('legacy_kdf', threads[0])
