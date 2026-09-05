import base64
import ctypes
import filecmp
import json
import os
import pyotp
import secrets
import struct

from cryptography.hazmat.primitives import serialization
from nacl.encoding import Base64Encoder
from nacl.exceptions import CryptoError
from nacl.secret import SecretBox
from nacl.utils import random as nacl_random

import globaleaks.utils.crypto as crypto
from globaleaks.utils import mlkem_openssl

from globaleaks.settings import Settings
from globaleaks.tests import helpers

CHUNK_SIZE = 4096


def lamps_test_vector(tc_id):
    """
    Return a test vector of draft-ietf-lamps-pq-composite-kem-24 (Appendix G),
    copied from https://github.com/lamps-wg/draft-composite-kem (src/testvectors.json)
    """
    with open(os.path.join(helpers.DATA_DIR, 'lamps_composite_mlkem_vectors.json')) as f:
        tc = next(t for t in json.load(f)['tests'] if t['tcId'] == tc_id)

    return {k: v if k == 'tcId' else base64.b64decode(v) for k, v in tc.items()}
DECRYPTION_ERRORS = (CryptoError, ValueError)
password = b'password'
message = b'message'
salt = 'wHMeI9jZ1/hVAfpJliXC3Q=='


class TestCryptoUtils(helpers.TestGL):
    def test_sha256_with_string(self):
        # Known input and output
        input_data = "hello world"
        expected_hash = b'b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9'
        self.assertEqual(crypto.sha256(input_data), expected_hash)

    def test_sha256_with_bytes(self):
        input_data = b"hello world"
        expected_hash = b'b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9'
        self.assertEqual(crypto.sha256(input_data), expected_hash)

    def test_sha256_empty_string(self):
        input_data = ""
        expected_hash = b'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'
        self.assertEqual(crypto.sha256(input_data), expected_hash)

    # The evidences of a report are fingerprinted with sha512: the digest is
    # what the reporting person and the recipient compare afterwards, so it is
    # pinned here on known inputs rather than computed the same way twice.
    def test_sha512_with_string(self):
        input_data = "hello world"
        expected_hash = b'309ecc489c12d6eb4cc40f50c902f2b4d0ed77ee511a7c7a9bcd3ca86d4cd86f989dd35bc5ff499670da34255b45b0cfd830e81f605dcf7dc5542e93ae9cd76f'
        self.assertEqual(crypto.sha512(input_data), expected_hash)

    def test_sha512_with_bytes(self):
        input_data = b"hello world"
        expected_hash = b'309ecc489c12d6eb4cc40f50c902f2b4d0ed77ee511a7c7a9bcd3ca86d4cd86f989dd35bc5ff499670da34255b45b0cfd830e81f605dcf7dc5542e93ae9cd76f'
        self.assertEqual(crypto.sha512(input_data), expected_hash)

    def test_sha512_empty_string(self):
        input_data = ""
        expected_hash = b'cf83e1357eefb8bdf1542850d66d8007d620e4050b5715dc83f4a921d36ce9ce47d0d13c5d85f2b0ff8318d2877eec2f63b931bd47417a81a538327af927da3e'
        self.assertEqual(crypto.sha512(input_data), expected_hash)

    def test_generate_key(self):
        crypto.GCE.generate_key()

    def test_generate_keypair(self):
        key = crypto.GCE.generate_key()
        prv_key, pub_key = crypto.GCE.generate_keypair()
        prv_key_enc = crypto.GCE.symmetric_encrypt(key, prv_key)
        self.assertEqual(prv_key, crypto.GCE.symmetric_decrypt(key, prv_key_enc))

    def test_derive_key(self):
        crypto.GCE.derive_key(password, salt)

    def test_recovery_key(self):
        prv_key, _ = crypto.GCE.generate_keypair()
        bck_key, rec_key = crypto.GCE.generate_recovery_key(prv_key)
        plain_rec_key = crypto.GCE.asymmetric_decrypt(prv_key, Base64Encoder.decode(rec_key))
        x = crypto.GCE.symmetric_decrypt(plain_rec_key, Base64Encoder.decode(bck_key))
        self.assertEqual(x, prv_key)

    #
    # ─────────────────────────────────────────────────────────────
    #   SYMMETRIC ENCRYPTION (PADDING) TESTS
    # ─────────────────────────────────────────────────────────────
    #

    def test_symmetric_padding_roundtrip(self):
        key = crypto.GCE.generate_key()
        msg = b"hello padded symmetric"
        enc = crypto.GCE.symmetric_encrypt(key, msg)
        dec = crypto.GCE.symmetric_decrypt(key, enc)
        self.assertEqual(dec, msg)

    def test_symmetric_padding_changes_ciphertext_size(self):
        """Repeated symmetric encryptions must produce variable ciphertext sizes."""
        key = crypto.GCE.generate_key()
        msg = b"same message"
        sizes = {len(crypto.GCE.symmetric_encrypt(key, msg)) for _ in range(5)}
        self.assertGreater(len(sizes), 1)

    def test_symmetric_aes_gcm_format(self):
        key = crypto.GCE.generate_key()
        enc = crypto.GCE.symmetric_encrypt(key, b"msg")
        self.assertTrue(enc.startswith(crypto.SYM_HEADER))
        self.assertTrue(crypto.GCE.is_aead_ciphertext(enc))
        self.assertFalse(crypto.GCE.is_aead_ciphertext(SecretBox(key).encrypt(b"msg")))

    def test_symmetric_tampering(self):
        key = nacl_random(32)
        enc = crypto.GCE.symmetric_encrypt(key, b"msg")
        for i in [len(crypto.SYM_HEADER) - 1, len(crypto.SYM_HEADER), len(enc) - 1]:
            tampered = bytearray(enc)
            tampered[i] ^= 1
            with self.assertRaises(CryptoError):
                crypto.GCE.symmetric_decrypt(key, bytes(tampered))

        with self.assertRaises(CryptoError):
            crypto.GCE.symmetric_decrypt(nacl_random(32), enc)

    def test_symmetric_legacy_with_header_like_nonce(self):
        """A legacy ciphertext whose random nonce starts with the header must still decrypt."""
        key = nacl_random(32)
        nonce = crypto.SYM_HEADER + nacl_random(24 - len(crypto.SYM_HEADER))
        enc = SecretBox(key).encrypt(b"legacy", nonce)
        self.assertTrue(crypto.GCE.is_aead_ciphertext(enc))
        self.assertEqual(crypto.GCE.symmetric_decrypt(key, enc), b"legacy")

    def test_symmetric_v1_backward_compatibility(self):
        """Decrypting v1 ciphertext (no padding) must still work."""
        key = nacl_random(32)
        msg = b"v1 symmetric ciphertext"
        v1_enc = SecretBox(key).encrypt(msg)
        dec = crypto.GCE.symmetric_decrypt(key, v1_enc)
        self.assertEqual(dec, msg)

    #
    # ─────────────────────────────────────────────────────────────
    #   STREAMING V1 TESTS (SecretBox-based, no padding)
    # ─────────────────────────────────────────────────────────────
    #

    def test_streaming_v1_encrypt_decrypt(self):
        """Roundtrip of the legacy v1 format (written only by the tests)."""
        self.patch(crypto, '_StreamingEncryptionObject', helpers.legacy_stream_format(1))

        # The v1 format supports only legacy X25519 keys
        prv, pub = helpers.GCE_orig_generate_keypair(pq=False)

        plain = os.path.join(Settings.tmp_path, "v1_plain")
        enc = os.path.join(Settings.tmp_path, "v1_enc")
        dec = os.path.join(Settings.tmp_path, "v1_dec")

        with open(plain, "wb") as f:
            f.write(os.urandom(1_000_000))  # 1 MB

        # encrypt
        with open(plain, "rb") as inp, crypto.GCE.streaming_encryption_open("ENCRYPT", pub, enc) as seo:
            chunk = inp.read(CHUNK_SIZE)
            while True:
                nxt = inp.read(CHUNK_SIZE)
                if not nxt:
                    seo.encrypt_chunk(chunk, 1)
                    break
                seo.encrypt_chunk(chunk, 0)
                chunk = nxt

        # decrypt
        with open(dec, "wb") as out, crypto.GCE.streaming_encryption_open("DECRYPT", prv, enc) as sdo:
            while True:
                last, data = sdo.decrypt_chunk()
                out.write(data)
                if last:
                    break

        self.assertTrue(filecmp.cmp(plain, dec))

    #
    # ─────────────────────────────────────────────────────────────
    #   STREAMING V2 TESTS (SecretStream-based, WITH padding)
    # ─────────────────────────────────────────────────────────────
    #

    def _stream_encrypt(self, pub, src, dst):
        with open(src, "rb") as inp, crypto.GCE.streaming_encryption_open("ENCRYPT", pub, dst) as enc:
            chunk = inp.read(CHUNK_SIZE)
            while True:
                nxt = inp.read(CHUNK_SIZE)
                if not nxt:
                    enc.encrypt_chunk(chunk, 1)
                    break
                enc.encrypt_chunk(chunk, 0)
                chunk = nxt

    def _stream_encrypt_legacy(self, pub, src, dst, version):
        """
        Encrypt a file with a format of previous versions of the software
        """
        patch = self.patch(crypto, '_StreamingEncryptionObject', helpers.legacy_stream_format(version))
        try:
            TestCryptoUtils._stream_encrypt(self, pub, src, dst)
        finally:
            patch.restore()

    def _stream_decrypt(self, prv, src, dst):
        with open(dst, "wb") as out, crypto.GCE.streaming_encryption_open("DECRYPT", prv, src) as dec:
            while True:
                last, data = dec.decrypt_chunk()
                out.write(data)
                if last:
                    break

    def test_streaming_key_upgrade(self):
        """
        The key of a file written for an X25519 key is upgraded without
        rewriting the file: appended to it and removed from the header
        """
        if not crypto.PQ_ENABLED:
            self.skipTest("ML-KEM not available")

        legacy_prv, legacy_pub = helpers.GCE_orig_generate_keypair(pq=False)
        prv = crypto.GCE.upgrade_private_key(legacy_prv)
        pub = crypto.GCE.get_public_key(prv)

        src = os.path.join(Settings.tmp_path, "upgrade_plain")
        dec = os.path.join(Settings.tmp_path, "upgrade_dec")
        with open(src, "wb") as f:
            f.write(os.urandom(3 * CHUNK_SIZE + 17))

        def read(path):
            with open(path, "rb") as f:
                return f.read()

        def check(path, key):
            self._stream_decrypt(key, path, dec)
            self.assertTrue(filecmp.cmp(src, dec, shallow=False))

        for version in (1, 2, 4):
            enc = os.path.join(Settings.tmp_path, "upgrade_enc_%d" % version)
            if version == crypto.VERSION_V4:
                self._stream_encrypt(legacy_pub, src, enc)
            else:
                self._stream_encrypt_legacy(legacy_pub, src, enc, version)

            original = read(enc)
            check(enc, prv)

            # An interrupted upgrade: the key is appended, the header is intact
            trailer = crypto.GCE.asymmetric_encrypt(pub, crypto.GCE.asymmetric_decrypt(
                legacy_prv, original[{1: 0, 2: 5}.get(version, 7):][:80]))
            with open(enc, "ab") as f:
                f.write(trailer + crypto.STREAM_TRAILER_MAGIC)
            check(enc, prv)
            check(enc, legacy_prv)
            if version == 4:
                # An append interrupted by a crash leaves the file readable
                # with the key of its header
                appended = trailer + crypto.STREAM_TRAILER_MAGIC
                for remains in (appended[:1], appended[:len(trailer) // 2], appended[:-1],
                                appended[:-1] + b'\x01', bytes(len(appended))):
                    with open(enc, "wb") as f:
                        f.write(original + remains)
                    check(enc, prv)
                    check(enc, legacy_prv)

                # but nothing longer than the appended key is accepted
                with open(enc, "wb") as f:
                    f.write(original + bytes(len(appended) + 1))
                self.assertRaises(ValueError, self._stream_decrypt, prv, enc, dec)

                with open(enc, "wb") as f:
                    f.write(original + appended[:len(trailer) // 2])
            elif version == 1:
                with open(enc, "wb") as f:
                    f.write(original)

            self.assertTrue(crypto.GCE.streaming_encryption_upgrade_key(prv, pub, enc))

            upgraded = read(enc)
            self.assertEqual(len(upgraded), len(original) + crypto.STREAM_TRAILER_SIZE)
            self.assertTrue(upgraded.endswith(crypto.STREAM_TRAILER_MAGIC))
            offset = {1: 0, 2: 5}.get(version, 7)
            self.assertEqual(upgraded[offset:offset + 80], bytes(80))
            self.assertEqual(upgraded[:offset], original[:offset])
            self.assertEqual(upgraded[offset + 80:len(original)], original[offset + 80:])

            # Readable with the hybrid key only, and not upgraded twice
            check(enc, prv)
            self.assertRaises(CryptoError, self._stream_decrypt, legacy_prv, enc, dec)
            self.assertFalse(crypto.GCE.streaming_encryption_upgrade_key(prv, pub, enc))
            self.assertEqual(read(enc), upgraded)

            # An interrupted overwrite of the key of the header is completed
            for n in (1, 40, 79):
                with open(enc, "wb") as f:
                    f.write(upgraded[:offset + n] + original[offset + n:len(original)] + upgraded[len(original):])
                check(enc, prv)
                # Nothing is left to overwrite when the remaining bytes are zero already
                pending = original[offset + n:offset + 80] != bytes(80 - n)
                self.assertEqual(crypto.GCE.streaming_encryption_upgrade_key(prv, pub, enc), pending)
                self.assertEqual(read(enc), upgraded)

            # An appended ciphertext not read back as the key of the file, as
            # one written only in part before a crash or by someone else, does
            # not replace the key of the header: it is removed and appended again
            appended = crypto.GCE.asymmetric_encrypt(pub, os.urandom(32))
            for remains in (bytes(len(appended)), appended[:len(appended) // 2] + bytes(len(appended) - len(appended) // 2), appended):
                with open(enc, "wb") as f:
                    f.write(original + remains + crypto.STREAM_TRAILER_MAGIC)
                check(enc, prv)
                check(enc, legacy_prv)
                self.assertTrue(crypto.GCE.streaming_encryption_upgrade_key(prv, pub, enc))
                self.assertEqual(len(read(enc)), len(upgraded))
                self.assertEqual(read(enc)[:len(original)], upgraded[:len(original)])
                check(enc, prv)
                self.assertRaises(CryptoError, self._stream_decrypt, legacy_prv, enc, dec)
                self.assertFalse(crypto.GCE.streaming_encryption_upgrade_key(prv, pub, enc))

        # The files of another key and the files written for a hybrid key are not touched
        other_prv = crypto.GCE.upgrade_private_key(helpers.GCE_orig_generate_keypair(pq=False)[0])
        with open(enc, "wb") as f:
            f.write(original)
        self.assertRaises(CryptoError, crypto.GCE.streaming_encryption_upgrade_key,
                          other_prv, crypto.GCE.get_public_key(other_prv), enc)
        self.assertRaises(ValueError, crypto.GCE.streaming_encryption_upgrade_key, legacy_prv, legacy_pub, enc)
        self.assertEqual(read(enc), original)

        self._stream_encrypt(pub, src, enc)
        original = read(enc)
        self.assertFalse(crypto.GCE.streaming_encryption_upgrade_key(prv, pub, enc))
        self.assertEqual(read(enc), original)

        # and nothing is accepted after their last frame
        with open(enc, "ab") as f:
            f.write(crypto.GCE.asymmetric_encrypt(pub, os.urandom(32)) + crypto.STREAM_TRAILER_MAGIC)
        self.assertRaises(ValueError, self._stream_decrypt, prv, enc, dec)

    def test_streaming_key_upgraded_while_opening(self):
        """
        A file whose key is upgraded between its opening and the reading of
        its header is read with the key appended to it
        """
        if not crypto.PQ_ENABLED:
            self.skipTest("ML-KEM not available")

        legacy_prv, legacy_pub = helpers.GCE_orig_generate_keypair(pq=False)
        prv = crypto.GCE.upgrade_private_key(legacy_prv)
        pub = crypto.GCE.get_public_key(prv)

        src = os.path.join(Settings.tmp_path, "opening_plain")
        dec = os.path.join(Settings.tmp_path, "opening_dec")
        with open(src, "wb") as f:
            f.write(os.urandom(3 * CHUNK_SIZE + 17))

        stream_trailer = crypto._stream_trailer

        def upgrade_after_the_opening(fd, size):
            patch.restore()
            ret = stream_trailer(fd, size)
            self.assertTrue(crypto.GCE.streaming_encryption_upgrade_key(prv, pub, enc))
            return ret

        for version in (1, 2, 4):
            enc = os.path.join(Settings.tmp_path, "opening_enc_%d" % version)
            if version == crypto.VERSION_V4:
                self._stream_encrypt(legacy_pub, src, enc)
            else:
                self._stream_encrypt_legacy(legacy_pub, src, enc, version)

            patch = self.patch(crypto, '_stream_trailer', upgrade_after_the_opening)
            self._stream_decrypt(prv, enc, dec)
            self.assertIs(crypto._stream_trailer, stream_trailer)
            self.assertTrue(filecmp.cmp(src, dec, shallow=False))

    def test_streaming_v2_roundtrip(self):
        """Normal v2 roundtrip with padding enabled."""
        prv, pub = helpers.GCE_orig_generate_keypair(pq=False)

        plain = os.path.join(Settings.tmp_path, "v2_plain")
        enc = os.path.join(Settings.tmp_path, "v2_enc")
        dec = os.path.join(Settings.tmp_path, "v2_dec")

        with open(plain, "wb") as f:
            f.write(os.urandom(2_000_000))  # 2 MB

        self._stream_encrypt_legacy(pub, plain, enc, crypto.VERSION_V2)
        self._stream_decrypt(prv, enc, dec)

        self.assertTrue(filecmp.cmp(plain, dec))

    def test_streaming_v2_padding_varies_ciphertext_size(self):
        """Per-chunk padding must cause ciphertext size variability."""
        prv, pub = helpers.GCE_orig_generate_keypair(pq=False)

        plain = os.path.join(Settings.tmp_path, "v2pad_plain")
        with open(plain, "wb") as f:
            f.write(b"A" * 30000)

        sizes = set()
        for i in range(4):
            enc = os.path.join(Settings.tmp_path, f"v2pad_enc_{i}")
            self._stream_encrypt_legacy(pub, plain, enc, crypto.VERSION_V2)
            sizes.add(os.path.getsize(enc))

        self.assertGreater(len(sizes), 1)

    #
    # ─────────────────────────────────────────────────────────────
    #   STREAMING V2 NEGATIVE TESTS
    # ─────────────────────────────────────────────────────────────
    #

    def test_streaming_v2_truncated_ciphertext_fails(self):
        prv, pub = helpers.GCE_orig_generate_keypair(pq=False)

        plain = os.path.join(Settings.tmp_path, "v2trunc_plain")
        enc = os.path.join(Settings.tmp_path, "v2trunc_enc")
        with open(plain, "wb") as f:
            f.write(os.urandom(500_000))

        self._stream_encrypt_legacy(pub, plain, enc, crypto.VERSION_V2)

        # truncate last bytes
        with open(enc, "rb") as f:
            data = f.read()
        with open(enc, "wb") as f:
            f.write(data[:-20])

        dec = os.path.join(Settings.tmp_path, "v2trunc_dec")

        with self.assertRaises(ValueError):
            self._stream_decrypt(prv, enc, dec)

    def test_streaming_v2_corrupt_ciphertext_fails(self):
        prv, pub = helpers.GCE_orig_generate_keypair(pq=False)

        plain = os.path.join(Settings.tmp_path, "v2corr_plain")
        enc = os.path.join(Settings.tmp_path, "v2corr_enc")

        with open(plain, "wb") as f:
            f.write(os.urandom(600_000))

        self._stream_encrypt_legacy(pub, plain, enc, crypto.VERSION_V2)

        # Corrupt a random non-header byte
        with open(enc, "rb") as f:
            data = bytearray(f.read())

        idx = 100 + secrets.randbelow(len(data) - 100)
        data[idx] ^= 0xAA

        with open(enc, "wb") as f:
            f.write(data)

        dec = os.path.join(Settings.tmp_path, "v2corr_dec")

        with self.assertRaises(CryptoError):
            self._stream_decrypt(prv, enc, dec)

    def test_generateRandomKey_is_64_hex_chars(self):
        k = crypto.generateRandomKey()
        self.assertEqual(len(k), 64)
        int(k, 16)  # raises if not hex

    def test_generateRandomKey_unique(self):
        self.assertNotEqual(crypto.generateRandomKey(), crypto.generateRandomKey())

    def test_generateRandomPassword_length_and_classes(self):
        N = 20
        pwd = crypto.generateRandomPassword(N)
        self.assertEqual(len(pwd), N)
        self.assertTrue(any(c.islower() for c in pwd))
        self.assertTrue(any(c.isupper() for c in pwd))
        self.assertTrue(any(c.isdigit() for c in pwd))
        self.assertTrue(any(c in "!?@#+-/*=" for c in pwd))

    # ---------- totpVerify ----------

    def test_totpVerify_accepts_valid_token(self):
        secret = pyotp.random_base32()
        token = pyotp.TOTP(secret).now()
        # Should not raise
        self.assertIsNone(crypto.totpVerify(secret, token))

    def test_totpVerify_rejects_invalid_token(self):
        secret = pyotp.random_base32()
        with self.assertRaises(ValueError):
            crypto.totpVerify(secret, "000000")

    # ---------- _GCE small helpers ----------

    def test_check_equality_match_and_mismatch(self):
        self.assertTrue(crypto.GCE.check_equality("hello", "hello"))
        self.assertTrue(crypto.GCE.check_equality(b"hello", "hello"))
        self.assertFalse(crypto.GCE.check_equality("hello", "world"))

    def test_generate_receipt_format(self):
        r = crypto.GCE.generate_receipt()
        self.assertEqual(len(r), 16)
        self.assertTrue(r.isdigit())

    def test_generate_salt_random(self):
        # 16-byte salt base64-encoded ⇒ 24 chars
        s1 = crypto.GCE.generate_salt()
        s2 = crypto.GCE.generate_salt()
        self.assertEqual(len(s1), 24)
        self.assertNotEqual(s1, s2)

    def test_generate_salt_seeded_is_deterministic(self):
        """With a seed the salt is deterministic (used for stable derivations)."""
        a = crypto.GCE.generate_salt('whoami@example.org')
        b = crypto.GCE.generate_salt('whoami@example.org')
        c = crypto.GCE.generate_salt('different@example.org')
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    # ---------- asymmetric roundtrip (no DB needed) ----------

    def test_asymmetric_encrypt_decrypt_roundtrip(self):
        prv, pub = crypto.GCE.generate_keypair()
        ct = crypto.GCE.asymmetric_encrypt(pub, b'top secret')
        pt = crypto.GCE.asymmetric_decrypt(prv, ct)
        self.assertEqual(pt, b'top secret')

        ct = crypto.GCE.asymmetric_encrypt_b64(pub, b'top secret')
        self.assertIsInstance(ct, str)
        self.assertEqual(crypto.GCE.asymmetric_decrypt(prv, Base64Encoder.decode(ct)), b'top secret')

        key = crypto.GCE.generate_key()
        sym_ct = crypto.GCE.symmetric_encrypt_b64(key, b'top secret')
        self.assertIsInstance(sym_ct, str)
        self.assertEqual(crypto.GCE.symmetric_decrypt(key, Base64Encoder.decode(sym_ct)), b'top secret')

        # str and bytes, as read from the database
        self.assertEqual(crypto.GCE.asymmetric_decrypt_b64(prv, ct), b'top secret')
        self.assertEqual(crypto.GCE.asymmetric_decrypt_b64(prv, ct.encode()), b'top secret')
        self.assertEqual(crypto.GCE.symmetric_decrypt_b64(key, sym_ct), b'top secret')

    # ---------- symmetric error branches ----------

    def test_symmetric_encrypt_rejects_invalid_key(self):
        """A non-32-byte, non-base64 key triggers ValueError."""
        with self.assertRaises(ValueError):
            crypto.GCE.symmetric_encrypt(b'too short', b'msg')

    def test_symmetric_decrypt_rejects_invalid_key(self):
        with self.assertRaises(ValueError):
            crypto.GCE.symmetric_decrypt(b'too short', b'\x00' * 40)

    def test_symmetric_accepts_base64_key(self):
        """A 32-byte raw key passed as base64 string must be decoded internally."""
        raw_key = crypto.GCE.generate_key()
        b64_key = Base64Encoder.encode(raw_key)  # 44 bytes b64
        ct = crypto.GCE.symmetric_encrypt(b64_key, b'message')
        pt = crypto.GCE.symmetric_decrypt(b64_key, ct)
        self.assertEqual(pt, b'message')

    # ---------- _strip_message_padding edge cases ----------

    def test_strip_message_padding_too_short(self):
        """data < 2 bytes is returned unchanged."""
        self.assertEqual(crypto._GCE._strip_message_padding(b''), b'')
        self.assertEqual(crypto._GCE._strip_message_padding(b'\x01'), b'\x01')

    def test_strip_message_padding_invalid_padlen_returned_unchanged(self):
        """If pad_len > len(data)-2, the data is left untouched (legacy fallback)."""
        # pad_len = 0xFFFF (huge) but only 3 bytes total: must NOT strip
        data = b'\x00' + struct.pack('>H', 0xFFFF)
        self.assertEqual(crypto._GCE._strip_message_padding(data), data)


class HybridCryptoTestCase(helpers.TestGL):
    def setUp(self):
        if not crypto.MLKEM_AVAILABLE:
            self.skipTest("ML-KEM not available")

        return helpers.TestGL.setUp(self)

    def legacy_keypair(self):
        return helpers.GCE_orig_generate_keypair(pq=False)

    def pq_keypair(self):
        return helpers.GCE_orig_generate_keypair(pq=True)

    def report_keypair(self):
        return helpers.GCE_orig_generate_keypair(pq=True, content_key=True)


class HybridKEMTests:
    """
    Tests of the operations involving ML-KEM, performed with each of its implementations
    """
    def test_pq_keypair_format(self):
        prv, pub = self.pq_keypair()
        self.assertTrue(crypto.GCE.is_pq_key(prv))
        self.assertTrue(crypto.GCE.is_pq_key(pub))
        self.assertEqual(crypto.GCE.get_public_key(prv), pub)
        self.assertTrue(crypto.GCE.check_public_key(prv, pub))
        self.assertFalse(crypto.GCE.check_public_key(prv, self.pq_keypair()[1]))

    def test_pq_asymmetric_decryptor(self):
        """The decryptor of a key decrypts as asymmetric_decrypt_b64, with the key deserialized once"""
        prv, pub = self.pq_keypair()
        legacy_prv, legacy_pub = crypto.GCE.generate_keypair(pq=False)
        upgraded = crypto.GCE.upgrade_private_key(legacy_prv)

        cts = [crypto.GCE.asymmetric_encrypt_b64(pub, message + bytes([x])) for x in range(3)]
        decrypt = crypto.GCE.asymmetric_decryptor_b64(prv)
        self.assertEqual([decrypt(x) for x in cts], [message + bytes([x]) for x in range(3)])
        self.assertRaises(CryptoError, crypto.GCE.asymmetric_decryptor_b64(self.pq_keypair()[0]), cts[0])

        # The ciphertexts for the legacy key upgraded and the legacy keys
        ct = crypto.GCE.asymmetric_encrypt_b64(legacy_pub, message)
        self.assertEqual(crypto.GCE.asymmetric_decryptor_b64(upgraded)(ct), message)
        self.assertEqual(crypto.GCE.asymmetric_decryptor_b64(legacy_prv)(ct), message)

    def test_pq_asymmetric_roundtrip(self):
        prv, pub = self.pq_keypair()
        ct = crypto.GCE.asymmetric_encrypt(pub, message)
        self.assertTrue(crypto.GCE.is_pq_ciphertext(ct))
        self.assertEqual(crypto.GCE.asymmetric_decrypt(prv, ct), message)

        # str keys, as stored in the database
        ct = crypto.GCE.asymmetric_encrypt(pub.decode(), message)
        self.assertEqual(crypto.GCE.asymmetric_decrypt(prv.decode(), ct), message)

        # randomized, and not decryptable with another key
        self.assertNotEqual(crypto.GCE.asymmetric_encrypt(pub, message), ct)
        self.assertRaises(DECRYPTION_ERRORS, crypto.GCE.asymmetric_decrypt, self.pq_keypair()[0], ct)

    def test_pq_tampered_ciphertext_fails(self):
        prv, pub = self.pq_keypair()
        ct = bytearray(crypto.GCE.asymmetric_encrypt(pub, message))

        # tamper the ML-KEM ciphertext, the P-384 point and the payload
        for offset in [5, 5 + crypto.MLKEM1024_CT_SIZE + 10, len(ct) - 1]:
            x = bytearray(ct)
            x[offset] ^= 1
            self.assertRaises(DECRYPTION_ERRORS, crypto.GCE.asymmetric_decrypt, prv, bytes(x))

    def test_lamps_test_vectors(self):
        """
        The test vector of id-MLKEM1024-ECDH-P384-SHA3-256 of
        draft-ietf-lamps-pq-composite-kem-24, Appendix G
        """
        tc = lamps_test_vector('id-MLKEM1024-ECDH-P384-SHA3-256')

        # the private key is stored as the dk_pkcs8 of the vector, base64 encoded
        prv = base64.b64encode(tc['dk_pkcs8'])
        self.assertEqual(crypto.COMPOSITE_PKCS8_PREFIX + tc['dk'], tc['dk_pkcs8'])
        self.assertEqual(crypto._GCE._parse_prv_key(prv), (tc['dk'], None, None))

        # the public key, stored as the SubjectPublicKeyInfo of ek, matches the certificate x5c
        pub = crypto.GCE.get_public_key(prv)
        spki = base64.b64decode(pub)
        self.assertEqual(spki, crypto.COMPOSITE_SPKI_PREFIX + tc['ek'])
        self.assertIn(spki, tc['x5c'])
        self.assertEqual(crypto.CompositeMLKEM.PublicKey(tc['dk']), tc['ek'])

        # Decaps(dk, c) = k
        self.assertEqual(crypto.CompositeMLKEM.Decaps(tc['dk'], tc['c']), tc['k'])

    def test_upgraded_key_decrypts_legacy_ciphertexts(self):
        legacy_prv, legacy_pub = self.legacy_keypair()
        legacy_ct = crypto.GCE.asymmetric_encrypt(legacy_pub, message)
        self.assertFalse(crypto.GCE.is_pq_ciphertext(legacy_ct))

        pq_prv = crypto.GCE.upgrade_private_key(legacy_prv)
        self.assertTrue(crypto.GCE.is_pq_key(pq_prv))
        self.assertEqual(crypto.GCE.upgrade_private_key(pq_prv), pq_prv)
        self.assertEqual(crypto.GCE.asymmetric_decrypt(pq_prv, legacy_ct), message)
        self.assertEqual(crypto.GCE.get_legacy_public_key(pq_prv), legacy_pub)

        # the composite key is freshly generated at every upgrade (§3.1)
        self.assertNotEqual(crypto.GCE.get_public_key(crypto.GCE.upgrade_private_key(legacy_prv)),
                            crypto.GCE.get_public_key(pq_prv))

        pq_ct = crypto.GCE.asymmetric_encrypt(crypto.GCE.get_public_key(pq_prv), crypto.GCE.asymmetric_decrypt(pq_prv, legacy_ct))
        self.assertTrue(crypto.GCE.is_pq_ciphertext(pq_ct))
        self.assertEqual(crypto.GCE.asymmetric_decrypt(pq_prv, pq_ct), message)

    def test_generated_public_key(self):
        for content_key in (False, True):
            prv, pub = helpers.GCE_orig_generate_keypair(pq=True, content_key=content_key)
            self.assertEqual(pub, crypto.GCE.get_public_key(prv))

    def test_verified_keypairs_are_remembered(self):
        prv, pub = helpers.GCE_orig_generate_keypair(pq=True, content_key=True)
        other_prv, _ = helpers.GCE_orig_generate_keypair(pq=True, content_key=True)
        crypto._verified_pairs.clear()

        calls = []
        real = crypto._GCE.get_public_key

        def get_public_key(prv_key):
            calls.append(prv_key)
            return real(prv_key)

        # A staticmethod: restored from the class dictionary
        self.addCleanup(setattr, crypto._GCE, 'get_public_key', crypto._GCE.__dict__['get_public_key'])
        crypto._GCE.get_public_key = staticmethod(get_public_key)

        # The public key is derived once for a pair, at its first verification
        for _ in range(3):
            self.assertTrue(crypto.GCE.check_public_key(prv, pub))
            crypto.GCE.content_decrypt_b64(prv, crypto.GCE.content_encrypt_b64(pub, b'data', prv))
        self.assertEqual(len(calls), 1)

        # A mismatching pair is not remembered
        for _ in range(2):
            self.assertFalse(crypto.GCE.check_public_key(other_prv, pub))
            self.assertRaises(ValueError, crypto.GCE.content_encrypt_b64, pub, b'data', other_prv)
        self.assertEqual(len(calls), 5)

    def test_upgraded_report_key(self):
        """
        The upgraded key of a report keeps the legacy X25519 key and carries a content key
        """
        legacy_prv, legacy_pub = self.legacy_keypair()
        legacy_ct = crypto.GCE.asymmetric_encrypt(legacy_pub, message)

        prv = crypto.GCE.upgrade_private_key(legacy_prv, content_key=True)
        pub = crypto.GCE.get_public_key(prv)
        self.assertTrue(crypto.GCE.is_pq_key(prv))
        self.assertEqual(crypto.GCE.get_legacy_public_key(prv), legacy_pub)
        self.assertEqual(len(crypto._GCE._content_key(prv)), crypto.CONTENT_KEY_SIZE)
        self.assertEqual(crypto.GCE.upgrade_private_key(prv, content_key=True), prv)

        # the legacy ciphertexts, as the keys of the files, remain decryptable
        self.assertEqual(crypto.GCE.asymmetric_decrypt(prv, legacy_ct), message)

        # the content is accepted only in the content format
        ct = crypto.GCE.content_encrypt_b64(pub, message, prv)
        self.assertEqual(crypto.GCE.content_decrypt_b64(prv, ct), message)
        self.assertRaises(CryptoError, crypto.GCE.content_decrypt, prv, legacy_ct)

        # the keys of the users carry no content key
        self.assertIsNone(crypto._GCE._content_key(crypto.GCE.upgrade_private_key(legacy_prv)))

    def test_content_format(self):
        prv, pub = self.report_keypair()
        ct = crypto.GCE.content_encrypt(pub, message, prv)
        self.assertTrue(crypto.GCE.is_content_ciphertext(ct))
        self.assertFalse(crypto.GCE.is_pq_ciphertext(ct))
        self.assertEqual(len(ct), len(crypto.CONTENT_HEADER) + crypto.AESGCM_NONCE_SIZE + len(message) + crypto.AESGCM_TAG_SIZE)
        self.assertEqual(crypto.GCE.asymmetric_decrypt(prv, ct), message)
        self.assertNotEqual(crypto.GCE.content_encrypt(pub, message, prv), ct)

        ct = crypto.GCE.content_encrypt_b64(pub, message, prv)
        self.assertIsInstance(ct, str)
        self.assertTrue(crypto.GCE.is_content_ciphertext(Base64Encoder.decode(ct)))
        self.assertEqual(crypto.GCE.asymmetric_decrypt(prv, Base64Encoder.decode(ct)), message)

        # str keys, as stored in the database
        ct = crypto.GCE.content_encrypt(pub.decode(), message, prv.decode())
        self.assertEqual(crypto.GCE.asymmetric_decrypt(prv.decode(), ct), message)

    def test_content_context(self):
        """
        The content of a report having a hybrid key is accepted only in the
        content format, that requires the content key
        """
        prv, pub = self.report_keypair()
        ct = crypto.GCE.content_encrypt_b64(pub, message, prv)
        self.assertEqual(crypto.GCE.content_decrypt_b64(prv, ct), message)
        self.assertEqual(crypto.GCE.content_decrypt(prv, Base64Encoder.decode(ct)), message)

        # ciphertexts that anyone can produce with the public key
        forged = crypto.GCE.asymmetric_encrypt_b64(pub, message)
        self.assertEqual(crypto.GCE.asymmetric_decrypt_b64(prv, forged), message)
        self.assertRaises(CryptoError, crypto.GCE.content_decrypt_b64, prv, forged)

        # the content cannot be written without the private key, nor with a
        # hybrid key carrying no content key
        self.assertRaises(ValueError, crypto.GCE.content_encrypt, pub, message)
        user_prv, user_pub = self.pq_keypair()
        self.assertRaises(ValueError, crypto.GCE.content_encrypt, user_pub, message, user_prv)
        self.assertRaises(CryptoError, crypto.GCE.content_decrypt, user_prv, crypto.GCE.content_encrypt(pub, message, prv))

        # legacy keys: legacy ciphertexts, with or without the private key
        legacy_prv, legacy_pub = self.legacy_keypair()
        for ct in [crypto.GCE.content_encrypt_b64(legacy_pub, message, legacy_prv),
                   crypto.GCE.content_encrypt_b64(legacy_pub, message)]:
            self.assertEqual(crypto.GCE.content_decrypt_b64(legacy_prv, ct), message)

        # content read with the key before its upgrade
        self.assertRaises(CryptoError, crypto.GCE.content_decrypt, legacy_prv, crypto.GCE.content_encrypt(pub, b'', prv))


class TestHybridCrypto(HybridKEMTests, HybridCryptoTestCase):
    """
    Tests for the hybrid scheme, Composite ML-KEM id-MLKEM1024-ECDH-P384-SHA3-256
    """
    def test_kem_combine(self):
        """
        The KEM combiner on the example of id-MLKEM1024-ECDH-P384-SHA3-256 of
        draft-ietf-lamps-pq-composite-kem-24, Appendix F
        """
        inputs = [bytes.fromhex('a1bf0978dd52244153fffb43f9fb9c53f241ff9a2e9fb3472abda461065cfa17'),
                  bytes.fromhex('474ebc8a04cda8a1c4e4cfbf0ff2f80d63838d40c593f58e9d634f1c24'
                                'cc4615ee515090dab100cc132f870b8155adc9'),
                  bytes.fromhex('04bef5ac801a13490f6d742bce6b11b4e2473ef33eba106396d146dba2'
                                '5a48767420e50b09e9248ea37bab38ef5a7462a7ced760aefdd9be61052750acdc1'
                                '8a7e51d77f278b1d0c276aa1cd1feeea5c4323b9c04835867d68945d37d9fdef4f1'
                                'c0'),
                  bytes.fromhex('0433d7799c45c83c8d960cd40f8879b32f2fa1f644eee907bf428d1735'
                                '1cffb91f75bc680d10ab3dd0e93b0b38e485f25bd2e8a1a6a63baeb94d31a92b647'
                                '3d1b77589de7ea75afe5e15015de9c75124e58198163b06d1b21261e215f198a0be'
                                '3a')]
        Label = bytes.fromhex('4d4c4b454d313032342d50333834')
        self.assertEqual(crypto.CompositeMLKEM.Label, Label)

        key = crypto.CompositeMLKEM.KemCombiner(*inputs, Label)
        self.assertEqual(key, bytes.fromhex('e54a6e0b0f9ed8f94aeed36c06999ef9fc6af4882cba019eb6b6d650132b880b'))

        for i in range(len(inputs)):
            changed = list(inputs)
            changed[i] = bytes([changed[i][0] ^ 1]) + changed[i][1:]
            self.assertNotEqual(crypto.CompositeMLKEM.KemCombiner(*changed, Label), key)

    def test_legacy_key_cannot_decrypt_pq_ciphertext(self):
        legacy_prv, _ = self.legacy_keypair()
        pq_prv = crypto.GCE.upgrade_private_key(legacy_prv)
        ct = crypto.GCE.asymmetric_encrypt(crypto.GCE.get_public_key(pq_prv), message)
        self.assertRaises(DECRYPTION_ERRORS, crypto.GCE.asymmetric_decrypt, legacy_prv, ct)

    def test_key_formats(self):
        """
        The keys are stored as SubjectPublicKeyInfo and OneAsymmetricKey
        (PKCS#8), base64 encoded, as in the test vectors of the draft; the
        legacy key kept by an upgraded key is a X25519 OneAsymmetricKey
        (RFC 8410), readable by any implementation
        """
        prv, pub = self.pq_keypair()
        self.assertTrue(pub.startswith(crypto.PQ_PUB_KEY_PREFIX))
        self.assertTrue(prv.startswith(crypto.PQ_PRV_KEY_PREFIX))
        der = base64.b64decode(prv)
        self.assertEqual(len(der), len(crypto.COMPOSITE_PKCS8_PREFIX) + crypto.COMPOSITE_SK_SIZE)
        self.assertEqual(base64.b64decode(pub), crypto.COMPOSITE_SPKI_PREFIX + crypto.CompositeMLKEM.PublicKey(der[len(crypto.COMPOSITE_PKCS8_PREFIX):]))

        legacy_prv, _ = self.legacy_keypair()
        upgraded = base64.b64decode(crypto.GCE.upgrade_private_key(legacy_prv))
        x25519 = serialization.load_der_private_key(upgraded[len(der):], None)
        self.assertEqual(x25519.private_bytes_raw(), Base64Encoder.decode(legacy_prv))

        # tradSK is a ECPrivateKey (RFC 5915) without the public key
        sk, _, _ = crypto._GCE._parse_prv_key(prv)
        (_, tradSK) = crypto.CompositeMLKEM.DeserializePrivateKey(sk)
        self.assertEqual(serialization.load_der_private_key(tradSK, None).private_numbers(),
                         crypto.DHKEM.DeserializePrivateKey(tradSK).private_numbers())

    def test_report_key_format(self):
        """
        The key of a report carries a random content key, independent of the
        keys of the KEM, that is wrapped with it for each holder
        """
        prv, pub = self.report_keypair()
        self.assertTrue(crypto.GCE.is_pq_key(prv))
        self.assertEqual(crypto.GCE.get_public_key(prv), pub)
        self.assertTrue(crypto.GCE.check_public_key(prv, pub))
        der = base64.b64decode(prv)
        self.assertEqual(der[-crypto.CONTENT_KEY_SIZE - 2:-crypto.CONTENT_KEY_SIZE], crypto.CONTENT_KEY_PREFIX)
        self.assertEqual(len(crypto._GCE._content_key(prv)), crypto.CONTENT_KEY_SIZE)
        self.assertNotEqual(crypto._GCE._content_key(self.report_keypair()[0]), crypto._GCE._content_key(prv))

        # the other keys carry no content key
        self.assertIsNone(crypto._GCE._content_key(self.pq_keypair()[0]))
        self.assertIsNone(crypto._GCE._content_key(self.legacy_keypair()[0]))

    def test_malformed_keys(self):
        """
        Each key has a single encoding: anything else is rejected
        """
        prv, pub = self.report_keypair()
        der = base64.b64decode(prv)
        composite = der[:len(crypto.COMPOSITE_PKCS8_PREFIX) + crypto.COMPOSITE_SK_SIZE]
        content = der[len(composite):]
        legacy = base64.b64decode(crypto.GCE.upgrade_private_key(self.legacy_keypair()[0]))[len(composite):]
        ec_offset = len(crypto.COMPOSITE_PKCS8_PREFIX) + crypto.MLKEM1024_SEED_SIZE
        b64 = base64.b64encode

        bad_keys = [
            prv + b'\n',
            prv[:-1],
            prv + b'==',
            b64(content + composite),
            b64(composite + content + content),
            b64(composite + content + legacy),
            b64(composite + legacy + legacy),
            b64(composite + content + b'x'),
            b64(composite[:-1]),
            b64(composite[:ec_offset] + b'\x31' + composite[ec_offset + 1:]),
            b64(composite[:-1] + b'\x23'),
            b64(composite + content[:-1]),
            b64(composite + legacy[:-1]),
            # P-384 scalar out of range
            b64(composite[:-len(crypto.EC_PRIVATE_KEY_SUFFIX) - crypto.P384_SCALAR_SIZE] +
                bytes(crypto.P384_SCALAR_SIZE) + crypto.EC_PRIVATE_KEY_SUFFIX),
            Base64Encoder.encode(nacl_random(31)),
            pub,
        ]
        for bad in bad_keys:
            self.assertRaises(ValueError, crypto.GCE.get_public_key, bad)

        spki = base64.b64decode(pub)
        point = len(crypto.COMPOSITE_SPKI_PREFIX) + crypto.MLKEM1024_PK_SIZE
        for bad in [pub + b'\n',
                    b64(spki + spki),
                    b64(spki[:-1]),
                    # a compressed point and a point not on the curve
                    b64(spki[:point] + b'\x02' + spki[point + 1:]),
                    b64(spki[:-1] + bytes([spki[-1] ^ 1])),
                    prv]:
            self.assertRaises(ValueError, crypto.GCE.asymmetric_encrypt, bad, message)

    def test_content_key_is_required(self):
        """
        The content is decrypted only with the content key of the report: a
        key sharing the keys of the KEM cannot decrypt
        """
        prv, pub = self.report_keypair()
        sk, _, content_key = crypto._GCE._parse_prv_key(prv)
        ct = crypto.GCE.content_encrypt(pub, message, prv)

        other_content_key = crypto._GCE._build_pq_prv_key(sk, content_key=nacl_random(crypto.CONTENT_KEY_SIZE))
        for key in [other_content_key, crypto._GCE._build_pq_prv_key(sk)]:
            self.assertRaises(DECRYPTION_ERRORS, crypto.GCE.asymmetric_decrypt, key, ct)
            self.assertRaises(DECRYPTION_ERRORS, crypto.GCE.content_decrypt, key, ct)

        # nor encrypt content that the holders of the key could not decrypt
        (_, tradSK) = crypto.CompositeMLKEM.DeserializePrivateKey(sk)
        other_sk = crypto.CompositeMLKEM.SerializePrivateKey(nacl_random(crypto.MLKEM1024_SEED_SIZE), tradSK)
        other = crypto._GCE._build_pq_prv_key(other_sk, content_key=content_key)
        self.assertRaises(ValueError, crypto.GCE.content_encrypt, pub, message, other)
        self.assertRaises(ValueError, crypto.GCE.content_encrypt, pub, message, self.report_keypair()[0])

        # nor encrypt for a public key replaced with another key
        legacy_prv, legacy_pub = self.legacy_keypair()
        self.assertRaises(ValueError, crypto.GCE.content_encrypt, legacy_pub, message, prv)
        self.assertRaises(ValueError, crypto.GCE.content_encrypt, self.legacy_keypair()[1], message, legacy_prv)

    def test_legacy_ciphertexts_with_header_like_ephemeral_key(self):
        """
        A legacy sealedbox ciphertext whose random ephemeral key starts with
        the header of the hybrid format (probability 2^-40) is still decrypted
        by an upgraded key
        """
        legacy_prv, legacy_pub = self.legacy_keypair()
        prv = crypto.GCE.upgrade_private_key(legacy_prv)
        data = nacl_random(crypto.KEM_HEADER_SIZE)
        ct = crypto.GCE.asymmetric_encrypt(legacy_pub, data)

        self.patch(crypto, 'MAGIC_KEM', ct[:4])
        self.patch(crypto, 'KEM_VERSION_1', ct[4])
        self.assertTrue(crypto.GCE.is_pq_ciphertext(ct))
        self.assertEqual(crypto.GCE.asymmetric_decrypt(prv, ct), data)
        self.assertEqual(crypto.GCE.asymmetric_decrypt(legacy_prv, ct), data)

    def test_legacy_ciphertexts_need_the_legacy_key(self):
        """
        A key born hybrid has no X25519 key: it decrypts no sealedbox
        """
        prv, _ = self.pq_keypair()
        _, legacy_pub = self.legacy_keypair()
        self.assertRaises(CryptoError, crypto.GCE.asymmetric_decrypt, prv, crypto.GCE.asymmetric_encrypt(legacy_pub, message))

    def test_content_tampering(self):
        prv, pub = self.report_keypair()
        ct = crypto.GCE.content_encrypt(pub, message, prv)
        for offset in [0, len(crypto.MAGIC_CONTENT), len(crypto.CONTENT_HEADER), len(ct) - 1]:
            x = bytearray(ct)
            x[offset] ^= 1
            self.assertRaises(DECRYPTION_ERRORS, crypto.GCE.asymmetric_decrypt, prv, bytes(x))

    def test_unwrap_key(self):
        prv, pub = self.pq_keypair()
        tip_prv, _ = self.report_keypair()
        wrapped = Base64Encoder.encode(crypto.GCE.asymmetric_encrypt(pub, tip_prv))
        self.assertEqual(crypto.GCE.unwrap_key(prv, wrapped), tip_prv)
        self.assertEqual(crypto.GCE.unwrap_key(prv.decode(), wrapped.decode()), tip_prv)
        self.assertIsNone(crypto.GCE.unwrap_key(None, wrapped))
        self.assertIsNone(crypto.GCE.unwrap_key(prv, ''))

    def test_pq_unavailable(self):
        prv, pub = self.pq_keypair()
        ct = crypto.GCE.asymmetric_encrypt(pub, message)
        self.patch(crypto, 'MLKEM_AVAILABLE', False)
        self.assertRaises(RuntimeError, crypto.GCE.asymmetric_encrypt, pub, message)
        self.assertRaises(RuntimeError, crypto.GCE.asymmetric_decrypt, prv, ct)

    def _write_plain(self, name, size=300_000):
        path = os.path.join(Settings.tmp_path, name)
        with open(path, "wb") as f:
            f.write(os.urandom(size))
        return path

    def _stream_encrypt(self, pub, src, dst):
        TestCryptoUtils._stream_encrypt(self, pub, src, dst)

    def _stream_encrypt_legacy(self, pub, src, dst, version):
        TestCryptoUtils._stream_encrypt_legacy(self, pub, src, dst, version)

    def _stream_decrypt(self, prv, src, dst):
        TestCryptoUtils._stream_decrypt(self, prv, src, dst)

    def test_streaming_legacy_files_readable_with_upgraded_key(self):
        """
        The existing files are never rewritten: the files of every legacy
        format remain readable with the upgraded key
        """
        prv, pub = self.legacy_keypair()
        upgraded = crypto.GCE.upgrade_private_key(prv)

        for version in [1, 2]:
            plain = self._write_plain(f"v{version}_legacy_plain")
            enc = plain + ".enc"
            dec = plain + ".dec"
            self._stream_encrypt_legacy(pub, plain, enc, version)

            with open(enc, 'rb') as fd:
                raw = fd.read()

            self._stream_decrypt(upgraded, enc, dec)
            self.assertTrue(filecmp.cmp(plain, dec))

            # Reading does not modify the file
            with open(enc, 'rb') as fd:
                self.assertEqual(fd.read(), raw)

            # A different key cannot read it
            other_prv, _ = self.legacy_keypair()
            with self.assertRaises(DECRYPTION_ERRORS):
                self._stream_decrypt(crypto.GCE.upgrade_private_key(other_prv), enc, dec)

    #
    # Streaming v4 (AES-256-GCM STREAM)
    #
    def _v4_file(self, name, pub, size=300_000):
        plain = self._write_plain(name, size)
        enc = plain + ".enc"
        self._stream_encrypt(pub, plain, enc)
        return plain, enc

    def _v4_split(self, path):
        """
        Return the header and the frames of a v4 file
        """
        with open(path, 'rb') as f:
            data = f.read()

        self.assertEqual(data[:5], crypto.V4_AAD)
        offset = 7 + struct.unpack('>H', data[5:7])[0] + crypto.V4_NONCE_PREFIX_SIZE
        header, frames = data[:offset], []
        while offset < len(data):
            size = struct.unpack('>I', data[offset + 1:offset + 5])[0]
            frames.append(data[offset:offset + 5 + size])
            offset += 5 + size

        return header, frames

    def _v4_write(self, path, header, frames, trailer=b''):
        with open(path, 'wb') as f:
            f.write(header + b''.join(frames) + trailer)

    def test_streaming_v4_roundtrip(self):
        for keypair in [self.pq_keypair(), self.legacy_keypair()]:
            prv, pub = keypair
            plain, enc = self._v4_file("v4_plain", pub)
            header, frames = self._v4_split(enc)
            self.assertGreater(len(frames), 1)
            self.assertEqual(crypto.GCE.is_pq_ciphertext(header[7:-crypto.V4_NONCE_PREFIX_SIZE]), crypto.GCE.is_pq_key(pub))
            self._stream_decrypt(prv, enc, plain + ".dec")
            self.assertTrue(filecmp.cmp(plain, plain + ".dec"))

            other_prv, _ = self.pq_keypair()
            self.assertRaises(DECRYPTION_ERRORS, self._stream_decrypt, other_prv, enc, plain + ".dec")

    def test_streaming_v4_empty_file(self):
        prv, pub = self.pq_keypair()
        plain, enc = self._v4_file("v4_empty", pub, 0)
        self._stream_decrypt(prv, enc, plain + ".dec")
        self.assertEqual(os.path.getsize(plain + ".dec"), 0)

    def test_streaming_v4_tampering(self):
        prv, pub = self.pq_keypair()
        plain, enc = self._v4_file("v4_tamper_plain", pub)
        header, frames = self._v4_split(enc)
        self.assertGreater(len(frames), 2)

        def last_flag(frame, flag):
            return bytes([flag]) + frame[1:]

        def flip(frame, offset):
            x = bytearray(frame)
            x[offset] ^= 1
            return bytes(x)

        bad_header = bytearray(header)
        bad_header[-1] ^= 1  # nonce prefix

        cases = {
            'truncated at a frame boundary': (header, frames[:-1], b''),
            'truncated within a frame': (header, frames[:-1] + [frames[-1][:-1]], b''),
            'data after the last frame': (header, frames, b'\x00'),
            'frame after the last frame': (header, frames + [frames[-1]], b''),
            'reordered frames': (header, [frames[1], frames[0]] + frames[2:], b''),
            'duplicated frame': (header, [frames[0]] + frames, b''),
            'removed frame': (header, frames[1:], b''),
            'early last flag': (header, [last_flag(frames[0], 1)], b''),
            'missing last flag': (header, frames[:-1] + [last_flag(frames[-1], 0)], b''),
            'corrupted content': (header, [flip(frames[0], 10)] + frames[1:], b''),
            'corrupted nonce prefix': (bytes(bad_header), frames, b''),
            'oversized frame': (header, [frames[0][:1] + b'\xff' * 4 + frames[0][5:]] + frames[1:], b''),
        }

        for h, f, trailer in cases.values():
            self._v4_write(enc, h, f, trailer)
            self.assertRaises(ValueError, self._stream_decrypt, prv, enc, plain + ".dec")

        # Downgrade of the version
        self._v4_write(enc, header[:4] + bytes([crypto.VERSION_V2]) + header[5:], frames)
        self.assertRaises(DECRYPTION_ERRORS, self._stream_decrypt, prv, enc, plain + ".dec")

        # also of a file written for a legacy key, whose key is read as well in the v2 header
        legacy_prv, legacy_pub = self.legacy_keypair()
        _, legacy_enc = self._v4_file("v4_legacy_downgrade", legacy_pub)
        with open(legacy_enc, 'rb') as f:
            data = f.read()
        with open(legacy_enc, 'wb') as f:
            f.write(data[:4] + bytes([crypto.VERSION_V2]) + data[7:])
        self.assertRaises(ValueError, self._stream_decrypt, legacy_prv, legacy_enc, plain + ".dec")

        # Untampered
        self._v4_write(enc, header, frames)
        self._stream_decrypt(prv, enc, plain + ".dec")
        self.assertTrue(filecmp.cmp(plain, plain + ".dec"))


class TestMLKEMImplementations(helpers.TestGL):
    """
    Verifies the ML-KEM implementations against the test vector of Appendix G of the draft and against each other
    """
    def implementations(self):
        """
        Return the available implementations as (public key from seed, encapsulate, decapsulate)
        """
        ret = {}

        if mlkem_openssl.load():
            ret['openssl'] = (mlkem_openssl.public_key, mlkem_openssl.encapsulate, mlkem_openssl.decapsulate)

        if crypto.MLKEM_CRYPTOGRAPHY:
            ret['cryptography'] = (lambda seed: crypto.MLKEM1024PrivateKey.from_seed_bytes(seed).public_key().public_bytes_raw(),
                                   lambda pk: crypto.MLKEM1024PublicKey.from_public_bytes(pk).encapsulate(),
                                   lambda seed, ct: crypto.MLKEM1024PrivateKey.from_seed_bytes(seed).decapsulate(ct))

        return ret

    def test_lamps_test_vector(self):
        """
        The ML-KEM-1024 test vector of draft-ietf-lamps-pq-composite-kem-24, Appendix G
        """
        if not self.implementations():
            self.skipTest("ML-KEM not available")

        tc = lamps_test_vector('id-alg-ml-kem-1024')

        # implicit rejection: a tampered ciphertext gives a different secret
        bad = bytes([tc['c'][0] ^ 1]) + tc['c'][1:]

        for public_key, _, decapsulate in self.implementations().values():
            self.assertEqual(public_key(tc['dk']), tc['ek'])
            self.assertEqual(decapsulate(tc['dk'], tc['c']), tc['k'])
            self.assertNotEqual(decapsulate(tc['dk'], bad), tc['k'])

    def test_interoperability(self):
        implementations = self.implementations()
        if len(implementations) < 2:
            self.skipTest("A single ML-KEM implementation is available")

        for _ in range(3):
            seed = os.urandom(64)
            pk = next(iter(implementations.values()))[0](seed)

            for public_key, encapsulate, _ in implementations.values():
                self.assertEqual(public_key(seed), pk)
                ss, ct = encapsulate(pk)
                for _, _, decapsulate in implementations.values():
                    self.assertEqual(decapsulate(seed, ct), ss)


class TestHybridCryptoOpenSSL(HybridKEMTests, HybridCryptoTestCase):
    """
    The ML-KEM of the system OpenSSL
    """
    def setUp(self):
        if not mlkem_openssl.load():
            self.skipTest("The OpenSSL library of the system does not support ML-KEM")

        if not crypto.MLKEM_CRYPTOGRAPHY:
            self.skipTest("TestHybridCrypto runs already on the ML-KEM of the system OpenSSL")

        self.patch(crypto, 'MLKEM_CRYPTOGRAPHY', False)
        return HybridCryptoTestCase.setUp(self)


class TestMLKEMOpenSSL(helpers.TestGL):
    """
    Verifies the ML-KEM of the system OpenSSL accessed with ctypes
    """
    def setUp(self):
        if not mlkem_openssl.load():
            self.skipTest("The OpenSSL library of the system does not support ML-KEM")

        return helpers.TestGL.setUp(self)

    def test_invalid_inputs(self):
        seed = os.urandom(64)
        pk = mlkem_openssl.public_key(seed)
        _, ct = mlkem_openssl.encapsulate(pk)

        self.assertRaises(ValueError, mlkem_openssl.public_key, seed[:-1])
        self.assertRaises(ValueError, mlkem_openssl.public_key, seed + b'\x00')
        self.assertRaises(ValueError, mlkem_openssl.encapsulate, pk[:-1])
        self.assertRaises(ValueError, mlkem_openssl.decapsulate, seed, ct[:-1])
        self.assertRaises(ValueError, mlkem_openssl.decapsulate, seed[:-1], ct)

        # a public key whose coefficients are not reduced modulo q (FIPS 203 input check)
        self.assertRaises(ValueError, mlkem_openssl.encapsulate, b'\xff' * mlkem_openssl.PK_SIZE)

    def test_failures_leave_ssl_usable(self):
        """The errors are removed from the error queue shared with the ssl module"""
        peek_error = mlkem_openssl._state.lib.ERR_peek_error
        peek_error.restype, peek_error.argtypes = ctypes.c_ulong, []

        self.assertRaises(ValueError, mlkem_openssl.encapsulate, b'\xff' * mlkem_openssl.PK_SIZE)
        self.assertEqual(peek_error(), 0)

    def test_load(self):
        try:
            self.assertFalse(mlkem_openssl.load('libnonexistent.so'))
        finally:
            self.assertTrue(mlkem_openssl.load())
