import os

from io import BytesIO
from twisted.internet.defer import inlineCallbacks
from twisted.web.test.requesthelper import DummyRequest
from zipfile import ZipFile

from globaleaks.settings import Settings
from globaleaks.tests import helpers
from globaleaks.utils.crypto import GCE
from globaleaks.utils.zipstream import ZipStream, ZipStreamProducer

_THIS_FILE = os.path.abspath(__file__)


class TestZipStream(helpers.TestGL):
    @inlineCallbacks
    def setUp(self):
        yield helpers.TestGL.setUp(self)

        self.unicode_seq = ''.join(chr(x) for x in range(0x400, 0x40A))

        self.files = [
          {'name': _THIS_FILE, 'fo': open(_THIS_FILE, 'rb')},  # noqa: SIM115 - handle consumed by the zipstream fixture
          {'name': _THIS_FILE, 'path': _THIS_FILE},
          {'name': self.unicode_seq, 'fo': BytesIO(self.unicode_seq.encode())}
        ]

    def test_zipstream(self):
        output = BytesIO()

        for data in ZipStream(self.files):
            output.write(data)

        with ZipFile(output, 'r') as f:
            self.assertIsNone(f.testzip())

        with ZipFile(output, 'r') as f:
            infolist = f.infolist()
            self.assertTrue(len(infolist), 2)
            for ff in infolist:
                if ff.filename == self.unicode_seq:
                    self.assertTrue(ff.file_size == len(self.unicode_seq.encode()))
                else:
                    self.assertTrue(ff.file_size == os.stat(_THIS_FILE).st_size)

    def test_file_encrypted_for_the_fallback_key(self):
        # A file of a report of the previous encryption models is encrypted
        # for the key of its files, the following ones for the key of the report
        payload = os.urandom(1024)
        report_key, files_key = helpers.GCE_orig_generate_keypair(), helpers.GCE_orig_generate_keypair()
        files = []
        for i, pub_key in enumerate([files_key[1], report_key[1]]):
            path = os.path.join(Settings.tmp_path, 'zipstream-%d' % i)
            with GCE.streaming_encryption_open('ENCRYPT', pub_key, path) as f:
                f.encrypt_chunk(payload, True)

            files.append({'name': '%d.bin' % i, 'path': path, 'key': report_key[0], 'fallback_keys': [files_key[0]]})

        output = BytesIO(b''.join(ZipStream(files)))

        with ZipFile(output, 'r') as f:
            self.assertEqual(f.namelist(), ['0.bin', '1.bin'])
            for name in f.namelist():
                self.assertEqual(f.read(name), payload)

    def test_file_read_in_part_is_not_listed(self):
        # A file failing while being read has been written in part: it is
        # not listed, in place of an entry corrupted or passing for complete,
        # and the files following it are readable.
        class FailingFile(BytesIO):
            def read(self, size=-1):
                if self.tell():
                    raise OSError("Input/output error")

                return BytesIO.read(self, size)

        payload = os.urandom(64 * 1024)
        files = [
            {'name': 'a.bin', 'fo': BytesIO(payload)},
            {'name': 'b.bin', 'fo': FailingFile(payload)},
            {'name': 'c.bin', 'fo': BytesIO(payload)},
        ]

        output = BytesIO(b''.join(ZipStream(files)))

        with ZipFile(output, 'r') as f:
            self.assertIsNone(f.testzip())
            self.assertEqual(f.namelist(), ['a.bin', 'c.bin'])
            for name in f.namelist():
                self.assertEqual(f.read(name), payload)

    def test_zipstreamproducer_streams_complete_archive(self):
        # Content larger than a single producer chunk forces multiple
        # resumeProducing() iterations. A non-persistent iterator would create
        # a fresh generator on each call, restarting from the first file and
        # never terminating; this asserts the producer streams each file
        # exactly once and yields a complete, valid archive.
        payload = b'A' * (256 * 1024)
        files = [
            {'name': 'a.bin', 'fo': BytesIO(payload)},
            {'name': 'b.bin', 'fo': BytesIO(payload)},
        ]

        request = DummyRequest([b''])

        class FakeHandler:
            pass

        handler = FakeHandler()
        handler.request = request

        # DummyRequest.registerProducer drives resumeProducing() to completion.
        ZipStreamProducer(handler, ZipStream(files)).start()

        body = b''.join(request.written)

        with ZipFile(BytesIO(body), 'r') as f:
            self.assertIsNone(f.testzip())
            self.assertEqual(sorted(f.namelist()), ['a.bin', 'b.bin'])
            for ff in f.infolist():
                self.assertEqual(ff.file_size, len(payload))
