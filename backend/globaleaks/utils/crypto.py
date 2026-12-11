import base64
import binascii
import fcntl
import hashlib
import os
import pyotp
import secrets
import string
import struct
import threading

from contextlib import nullcontext

from cryptography.hazmat.backends import default_backend
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import constant_time, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from nacl.encoding import Base64Encoder
from nacl.exceptions import CryptoError
from nacl.pwhash import argon2id
from nacl.public import SealedBox, PrivateKey, PublicKey
from nacl.secret import SecretBox
from nacl.utils import random as nacl_random

from typing import Any, Callable, Optional, Tuple, Union

from globaleaks.utils import mlkem_openssl

# --- Optional SecretStream bindings (libsodium >= 1.0.14) ---
try:
    from nacl.bindings import (
        crypto_secretstream_xchacha20poly1305_state,
        crypto_secretstream_xchacha20poly1305_init_pull,
        crypto_secretstream_xchacha20poly1305_pull,
        crypto_secretstream_xchacha20poly1305_HEADERBYTES,
        crypto_secretstream_xchacha20poly1305_TAG_FINAL,
    )
    SECRETSTREAM_AVAILABLE = True
except Exception:
    SECRETSTREAM_AVAILABLE = False


# --- ML-KEM-1024 support ---
# Implementations, in order of preference:
#   - pyca/cryptography >= 48 with OpenSSL >= 3.5 (>= 47 with AWS-LC or BoringSSL);
#   - the OpenSSL library of the system >= 3.5, accessed with ctypes
#     (globaleaks.utils.mlkem_openssl).
try:
    from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM1024PrivateKey, MLKEM1024PublicKey
    MLKEM_CRYPTOGRAPHY = bool(default_backend().mlkem_supported())
except Exception:
    MLKEM_CRYPTOGRAPHY = False

MLKEM_AVAILABLE = MLKEM_CRYPTOGRAPHY or mlkem_openssl.load()


# When True, newly generated keypairs are hybrid (ML-KEM-1024 + P-384)
# and existing keys are upgraded as soon as their private part is available.
PQ_ENABLED = MLKEM_AVAILABLE


crypto_backend = default_backend()
lock = threading.Lock()

# Hybrid keys and ciphertexts: Composite ML-KEM of the IETF LAMPS working group
# (draft-ietf-lamps-pq-composite-kem-24), algorithm
# id-MLKEM1024-ECDH-P384-SHA3-256 (OID 1.3.6.1.5.5.7.6.63), implemented as
# specified: ML-KEM-1024 (FIPS 203) and ECDH on P-384 used as a KEM.
#
#   Encaps(pk):  (mlkemCT, mlkemSS) = ML-KEM.Encaps(mlkemPK)
#                (tradCT, tradSS) = ECDH ephemeral key, ECDH(ephemeral, tradPK)
#                ct = mlkemCT || tradCT                                  (§4.3)
#                ss = SHA3-256(mlkemSS || tradSS || tradCT || tradPK || Label)   (§3.4)
#   Label:       "MLKEM1024-P384"                                         (§6)
#
# The names of the functions and of the values are the ones of the draft.
#
#   Public key:  mlkemPK[1568] || tradPK[97]                             (§4.1)
#   Private key: mlkemSeed[64] (d || z) || ECPrivateKey[64]              (§4.2)
#                ECPrivateKey (RFC 5915) with the curve and without the public key
#   Ciphertext:  mlkemCT[1568] || tradCT[97]                             (§4.3)
#
# The ECDH public keys and ciphertexts are uncompressed points (§4).
#
# Storage (§5.1): the public key is a SubjectPublicKeyInfo (RFC 5280) and
# the private key a OneAsymmetricKey (PKCS#8, RFC 5958) carrying the raw keys
# above, stored base64 encoded as the test vectors of the draft (ek, dk_pkcs8):
#
#   Public key:  base64(SubjectPublicKeyInfo)
#   Private key: base64(OneAsymmetricKey (composite) [|| X25519 key] [|| content key])
#                the X25519 key, for the keys upgraded from a legacy key,
#                being its OneAsymmetricKey (RFC 8410) and the content key,
#                for the keys of the reports, its OCTET STRING
#
# The DER encodings are self-delimiting and their prefixes are fixed, so that
# the base64 of the hybrid keys always starts with the same characters
# (PQ_PUB_KEY_PREFIX, PQ_PRV_KEY_PREFIX).
#
# Both components of a composite key are always generated together and
# never reused (§3.1, §9.3): a legacy X25519 key upgraded to a hybrid key is
# kept besides the new composite key, only to decrypt the legacy sealedbox
# ciphertexts produced for it.
#
# The other keys are the X25519 keys (base64 of 32 bytes) of the previous
# versions.
#
# Hybrid ciphertext of a message:
#     MAGIC_KEM || ver[1] || ct[1665] || AES-256-GCM(data) || tag[16]
# The payload is encrypted with AES-256-GCM with the shared secret key as key
# and the header as associated data; as the key is unique per message a fixed
# nonce is used.
MAGIC_KEM = b'GCEK'
KEM_VERSION_1 = 1
X25519_SIZE = 32
MLKEM1024_SEED_SIZE = 64
MLKEM1024_PK_SIZE = 1568
MLKEM1024_CT_SIZE = 1568
P384_SCALAR_SIZE = 48
P384_POINT_SIZE = 97
COMPOSITE_PK_SIZE = MLKEM1024_PK_SIZE + P384_POINT_SIZE
COMPOSITE_CT_SIZE = MLKEM1024_CT_SIZE + P384_POINT_SIZE
KEM_HEADER_SIZE = len(MAGIC_KEM) + 1 + COMPOSITE_CT_SIZE

# DER encodings, all of fixed length
#   ECPrivateKey ::= SEQUENCE { version 1, privateKey OCTET STRING (48),
#                               parameters [0] secp384r1 (1.3.132.0.34) }
EC_PRIVATE_KEY_PREFIX = bytes.fromhex('303e0201010430')
EC_PRIVATE_KEY_SUFFIX = bytes.fromhex('a00706052b81040022')
COMPOSITE_SK_SIZE = MLKEM1024_SEED_SIZE + len(EC_PRIVATE_KEY_PREFIX) + P384_SCALAR_SIZE + len(EC_PRIVATE_KEY_SUFFIX)
#   AlgorithmIdentifier ::= SEQUENCE { id-MLKEM1024-ECDH-P384-SHA3-256 } (parameters absent)
COMPOSITE_ALGORITHM = bytes.fromhex('300a06082b0601050507063f')
#   OneAsymmetricKey ::= SEQUENCE { version 0, algorithm, privateKey OCTET STRING (128) }
COMPOSITE_PKCS8_PREFIX = bytes.fromhex('308192020100') + COMPOSITE_ALGORITHM + bytes.fromhex('048180')
#   SubjectPublicKeyInfo ::= SEQUENCE { algorithm, subjectPublicKey BIT STRING (1665) }
COMPOSITE_SPKI_PREFIX = bytes.fromhex('30820692') + COMPOSITE_ALGORITHM + bytes.fromhex('0382068200')
#   OneAsymmetricKey ::= SEQUENCE { version 0, algorithm id-X25519 (1.3.101.110),
#                                   privateKey OCTET STRING (CurvePrivateKey OCTET STRING (32)) }
X25519_PKCS8_PREFIX = bytes.fromhex('302e020100300506032b656e04220420')
#   OCTET STRING (32)
CONTENT_KEY_PREFIX = bytes.fromhex('0420')

# The base64 encoded prefixes of the hybrid keys (21 bytes each, 28 characters)
PQ_PUB_KEY_PREFIX = base64.b64encode(COMPOSITE_SPKI_PREFIX)
PQ_PRV_KEY_PREFIX = base64.b64encode(COMPOSITE_PKCS8_PREFIX)

# Message-level padding magic (for symmetric encryption)
MAGIC_PAD = b'\xda\x7a'

# Symmetric encryption format:
#     MAGIC_SYM || version || nonce(12) || AES-256-GCM(padded message) || tag(16)
# The header is authenticated as associated data.
# Data without this header is legacy SecretBox (XSalsa20-Poly1305) data.
MAGIC_SYM = b'GCES'
SYM_VERSION_1 = 1
SYM_HEADER = MAGIC_SYM + bytes([SYM_VERSION_1])
AESGCM_NONCE_SIZE = 12
AESGCM_TAG_SIZE = 16
KEM_NONCE = bytes(AESGCM_NONCE_SIZE)

# Format of the content of a report having a hybrid key (e.g. the content
# written by the whistleblower or by a recipient):
#     MAGIC_CONTENT || version || nonce(12) || AES-256-GCM(message) || tag(16)
# The header is authenticated as associated data.
#
# The key is the content key of the report, a random 256 bit data encryption
# key generated with the key of the report and carried with it: the private
# key of a report is the composite private key followed by the content key,
# and reaches each holder (recipients, whistleblower, custodians) wrapped
# with the hybrid KEM for the key of the holder, as in multi-recipient
# envelope encryption (e.g. age, OpenPGP). The content key is independent of
# the keys of the KEM, and a report is decrypted with a single key
# decapsulation.
#
# Unlike the ciphertexts for a public key, that anyone can produce, this
# format requires the content key, held only by the holders of the report:
# the content of a report having a hybrid key is accepted only in this
# format (GCE.content_decrypt).
MAGIC_CONTENT = b'GCET'
CONTENT_VERSION_1 = 1
CONTENT_HEADER = MAGIC_CONTENT + bytes([CONTENT_VERSION_1])
CONTENT_KEY_SIZE = 32

# Streaming header
MAGIC = b'GCE\x00'
VERSION_V2 = 2

# Streaming format v4, written for the new files:
#     MAGIC || 0x04 || len(sealed) (2) || sealed file key || nonce prefix (7)
#     frames: last (1) || len (4) || AES-256-GCM(padded chunk) || tag(16)
# The frames are encrypted with a random file key following the STREAM
# construction: nonce = prefix || counter (4, big endian) || last (1), with
# MAGIC || version as associated data. Reordered, duplicated, removed or
# truncated frames are detected; a stream not ending with a last frame or
# with data after the last frame is rejected, except the remains of an
# interrupted upgrade of its key (see STREAM_TRAILER_MAGIC). The sealed key is not
# authenticated with the frames so that the key of the file can be
# encrypted again for a new key without rewriting the content.
VERSION_V4 = 4
V4_NONCE_PREFIX_SIZE = 7
V4_AAD = MAGIC + bytes([VERSION_V4])

# The maximum size of a chunk of a v4 stream: a frame declaring a bigger size
# is rejected before reading it
V4_MAX_CHUNK_SIZE = 1 << 20

# Upgrade of the key of the files written by the previous versions
#
# The key of a file encrypted for an X25519 public key (80 bytes in the
# header) is re-encrypted for the hybrid public key without rewriting the
# file: the new ciphertext is appended to the file, followed by a magic, and
# the one in the header is overwritten with zeros.
#
#     file || hybrid ciphertext of the file key || STREAM_TRAILER_MAGIC
STREAM_LEGACY_SEALED_SIZE = 80
STREAM_TRAILER_MAGIC = b'GCE-FILE-KEY-V1\x00'
STREAM_TRAILER_SIZE = KEM_HEADER_SIZE + 32 + AESGCM_TAG_SIZE + len(STREAM_TRAILER_MAGIC)


def _stream_trailer(fd: Any, size: int) -> Optional[bytes]:
    """
    Return the ciphertext of the file key appended to a file, if any
    """
    if size <= STREAM_TRAILER_SIZE:
        return None

    fd.seek(size - STREAM_TRAILER_SIZE)
    trailer = fd.read(STREAM_TRAILER_SIZE)
    if trailer[-len(STREAM_TRAILER_MAGIC):] != STREAM_TRAILER_MAGIC:
        return None

    return trailer[:-len(STREAM_TRAILER_MAGIC)]


def _convert_to_bytes(arg: Union[bytes, str]) -> bytes:
    """
    Convert the argument to bytes if of string type
    :param arg: a string or a byte object
    :return: the converted byte object
    """
    if isinstance(arg, str):

        return arg.encode()
    return arg


def sha256(data: Union[bytes, str]) -> bytes:
    """
    Perform the sha256 of the passed data
    :param data: A data to be hashed
    :return: A hash value
    """
    return hashlib.sha256(_convert_to_bytes(data)).hexdigest().encode()


def generateRandomKey() -> str:
    """
    Return a random secret of 256bits (hex string).
    """
    return secrets.token_hex(32)


def generateRandomPassword(N: int) -> str:
    """
    Return a random password

    The random password generated have the following qualities:
       Is long at least 10 characters randomly choosen in a set of 72 accessible characters
       Contains at least a lowercase ascii letter
       Contains at least an uppercase ascii letter
       Contains at least a symbol in a selction of 10 common and accessible symbols
    """
    accessible_special_symbols = "!?@#+-/*="
    accessible_symbols_set = string.ascii_letters + string.digits + accessible_special_symbols

    password = ''.join(secrets.SystemRandom().choice(accessible_symbols_set) for _ in range(N - 4))
    password += secrets.SystemRandom().choice(string.ascii_lowercase)
    password += secrets.SystemRandom().choice(string.ascii_uppercase)
    password += secrets.SystemRandom().choice(string.digits)
    password += secrets.SystemRandom().choice(accessible_special_symbols)

    return ''.join(secrets.SystemRandom().sample(password, N))


def totpVerify(secret: str, token: str) -> None:
    # RFC 6238: step size 30 sec; valid_window = 1; total size of the window: 1.30 sec
    if not pyotp.TOTP(secret).verify(token, valid_window=1):
        raise ValueError("Invalid TOTP token")


def _mlkem_public_key(seed: bytes) -> bytes:
    if MLKEM_CRYPTOGRAPHY:
        return MLKEM1024PrivateKey.from_seed_bytes(seed).public_key().public_bytes_raw()

    return mlkem_openssl.public_key(seed)


def _mlkem_encapsulate(pk: bytes) -> Tuple[bytes, bytes]:
    """
    :return: A tuple (shared secret, ciphertext)
    """
    if MLKEM_CRYPTOGRAPHY:
        ss, ct = MLKEM1024PublicKey.from_public_bytes(pk).encapsulate()
        if len(ss) != 32 or len(ct) != MLKEM1024_CT_SIZE:
            raise ValueError("Unexpected ML-KEM-1024 encapsulation")

        return ss, ct

    return mlkem_openssl.encapsulate(pk)


def _mlkem_private_key(seed: bytes) -> Any:
    """
    :return: The private key imported from its seed, having the method decapsulate(ct)
    """
    if MLKEM_CRYPTOGRAPHY:
        return MLKEM1024PrivateKey.from_seed_bytes(seed)

    return mlkem_openssl.PrivateKey(seed)


def _mlkem_decapsulate(seed: bytes, ct: bytes) -> bytes:
    return _mlkem_private_key(seed).decapsulate(ct)


class MLKEM:
    """
    ML-KEM-1024 (FIPS 203), the private key being the 64 bytes seed d || z
    """
    @staticmethod
    def KeyGen(mlkemSeed: bytes) -> Tuple[bytes, bytes]:
        """
        :return: (mlkemPK, mlkemSK), mlkemSK being the seed
        """
        return _mlkem_public_key(mlkemSeed), mlkemSeed

    @staticmethod
    def Encaps(mlkemPK: bytes) -> Tuple[bytes, bytes]:
        """
        :return: (mlkemCT, mlkemSS)
        """
        mlkemSS, mlkemCT = _mlkem_encapsulate(mlkemPK)
        return mlkemCT, mlkemSS

    @staticmethod
    def Decaps(mlkemSK: bytes, mlkemCT: bytes) -> bytes:
        return _mlkem_decapsulate(mlkemSK, mlkemCT)


class DHKEM:
    """
    ECDH on P-384 promoted to a KEM (draft-ietf-lamps-pq-composite-kem-24, §2):
    the public keys and the ciphertexts are uncompressed points, the private
    keys ECPrivateKey (RFC 5915) with the curve and without the public key (§4)
    """
    @staticmethod
    def SerializePrivateKey(sk: ec.EllipticCurvePrivateKey) -> bytes:
        return EC_PRIVATE_KEY_PREFIX + sk.private_numbers().private_value.to_bytes(P384_SCALAR_SIZE, 'big') + \
            EC_PRIVATE_KEY_SUFFIX

    @staticmethod
    def DeserializePrivateKey(tradSK: bytes) -> ec.EllipticCurvePrivateKey:
        if len(tradSK) != len(EC_PRIVATE_KEY_PREFIX) + P384_SCALAR_SIZE + len(EC_PRIVATE_KEY_SUFFIX) or \
           not tradSK.startswith(EC_PRIVATE_KEY_PREFIX) or not tradSK.endswith(EC_PRIVATE_KEY_SUFFIX):
            raise ValueError("Invalid P-384 private key")

        # Raises ValueError for a scalar not in [1, n - 1]
        scalar = tradSK[len(EC_PRIVATE_KEY_PREFIX):-len(EC_PRIVATE_KEY_SUFFIX)]
        return ec.derive_private_key(int.from_bytes(scalar, 'big'), ec.SECP384R1())

    @staticmethod
    def SerializePublicKey(pk: ec.EllipticCurvePublicKey) -> bytes:
        return pk.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)

    @staticmethod
    def DeserializePublicKey(tradPK: bytes) -> ec.EllipticCurvePublicKey:
        # Only uncompressed points (§4); the point is verified to be on the curve
        if len(tradPK) != P384_POINT_SIZE or tradPK[0] != 4:
            raise ValueError("Invalid P-384 point")

        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP384R1(), tradPK)

    @staticmethod
    def GenerateKeyPair() -> Tuple[ec.EllipticCurvePrivateKey, ec.EllipticCurvePublicKey]:
        sk = ec.generate_private_key(ec.SECP384R1())
        return sk, sk.public_key()

    @staticmethod
    def DH(skX: ec.EllipticCurvePrivateKey, pkY: ec.EllipticCurvePublicKey) -> bytes:
        return skX.exchange(ec.ECDH(), pkY)

    @staticmethod
    def KeyGen() -> Tuple[bytes, bytes]:
        """
        :return: (tradPK, tradSK)
        """
        sk, pk = DHKEM.GenerateKeyPair()
        return DHKEM.SerializePublicKey(pk), DHKEM.SerializePrivateKey(sk)

    @staticmethod
    def PublicKey(tradSK: bytes) -> bytes:
        """
        Derive tradPK from tradSK (§10.4.2)
        """
        return DHKEM.SerializePublicKey(DHKEM.DeserializePrivateKey(tradSK).public_key())

    @staticmethod
    def Encaps(pkR: bytes) -> Tuple[bytes, bytes]:
        """
        :return: (ct, ss), in the order of TradKEM.Encaps in §3.2
        """
        skE, pkE = DHKEM.GenerateKeyPair()
        ss = DHKEM.DH(skE, DHKEM.DeserializePublicKey(pkR))
        ct = DHKEM.SerializePublicKey(pkE)
        return ct, ss

    @staticmethod
    def Decaps(skR: bytes, ct: bytes) -> bytes:
        pkE = DHKEM.DeserializePublicKey(ct)
        ss = DHKEM.DH(DHKEM.DeserializePrivateKey(skR), pkE)
        return ss  # noqa: RET504 - as written in the draft


class CompositeMLKEM:
    """
    Composite-ML-KEM id-MLKEM1024-ECDH-P384-SHA3-256
    (draft-ietf-lamps-pq-composite-kem-24, §3, §4 and §6)
    """
    Label = b'MLKEM1024-P384'

    @staticmethod
    def SerializePublicKey(mlkemPK: bytes, tradPK: bytes) -> bytes:
        """
        §4.1
        """
        return mlkemPK + tradPK

    @staticmethod
    def DeserializePublicKey(pk: bytes) -> Tuple[bytes, bytes]:
        """
        §4.1
        """
        if len(pk) != COMPOSITE_PK_SIZE:
            raise ValueError("Invalid composite public key")

        mlkemPK = pk[:MLKEM1024_PK_SIZE]
        tradPK = pk[MLKEM1024_PK_SIZE:]
        return mlkemPK, tradPK

    @staticmethod
    def SerializePrivateKey(mlkemSeed: bytes, tradSK: bytes) -> bytes:
        """
        §4.2
        """
        return mlkemSeed + tradSK

    @staticmethod
    def DeserializePrivateKey(sk: bytes) -> Tuple[bytes, bytes]:
        """
        §4.2
        """
        if len(sk) != COMPOSITE_SK_SIZE:
            raise ValueError("Invalid composite private key")

        mlkemSeed = sk[:64]
        tradSK = sk[64:]
        return mlkemSeed, tradSK

    @staticmethod
    def SerializeCiphertext(mlkemCT: bytes, tradCT: bytes) -> bytes:
        """
        §4.3
        """
        return mlkemCT + tradCT

    @staticmethod
    def DeserializeCiphertext(ct: bytes) -> Tuple[bytes, bytes]:
        """
        §4.3
        """
        if len(ct) != COMPOSITE_CT_SIZE:
            raise ValueError("Invalid composite ciphertext")

        mlkemCT = ct[:MLKEM1024_CT_SIZE]
        tradCT = ct[MLKEM1024_CT_SIZE:]
        return mlkemCT, tradCT

    @staticmethod
    def KemCombiner(mlkemSS: bytes, tradSS: bytes, tradCT: bytes, tradPK: bytes, Label: bytes) -> bytes:
        """
        §3.4
        """
        ss = hashlib.sha3_256(mlkemSS + tradSS + tradCT + tradPK + Label).digest()
        return ss  # noqa: RET504 - as written in the draft

    @staticmethod
    def KeyGen() -> Tuple[bytes, bytes]:
        """
        §3.1: both components are freshly generated

        :return: (pk, sk)
        """
        mlkemSeed = nacl_random(MLKEM1024_SEED_SIZE)
        (mlkemPK, _) = MLKEM.KeyGen(mlkemSeed)
        (tradPK, tradSK) = DHKEM.KeyGen()

        pk = CompositeMLKEM.SerializePublicKey(mlkemPK, tradPK)
        sk = CompositeMLKEM.SerializePrivateKey(mlkemSeed, tradSK)
        return pk, sk

    @staticmethod
    def PublicKey(sk: bytes) -> bytes:
        """
        The public key of a private key: mlkemPK from the seed, tradPK
        derived from tradSK (§10.4)
        """
        (mlkemSeed, tradSK) = CompositeMLKEM.DeserializePrivateKey(sk)
        (mlkemPK, _) = MLKEM.KeyGen(mlkemSeed)
        tradPK = DHKEM.PublicKey(tradSK)
        return CompositeMLKEM.SerializePublicKey(mlkemPK, tradPK)

    @staticmethod
    def Encaps(pk: bytes) -> Tuple[bytes, bytes]:
        """
        §3.2

        :return: (ss, ct)
        """
        (mlkemPK, tradPK) = CompositeMLKEM.DeserializePublicKey(pk)

        (mlkemCT, mlkemSS) = MLKEM.Encaps(mlkemPK)
        (tradCT, tradSS) = DHKEM.Encaps(tradPK)

        ct = CompositeMLKEM.SerializeCiphertext(mlkemCT, tradCT)
        ss = CompositeMLKEM.KemCombiner(mlkemSS, tradSS, tradCT, tradPK, CompositeMLKEM.Label)
        return ss, ct

    @staticmethod
    def Decaps(sk: bytes, ct: bytes) -> bytes:
        """
        §3.3; tradPK is derived from tradSK (§10.4). The errors of the
        components are forwarded (§3.5).
        """
        return CompositeMLKEM.DecapsWithLoadedKey(CompositeMLKEM.LoadPrivateKey(sk), ct)

    @staticmethod
    def LoadPrivateKey(sk: bytes) -> Tuple[Any, ec.EllipticCurvePrivateKey, bytes]:
        """
        Not part of the draft: deserialize a private key once for more
        decapsulations (see DecapsWithLoadedKey), a third of the cost of each.

        :return: (mlkemSK, skR, tradPK): the ML-KEM private key imported from
                 its seed (ML-KEM.KeyGen_internal), the P-384 private key
                 and its public key, derived from it (§10.4)
        """
        (mlkemSeed, tradSK) = CompositeMLKEM.DeserializePrivateKey(sk)

        # A single deserialization of tradSK, which computes the public point
        # (a P-384 multiplication holding the GIL)
        skR = DHKEM.DeserializePrivateKey(tradSK)
        return _mlkem_private_key(mlkemSeed), skR, DHKEM.SerializePublicKey(skR.public_key())

    @staticmethod
    def DecapsWithLoadedKey(key: Tuple[Any, ec.EllipticCurvePrivateKey, bytes], ct: bytes) -> bytes:
        """
        §3.3, with the private key deserialized by LoadPrivateKey
        """
        (mlkemSK, skR, tradPK) = key
        (mlkemCT, tradCT) = CompositeMLKEM.DeserializeCiphertext(ct)

        mlkemSS = mlkemSK.decapsulate(mlkemCT)
        tradSS = DHKEM.DH(skR, DHKEM.DeserializePublicKey(tradCT))

        ss = CompositeMLKEM.KemCombiner(mlkemSS, tradSS, tradCT, tradPK, CompositeMLKEM.Label)
        return ss  # noqa: RET504 - as written in the draft


class _StreamingEncryptionObject:
    """
    Streaming encrypt/decrypt with:
        - v1 streaming (SecretBox chunked format), read only
        - v2 streaming (SecretStream XChaCha20-Poly1305), read only
        - v4 streaming (AES-256-GCM STREAM)
    """

    PADDING_FRACTION = 0.05
    PADDING_MIN = 8
    PADDING_MAX = 65535

    def __init__(self, mode: str, user_key: Union[bytes, str], filepath: str) -> None:
        self.mode = mode
        self.user_key = user_key
        self.filepath = filepath

        self.key: Optional[bytes] = None
        self.partial_nonce: Optional[bytes] = None
        self.EOF = False
        self.index = 0
        self.use_secretstream = False
        self.version: Optional[int] = None
        self.data_end = 0
        self.trailer: Optional[bytes] = None

        self.fd = open(filepath, 'wb' if mode == 'ENCRYPT' else 'rb')  # noqa: SIM115 - long-lived handle for streaming (de)cryption, closed explicitly
        try:
            if mode == 'ENCRYPT':
                self._init_encrypt()
            else:
                self._init_decrypt()
        except Exception:
            self.close()
            raise

    def _read(self, size: int) -> bytes:
        """
        Read the encrypted data, that ends where the file ended when opened
        or where the appended file key begins
        """
        return self.fd.read(max(0, min(size, self.data_end - self.fd.tell())))

    def _unseal(self, sealed: bytes) -> bytes:
        """
        Decrypt the file key, read from the end of the file if the one of the header has been replaced
        """
        if len(sealed) != STREAM_LEGACY_SEALED_SIZE and self.trailer is not None:
            # Only the files with a key encrypted with X25519 alone have their key appended
            self.data_end += STREAM_TRAILER_SIZE
            self.trailer = None

        replaced = sealed == bytes(STREAM_LEGACY_SEALED_SIZE)

        if replaced and self.trailer is None:
            # The key has been upgraded after the opening of the file
            pos = self.fd.tell()
            self.data_end = os.fstat(self.fd.fileno()).st_size
            self.trailer = _stream_trailer(self.fd, self.data_end)
            if self.trailer is not None:
                self.data_end -= STREAM_TRAILER_SIZE
            self.fd.seek(pos)

        if self.trailer is None:
            return _GCE.asymmetric_decrypt(self.user_key, sealed)

        if replaced:
            return _GCE.asymmetric_decrypt(self.user_key, self.trailer)

        try:
            return _GCE.asymmetric_decrypt(self.user_key, sealed)
        except Exception:
            # An interrupted overwrite of the key of the header
            return _GCE.asymmetric_decrypt(self.user_key, self.trailer)

    def _pad_bytes(self, data: bytes) -> bytes:
        data = _convert_to_bytes(data)
        n = len(data)
        max_pad = min(max(int(n * self.PADDING_FRACTION), self.PADDING_MIN), self.PADDING_MAX)
        pad_len = secrets.randbelow(max_pad + 1)
        padding = os.urandom(pad_len)
        trailer = struct.pack(">H", pad_len)
        return data + padding + trailer

    def _strip_padded_bytes(self, data: bytes) -> bytes:
        if len(data) < 2:
            return data
        pad_len = struct.unpack(">H", data[-2:])[0]
        if pad_len > len(data) - 2 or pad_len > self.PADDING_MAX:
            return data
        return data[:-(2 + pad_len)]

    def _init_encrypt(self) -> None:
        self.key = nacl_random(32)
        self.version = VERSION_V4
        self._write_header_v4()

    def _write_header_v4(self) -> None:
        sealed = _GCE.asymmetric_encrypt(self.user_key, self.key)
        self.partial_nonce = nacl_random(V4_NONCE_PREFIX_SIZE)
        self.fd.write(V4_AAD)
        self.fd.write(struct.pack('>H', len(sealed)))
        self.fd.write(sealed)
        self.fd.write(self.partial_nonce)
        self.aead = AESGCM(self.key)
        self.index = 0
        self.last_seen = False

    def _read_header_v1(self) -> None:
        sealed = self.fd.read(80)
        if len(sealed) != 80:
            raise ValueError("Corrupted v1 header")
        self.key = self._unseal(sealed)
        self.partial_nonce = self.fd.read(16)
        if len(self.partial_nonce) != 16:
            raise ValueError("Corrupted v1 header: nonce")
        self.box = SecretBox(self.key)
        self.index = 0

    def _read_header_v4(self) -> None:
        sz = self.fd.read(2)
        if len(sz) != 2:
            raise ValueError("Corrupted v4 header: sealed key size")
        sealed_len = struct.unpack('>H', sz)[0]
        sealed = self.fd.read(sealed_len)
        if len(sealed) != sealed_len:
            raise ValueError("Corrupted v4 header: sealed key")
        self.key = self._unseal(sealed)
        # A file whose key is read from its header can end with the remains of
        # an interrupted append of its key, if encrypted with X25519 alone
        self.v4_remains = self.trailer is None and sealed_len == STREAM_LEGACY_SEALED_SIZE
        self.partial_nonce = self.fd.read(V4_NONCE_PREFIX_SIZE)
        if len(self.partial_nonce) != V4_NONCE_PREFIX_SIZE:
            raise ValueError("Corrupted v4 header: nonce")
        self.aead = AESGCM(self.key)
        self.index = 0
        self.last_seen = False

    def _read_header_v2(self) -> None:
        version = self.fd.read(1)
        if len(version) == 1 and version[0] == VERSION_V4:
            self.version = VERSION_V4
            self._read_header_v4()
            return

        if len(version) != 1 or version[0] != VERSION_V2:
            raise ValueError("Unsupported or corrupted v2 header")

        if not SECRETSTREAM_AVAILABLE:
            raise RuntimeError("SecretStream ciphertext but SECRETSTREAM unavailable")

        self.use_secretstream = True
        self.version = VERSION_V2
        sealed = self.fd.read(80)
        if len(sealed) != 80:
            raise ValueError("Corrupted v2 header: sealed key")
        self.key = self._unseal(sealed)
        self.partial_nonce = self.fd.read(16)
        if len(self.partial_nonce) != 16:
            raise ValueError("Corrupted v2 header: nonce")
        ss_header = self.fd.read(crypto_secretstream_xchacha20poly1305_HEADERBYTES)
        if len(ss_header) != crypto_secretstream_xchacha20poly1305_HEADERBYTES:
            raise ValueError("Corrupted v2 header: SS header")
        self.ss_state = crypto_secretstream_xchacha20poly1305_state()
        crypto_secretstream_xchacha20poly1305_init_pull(self.ss_state, ss_header, self.key)

    def _init_decrypt(self) -> None:
        self.data_end = os.fstat(self.fd.fileno()).st_size
        self.trailer = _stream_trailer(self.fd, self.data_end)
        if self.trailer is not None:
            self.data_end -= STREAM_TRAILER_SIZE

        self.fd.seek(0)
        if self.fd.read(len(MAGIC)) == MAGIC:
            self._read_header_v2()
        else:
            self.version = 1
            self.fd.seek(0)
            self._read_header_v1()

    def fullNonce(self, i: int) -> bytes:
        return self.partial_nonce + struct.pack('<Q', i)

    def lastFullNonce(self) -> bytes:
        return self.partial_nonce + struct.pack('>Q', 1)

    def getNextNonce(self, last: int) -> bytes:
        nonce = self.lastFullNonce() if last else self.fullNonce(self.index)
        self.index += 1
        return nonce

    def _v4_nonce(self, last: int) -> bytes:
        if self.index > 0xFFFFFFFF:
            raise ValueError("Too many chunks")
        nonce = self.partial_nonce + struct.pack('>IB', self.index, 1 if last else 0)
        self.index += 1
        return nonce

    def _encrypt_chunk_v4(self, chunk: bytes, last: int) -> None:
        if self.last_seen:
            raise ValueError("Chunk after the last chunk")
        if len(chunk) > V4_MAX_CHUNK_SIZE:
            raise ValueError("Chunk too big")
        self.last_seen = bool(last)
        flag = 1 if last else 0
        ct = self.aead.encrypt(self._v4_nonce(flag), self._pad_bytes(chunk), V4_AAD)
        self.fd.write(struct.pack('>BI', flag, len(ct)))
        self.fd.write(ct)

    def encrypt_chunk(self, chunk: bytes, last: int = 0) -> None:
        self._encrypt_chunk_v4(_convert_to_bytes(chunk), last)

    def _decrypt_chunk_v1(self) -> Tuple[int, bytes]:
        last_flag = self._read(1)
        if not last_flag:
            self.EOF = True
            return 1, b''
        last = struct.unpack('>B', last_flag)[0]
        self.EOF = bool(last)
        len_b = self._read(4)
        if len(len_b) < 4:
            raise ValueError("Corrupted v1 stream: missing length")
        chunk_len = struct.unpack('>I', len_b)[0]
        ct = self._read(chunk_len + 16)
        if len(ct) < chunk_len + 16:
            raise ValueError("Corrupted v1 stream: truncated ciphertext")
        return last, self.box.decrypt(ct, self.getNextNonce(last))

    def _decrypt_chunk_v2(self) -> Tuple[int, bytes]:
        sz = self._read(4)
        if not sz:
            self.EOF = True
            return 1, b''
        if len(sz) < 4:
            raise ValueError("Corrupted v2 stream: frame size")
        frame_len = struct.unpack('>I', sz)[0]
        frame = self._read(frame_len)
        if len(frame) < frame_len:
            raise ValueError("Corrupted v2 stream: truncated frame")
        msg, tag = crypto_secretstream_xchacha20poly1305_pull(self.ss_state, frame, b"")
        last = int(tag == crypto_secretstream_xchacha20poly1305_TAG_FINAL)
        self.EOF = bool(last)
        return last, self._strip_padded_bytes(msg)

    def _decrypt_chunk_v4(self) -> Tuple[int, bytes]:
        if self.last_seen:
            self.EOF = True
            return 1, b''
        hdr = self._read(5)
        if len(hdr) < 5:
            raise ValueError("Corrupted v4 stream: truncated")
        flag, frame_len = struct.unpack('>BI', hdr)
        if flag not in (0, 1):
            raise ValueError("Corrupted v4 stream: invalid frame")
        if frame_len > V4_MAX_CHUNK_SIZE + self.PADDING_MAX + 2 + AESGCM_TAG_SIZE:
            raise ValueError("Corrupted v4 stream: invalid frame size")
        frame = self._read(frame_len)
        if len(frame) < frame_len:
            raise ValueError("Corrupted v4 stream: truncated frame")
        try:
            msg = self.aead.decrypt(self._v4_nonce(flag), frame, V4_AAD)
        except InvalidTag:
            raise ValueError("Corrupted v4 stream: authentication failed")
        if flag:
            remains = self.data_end - self.fd.tell()
            if remains > 0 and not (self.v4_remains and remains <= STREAM_TRAILER_SIZE):
                raise ValueError("Corrupted v4 stream: data after the last frame")
            self.last_seen = self.EOF = True
        return flag, self._strip_padded_bytes(msg)

    def decrypt_chunk(self) -> Tuple[int, bytes]:
        if self.version == VERSION_V4:
            return self._decrypt_chunk_v4()
        return (self._decrypt_chunk_v2 if self.use_secretstream else self._decrypt_chunk_v1)()

    def read(self, a: int) -> bytes:
        return b'' if self.EOF else self.decrypt_chunk()[1]

    def close(self) -> None:
        if self.fd is not None:
            self.fd.close()
            self.fd = None

    def __enter__(self) -> '_StreamingEncryptionObject':
        return self

    def __exit__(self, exc_type: Optional[Any], exc_val: Optional[Any], exc_tb: Optional[Any]) -> None:
        self.close()


# The digests of the keypairs verified by GCE.check_public_key
_verified_pairs = set()
VERIFIED_PAIRS_MAX = 100000

class _GCE:
    options = {
        'OPSLIMIT': 16,
        'MEMLIMIT': 27  # 128MB
    }

    @staticmethod
    def check_equality(user_hash, hash) -> bool:
        """
        Perform hash check for match with a provided hash.
        """
        user_hash = _convert_to_bytes(user_hash)
        x = _convert_to_bytes(hash)

        return constant_time.bytes_eq(user_hash, x)

    @staticmethod
    def generate_receipt() -> str:
        """
        Return a random receipt of 16 digits.
        """
        return f"{secrets.randbelow(10**16):016d}"

    @staticmethod
    def generate_salt(seed: str = '') -> str:
        """
        Return a salt with 128 bits of entropy.
        """
        if seed:
            salt = hashlib.sha256(seed.encode()).digest()[:16]
        else:
            salt = nacl_random(16)

        return Base64Encoder.encode(salt).decode()

    @staticmethod
    def generate_key() -> bytes:
        """
        Generate a 256 bit key.
        """
        return nacl_random(32)

    @staticmethod
    def argon2id(password: str, salt: str, opslimit: int = 16, memlimit: int = 1 << 27) -> str:
        """
        Return the hash of a password.
        """
        password = _convert_to_bytes(password)
        salt = _convert_to_bytes(salt)

        salt_dec = Base64Encoder.decode(salt)

        # The global lock serializes the memory-hard KDFs (login and key
        # derivation, 128MiB each) so that concurrent requests cannot pile up
        # their allocations and exhaust memory. The proof-of-work token verify
        # uses a tiny 1MiB cost and runs on the reactor thread: it must not
        # contend on that lock, otherwise an in-flight password KDF held in the
        # thread pool would stall the single-threaded event loop for its whole
        # duration. libsodium's kdf is itself thread-safe, so the cheap path is
        # safe to run unlocked.
        ctx = lock if memlimit > (1 << 20) else nullcontext()
        with ctx:
            hashv = argon2id.kdf(
                32,
                password,
                salt_dec[0:16],
                opslimit=opslimit,
                memlimit=memlimit
            )

        return Base64Encoder.encode(hashv).decode()

    @staticmethod
    def derive_key(password: Union[bytes, str], salt: str) -> bytes:
        """
        Perform key derivation from a user password.
        """
        return _GCE.argon2id(password, salt, _GCE.options['OPSLIMIT'], 1 << _GCE.options['MEMLIMIT'])

    @staticmethod
    def calculate_key_and_hash(password: Union[bytes, str], salt: str) -> Tuple[bytes, bytes]:
        """
        Calculate and returns password key derivation and key hashing.
        """
        key = Base64Encoder.decode(
            _GCE.argon2id(password.encode(), salt, _GCE.options['OPSLIMIT'] + 1, 1 << _GCE.options['MEMLIMIT'])
        )
        hashv = _GCE.argon2id(password, salt, _GCE.options['OPSLIMIT'], 1 << _GCE.options['MEMLIMIT'])
        return key, hashv

    @staticmethod
    def is_pq_key(key: Union[bytes, str]) -> bool:
        """
        Return True if the provided (public or private) key is a hybrid key
        (Composite ML-KEM, id-MLKEM1024-ECDH-P384-SHA3-256).
        """
        key = _convert_to_bytes(key)
        return key.startswith((PQ_PUB_KEY_PREFIX, PQ_PRV_KEY_PREFIX))

    @staticmethod
    def is_pq_ciphertext(data: Union[bytes, str]) -> bool:
        """
        Return True if the provided ciphertext has the hybrid KEM format.
        """
        data = _convert_to_bytes(data)
        return len(data) > KEM_HEADER_SIZE and data[:len(MAGIC_KEM)] == MAGIC_KEM and data[len(MAGIC_KEM)] == KEM_VERSION_1

    @staticmethod
    def is_content_ciphertext(data: Union[bytes, str]) -> bool:
        """
        Return True if the provided ciphertext has the format of the content of a report.
        """
        data = _convert_to_bytes(data)
        return len(data) >= len(CONTENT_HEADER) + AESGCM_NONCE_SIZE + AESGCM_TAG_SIZE and \
            data[:len(CONTENT_HEADER)] == CONTENT_HEADER

    @staticmethod
    def _require_mlkem() -> None:
        if not MLKEM_AVAILABLE:
            raise RuntimeError("ML-KEM is not available")

    @staticmethod
    def _b64_decode(data: bytes) -> bytes:
        """
        Decode a base64 hybrid key; only the canonical encoding is accepted,
        so that every key has a single encoding
        """
        try:
            der = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            der = b''

        if not der or base64.b64encode(der) != data:
            raise ValueError("Invalid key encoding")

        return der

    @staticmethod
    def _parse_prv_key(prv_key: Union[bytes, str], check: bool = True) -> Tuple[Optional[bytes], Optional[bytes], Optional[bytes]]:
        """
        Return the composite private key sk, the X25519 private key and the
        content key of a private key.

        A legacy key has the X25519 key only; a hybrid key has the composite
        key, the legacy X25519 key it upgraded if any and, if it is the key
        of a report, a content key.

        :param check: Verify the encoding of the components of the composite
                      key, not needed to read the content key (about 0.3 ms)
        """
        prv_key = _convert_to_bytes(prv_key)
        if not _GCE.is_pq_key(prv_key):
            x25519_sk = Base64Encoder.decode(prv_key)
            if len(x25519_sk) != X25519_SIZE:
                raise ValueError("Invalid private key")

            return None, x25519_sk, None

        der = _GCE._b64_decode(prv_key)
        size = len(COMPOSITE_PKCS8_PREFIX) + COMPOSITE_SK_SIZE
        if len(der) < size or not der.startswith(COMPOSITE_PKCS8_PREFIX):
            raise ValueError("Invalid hybrid private key")

        sk, rest = der[len(COMPOSITE_PKCS8_PREFIX):size], der[size:]
        if check:
            (_, tradSK) = CompositeMLKEM.DeserializePrivateKey(sk)
            DHKEM.DeserializePrivateKey(tradSK)

        x25519_sk = content_key = None
        size = len(X25519_PKCS8_PREFIX) + X25519_SIZE
        if len(rest) >= size and rest.startswith(X25519_PKCS8_PREFIX):
            x25519_sk, rest = rest[len(X25519_PKCS8_PREFIX):size], rest[size:]

        if len(rest) == len(CONTENT_KEY_PREFIX) + CONTENT_KEY_SIZE and rest.startswith(CONTENT_KEY_PREFIX):
            content_key = rest[len(CONTENT_KEY_PREFIX):]
        elif rest:
            raise ValueError("Invalid hybrid private key")

        return sk, x25519_sk, content_key

    @staticmethod
    def _build_pq_prv_key(sk: bytes, x25519_sk: Optional[bytes] = None, content_key: Optional[bytes] = None) -> bytes:
        der = COMPOSITE_PKCS8_PREFIX + sk
        if x25519_sk is not None:
            der += X25519_PKCS8_PREFIX + x25519_sk
        if content_key is not None:
            der += CONTENT_KEY_PREFIX + content_key

        return base64.b64encode(der)

    @staticmethod
    def _content_key(prv_key: Union[bytes, str]) -> Optional[bytes]:
        """
        Return the content key carried by the hybrid key of a report (None for the other keys).
        """
        return _GCE._parse_prv_key(prv_key, check=False)[2]

    @staticmethod
    def _parse_pub_key(pub_key: Union[bytes, str]) -> Tuple[Optional[bytes], Optional[bytes]]:
        """
        Return the composite public key pk of a hybrid public key, or the
        X25519 public key of a legacy key.
        """
        pub_key = _convert_to_bytes(pub_key)
        if not _GCE.is_pq_key(pub_key):
            x25519_pk = Base64Encoder.decode(pub_key)
            if len(x25519_pk) != X25519_SIZE:
                raise ValueError("Invalid public key")

            return None, x25519_pk

        der = _GCE._b64_decode(pub_key)
        if len(der) != len(COMPOSITE_SPKI_PREFIX) + COMPOSITE_PK_SIZE or not der.startswith(COMPOSITE_SPKI_PREFIX):
            raise ValueError("Invalid hybrid public key")

        return der[len(COMPOSITE_SPKI_PREFIX):], None

    @staticmethod
    def get_public_key(prv_key: Union[bytes, str]) -> bytes:
        """
        Return the public key matching the provided private key.
        """
        sk, x25519_sk, _ = _GCE._parse_prv_key(prv_key)

        if sk is None:
            return Base64Encoder.encode(PrivateKey(x25519_sk).public_key.encode())

        _GCE._require_mlkem()
        return base64.b64encode(COMPOSITE_SPKI_PREFIX + CompositeMLKEM.PublicKey(sk))

    @staticmethod
    def get_legacy_public_key(prv_key: Union[bytes, str]) -> Optional[bytes]:
        """
        Return the public key of the legacy X25519 key of a private key: the
        key itself for a legacy key, the key it upgraded for an upgraded key.
        """
        x25519_sk = _GCE._parse_prv_key(prv_key)[1]
        if x25519_sk is None:
            return None

        return Base64Encoder.encode(PrivateKey(x25519_sk).public_key.encode())

    @staticmethod
    def check_public_key(prv_key: Union[bytes, str], pub_key: Union[bytes, str]) -> bool:
        """
        Return True if pub_key is empty or matches the public key of prv_key.

        The pairs verified are remembered by their digest: the derivation of
        a hybrid public key costs about a millisecond, and the same pair is
        verified at every write of the content of a report.
        """
        if not pub_key:
            return True

        digest = hashlib.sha384(_convert_to_bytes(prv_key) + b'\x00' + _convert_to_bytes(pub_key)).digest()
        if digest in _verified_pairs:
            return True

        try:
            if not constant_time.bytes_eq(_GCE.get_public_key(prv_key), _convert_to_bytes(pub_key)):
                return False
        except Exception:
            return False

        if len(_verified_pairs) >= VERIFIED_PAIRS_MAX:
            _verified_pairs.clear()

        _verified_pairs.add(digest)
        return True

    @staticmethod
    def generate_keypair(pq: Optional[bool] = None, content_key: bool = False) -> Tuple[bytes, bytes]:
        """
        Generate a keypair.

        The keypair is hybrid (Composite ML-KEM, ML-KEM-1024 + P-384) when
        post-quantum cryptography is enabled, otherwise a legacy X25519 keypair.

        With content_key, as for the key of a report, a hybrid private key
        also carries a random content key (see GCE.content_encrypt).
        """
        if pq is None:
            pq = PQ_ENABLED

        if not pq:
            prv_key = Base64Encoder.encode(PrivateKey.generate().encode())
        else:
            _GCE._require_mlkem()
            pk, sk = CompositeMLKEM.KeyGen()
            prv_key = _GCE._build_pq_prv_key(sk, content_key=nacl_random(CONTENT_KEY_SIZE) if content_key else None)
            return prv_key, base64.b64encode(COMPOSITE_SPKI_PREFIX + pk)

        return prv_key, _GCE.get_public_key(prv_key)

    @staticmethod
    def upgrade_private_key(prv_key: Union[bytes, str], content_key: bool = False) -> bytes:
        """
        Upgrade a legacy X25519 private key to a hybrid key.

        The composite key is freshly generated; the legacy X25519 key is kept
        with it only to decrypt the data previously encrypted for the legacy
        public key. With content_key, as for the key of a report, the key
        also carries a random content key (see GCE.content_encrypt).
        """
        prv_key = _convert_to_bytes(prv_key)
        if _GCE.is_pq_key(prv_key):
            return prv_key

        _GCE._require_mlkem()
        _, sk = CompositeMLKEM.KeyGen()
        return _GCE._build_pq_prv_key(sk, x25519_sk=_GCE._parse_prv_key(prv_key)[1],
                                      content_key=nacl_random(CONTENT_KEY_SIZE) if content_key else None)

    @staticmethod
    def generate_recovery_key(prv_key: bytes) -> Tuple[bytes, bytes]:
        rec_key = _GCE.generate_key()
        pub_key = _GCE.get_public_key(prv_key)
        bkp_key = _GCE.symmetric_encrypt(rec_key, prv_key)
        rec_key_enc = _GCE.asymmetric_encrypt(pub_key, rec_key)
        return Base64Encoder.encode(bkp_key), Base64Encoder.encode(rec_key_enc)

    @staticmethod
    def _pad_for_messages(data: bytes) -> bytes:
        """
        Reuses the same unified padding logic as streaming v2.
        Format:
            data || padding || pad_len(2B)
        """
        data = _convert_to_bytes(data)
        n = len(data)

        frac = _StreamingEncryptionObject.PADDING_FRACTION
        pmin = _StreamingEncryptionObject.PADDING_MIN
        pmax = _StreamingEncryptionObject.PADDING_MAX

        max_pad = int(n * frac)
        if max_pad < pmin:
            max_pad = pmin
        if max_pad > pmax:
            max_pad = pmax

        pad_len = secrets.randbelow(max_pad + 1)
        padding = os.urandom(pad_len)
        trailer = struct.pack(">H", pad_len)

        return data + padding + trailer

    @staticmethod
    def _strip_message_padding(data: bytes) -> bytes:
        """
        Remove padding if valid, else treat as legacy.
        """
        if len(data) < 2:
            return data

        pad_len = struct.unpack(">H", data[-2:])[0]

        if pad_len > _StreamingEncryptionObject.PADDING_MAX:
            return data
        if pad_len > len(data) - 2:
            return data

        return data[:-(2 + pad_len)]

    @staticmethod
    def _symmetric_key(key: Union[bytes, str]) -> bytes:
        key_b = _convert_to_bytes(key)
        if len(key_b) != 32:
            # allow user to pass base64 string
            try:
                key_b = Base64Encoder.decode(key_b)
            except Exception:
                raise ValueError("Symmetric key must be 32 bytes")

            if len(key_b) != 32:
                raise ValueError("Symmetric key must be 32 bytes")

        return key_b

    @staticmethod
    def is_aead_ciphertext(data: Union[bytes, str]) -> bool:
        """
        Return True if the provided ciphertext has the AES-256-GCM symmetric format.
        """
        data = _convert_to_bytes(data)
        return len(data) >= len(SYM_HEADER) + AESGCM_NONCE_SIZE + AESGCM_TAG_SIZE and \
            data[:len(SYM_HEADER)] == SYM_HEADER

    @staticmethod
    def symmetric_encrypt(key: Union[bytes, str], data: Union[bytes, str]) -> bytes:
        """
        Encrypt data with AES-256-GCM, using unified padding.
        """
        key_b = _GCE._symmetric_key(key)
        padded = _GCE._pad_for_messages(_convert_to_bytes(data))
        nonce = nacl_random(AESGCM_NONCE_SIZE)
        return SYM_HEADER + nonce + AESGCM(key_b).encrypt(nonce, padded, SYM_HEADER)

    @staticmethod
    def symmetric_encrypt_b64(key: Union[bytes, str], data: Union[bytes, str]) -> str:
        """
        Perform symmetric encryption returning the ciphertext base64 encoded, as stored in the database.
        """
        return Base64Encoder.encode(_GCE.symmetric_encrypt(key, data)).decode()

    @staticmethod
    def symmetric_decrypt(key: Union[bytes, str], data: Union[bytes, str]) -> bytes:
        """
        Decrypt data encrypted with AES-256-GCM or with legacy SecretBox.
        """
        key_b = _GCE._symmetric_key(key)
        data = _convert_to_bytes(data)

        if _GCE.is_aead_ciphertext(data):
            offset = len(SYM_HEADER)
            nonce = data[offset:offset + AESGCM_NONCE_SIZE]
            try:
                plaintext = AESGCM(key_b).decrypt(nonce, data[offset + AESGCM_NONCE_SIZE:], SYM_HEADER)
                return _GCE._strip_message_padding(plaintext)
            except InvalidTag:
                # A legacy SecretBox ciphertext whose random nonce starts
                # with the header; both formats are authenticated so the
                # fallback cannot be abused.
                pass

        plaintext = SecretBox(key_b).decrypt(data)
        return _GCE._strip_message_padding(plaintext)

    @staticmethod
    def symmetric_decrypt_b64(key: Union[bytes, str], data: Union[bytes, str]) -> bytes:
        """
        Perform symmetric decryption of a base64 encoded ciphertext, as stored in the database.
        """
        return _GCE.symmetric_decrypt(key, Base64Encoder.decode(_convert_to_bytes(data)))

    @staticmethod
    def content_encrypt(pub_key: Union[bytes, str], data: Union[bytes, str], prv_key: Optional[Union[bytes, str]] = None) -> bytes:
        """
        Encrypt data for a key, typically the content of a report for the key of the report.

        When the private key is provided it must match the public key: a
        public key replaced (e.g. with the legacy key it upgraded, or with
        the key of another party) is rejected. With a hybrid private key the
        data is encrypted with AES-256-GCM with the content key carried by
        the key, avoiding the size and the cost of a key encapsulation per
        message; otherwise it is encrypted with GCE.asymmetric_encrypt.

        A hybrid key requires the private key: the content of a report
        having a hybrid key is accepted only in this format (see
        GCE.content_decrypt).
        """
        data = _convert_to_bytes(data)

        if prv_key is None:
            if _GCE.is_pq_key(pub_key):
                raise ValueError("The private key is required")

            return _GCE.asymmetric_encrypt(pub_key, data)

        # The whole key is verified, ML-KEM component included: content
        # encrypted with a key not matching the public key would not be
        # decryptable by the other holders of the key
        if not pub_key or not _GCE.check_public_key(prv_key, pub_key):
            raise ValueError("The private key does not match the public key")

        if not _GCE.is_pq_key(prv_key):
            return _GCE.asymmetric_encrypt(pub_key, data)

        key = _GCE._content_key(prv_key)
        if key is None:
            raise ValueError("The key has no content key")

        return _GCE._content_encrypt(key, data)

    @staticmethod
    def _content_encrypt(key: bytes, data: bytes) -> bytes:
        nonce = nacl_random(AESGCM_NONCE_SIZE)
        return CONTENT_HEADER + nonce + AESGCM(key).encrypt(nonce, data, CONTENT_HEADER)

    @staticmethod
    def content_encryptor_b64(pub_key: Union[bytes, str], prv_key: Union[bytes, str]) -> Any:
        """
        Return a function performing GCE.content_encrypt_b64 for a hybrid
        key of a report, verifying the keypair once (e.g. to encrypt all the
        content of a report)
        """
        if not _GCE.is_pq_key(prv_key) or not pub_key or not _GCE.check_public_key(prv_key, pub_key):
            raise ValueError("The private key does not match the public key")

        key = _GCE._content_key(prv_key)
        if key is None:
            raise ValueError("The key has no content key")

        return lambda data: Base64Encoder.encode(_GCE._content_encrypt(key, _convert_to_bytes(data))).decode()

    @staticmethod
    def content_encrypt_b64(pub_key: Union[bytes, str], data: Union[bytes, str], prv_key: Optional[Union[bytes, str]] = None) -> str:
        """
        Perform GCE.content_encrypt returning the ciphertext base64 encoded, as stored in the database.
        """
        return Base64Encoder.encode(_GCE.content_encrypt(pub_key, data, prv_key)).decode()

    @staticmethod
    def _content_decrypt(key: bytes, data: bytes) -> bytes:
        offset = len(CONTENT_HEADER) + AESGCM_NONCE_SIZE
        return AESGCM(key).decrypt(data[len(CONTENT_HEADER):offset], data[offset:], CONTENT_HEADER)

    @staticmethod
    def content_decrypt(prv_key: Union[bytes, str], data: Union[bytes, str]) -> bytes:
        """
        Decrypt the content of a report encrypted with GCE.content_encrypt.

        With a hybrid key only the content format is accepted: the other
        formats can be produced by anyone knowing the public key, whereas
        the content format requires the content key. With a legacy key the
        content is a legacy ciphertext for the public key.
        """
        data = _convert_to_bytes(data)

        # The content key is authenticated by the decryption itself
        sk, x25519_sk, key = _GCE._parse_prv_key(prv_key, check=False)
        if sk is None:
            return SealedBox(PrivateKey(x25519_sk)).decrypt(data)

        if key is None or not _GCE.is_content_ciphertext(data):
            raise CryptoError("Content not encrypted with the key of the report")

        try:
            return _GCE._content_decrypt(key, data)
        except InvalidTag:
            raise CryptoError("Decryption failed") from None

    @staticmethod
    def content_decrypt_b64(prv_key: Union[bytes, str], data: Union[bytes, str]) -> bytes:
        """
        Perform GCE.content_decrypt of a base64 encoded ciphertext, as stored in the database.
        """
        return _GCE.content_decrypt(prv_key, Base64Encoder.decode(_convert_to_bytes(data)))

    @staticmethod
    def asymmetric_encrypt(pub_key: Union[bytes, str], data: Union[bytes, str]) -> bytes:
        """
        Perform asymmetric encryption.

        Legacy X25519 public keys: libsodium sealedbox (X25519, XSalsa20-Poly1305).
        Hybrid public keys: Composite ML-KEM (ML-KEM-1024 + P-384), AES-256-GCM.
        """
        data = _convert_to_bytes(data)
        pk, x25519_pk = _GCE._parse_pub_key(pub_key)

        if pk is None:
            return SealedBox(PublicKey(x25519_pk)).encrypt(data)

        _GCE._require_mlkem()

        key, ct = CompositeMLKEM.Encaps(pk)
        header = MAGIC_KEM + struct.pack('>B', KEM_VERSION_1) + ct

        return header + AESGCM(key).encrypt(KEM_NONCE, data, header)

    @staticmethod
    def asymmetric_encrypt_b64(pub_key: Union[bytes, str], data: Union[bytes, str]) -> str:
        """
        Perform asymmetric encryption returning the ciphertext base64 encoded, as stored in the database.
        """
        return Base64Encoder.encode(_GCE.asymmetric_encrypt(pub_key, data)).decode()

    @staticmethod
    def asymmetric_decrypt(prv_key: Union[bytes, str], data: Union[bytes, str]) -> bytes:
        """
        Perform asymmetric decryption.

        Hybrid private keys are able to decrypt hybrid ciphertexts, data
        encrypted with their content key (see GCE.content_encrypt) and, if
        upgraded from a legacy key, the legacy sealedbox ciphertexts produced
        for it.
        """
        # The composite key is verified by its use in the decapsulation
        return _GCE._asymmetric_decrypt(_GCE._parse_prv_key(prv_key, check=False), data)

    @staticmethod
    def _asymmetric_decrypt(key: Tuple[Optional[bytes], Optional[bytes], Optional[bytes]], data: Union[bytes, str], loaded: Optional[list] = None) -> bytes:
        """
        :param key: The private key (see _parse_prv_key)
        :param loaded: A list keeping the composite key deserialized, for more decryptions
        """
        data = _convert_to_bytes(data)
        sk, x25519_sk, content_key = key

        if content_key is not None and _GCE.is_content_ciphertext(data):
            try:
                return _GCE._content_decrypt(content_key, data)
            except InvalidTag:
                raise CryptoError("Decryption failed") from None

        if sk is not None and _GCE.is_pq_ciphertext(data):
            _GCE._require_mlkem()

            offset = len(MAGIC_KEM) + 1 + COMPOSITE_CT_SIZE
            try:
                # The errors of the decapsulation are forwarded (§3.5)
                if loaded is None:
                    loaded = []

                if not loaded:
                    loaded.append(CompositeMLKEM.LoadPrivateKey(sk))

                ss = CompositeMLKEM.DecapsWithLoadedKey(loaded[0], data[len(MAGIC_KEM) + 1:offset])
                return AESGCM(ss).decrypt(KEM_NONCE, data[offset:], data[:offset])
            except (InvalidTag, ValueError):
                if x25519_sk is None:
                    raise CryptoError("Decryption failed") from None

                # A legacy sealedbox ciphertext whose random ephemeral key
                # starts with the header; all the formats are authenticated

        if x25519_sk is None:
            raise CryptoError("Unsupported ciphertext")

        return SealedBox(PrivateKey(x25519_sk)).decrypt(data)

    @staticmethod
    def asymmetric_decrypt_b64(prv_key: Union[bytes, str], data: Union[bytes, str]) -> bytes:
        """
        Perform asymmetric decryption of a base64 encoded ciphertext, as stored in the database.
        """
        return _GCE.asymmetric_decrypt(prv_key, Base64Encoder.decode(_convert_to_bytes(data)))

    @staticmethod
    def asymmetric_decryptor_b64(prv_key: Union[bytes, str]) -> Callable[[Union[bytes, str]], bytes]:
        """
        Return a function decrypting base64 encoded ciphertexts as
        asymmetric_decrypt_b64 does, with the private key deserialized once:
        for the decryption of many ciphertexts with a key (e.g. the copies of
        the keys of the reports of a user, a third faster)
        """
        key = _GCE._parse_prv_key(prv_key, check=False)
        loaded = []

        def decrypt(data: Union[bytes, str]) -> bytes:
            return _GCE._asymmetric_decrypt(key, Base64Encoder.decode(_convert_to_bytes(data)), loaded)

        return decrypt

    @staticmethod
    def unwrap_key(prv_key: Optional[Union[bytes, str]], wrapped_key: Optional[Union[bytes, str]]) -> Optional[bytes]:
        """
        Decrypt a base64 encoded copy of a private key encrypted for prv_key.

        :return: The private key or None if any of the arguments is empty
        """
        if not prv_key or not wrapped_key:
            return None

        return _GCE.asymmetric_decrypt_b64(prv_key, wrapped_key)

    @staticmethod
    def streaming_encryption_upgrade_key(prv_key: Union[bytes, str], pub_key: Union[bytes, str], filepath: str) -> bool:
        """
        Re-encrypt for a hybrid public key the key of a file encrypted for
        its X25519 component, without rewriting the file (see STREAM_TRAILER_MAGIC).

        The ciphertext is appended before the one of the header is overwritten:
        an interrupted upgrade leaves the file readable and is completed by the
        following one. An appended ciphertext that is not read back as the key
        of the file (e.g. written only in part before a crash) is removed and
        appended again; the key of the header is overwritten only once the
        appended one is read back.

        :return: True if the key of the file has been upgraded, False if not needed
        """
        if not _GCE.is_pq_key(pub_key) or not _GCE.check_public_key(prv_key, pub_key):
            raise ValueError("A matching hybrid keypair is required")

        with open(filepath, 'r+b', buffering=0) as fd:
            # The upgrades of a file are serialized: two appends would leave a
            # key that the reading of a v4 file takes for data after its end
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX)

            size = os.fstat(fd.fileno()).st_size

            head = fd.read(7)
            if head[:len(MAGIC)] != MAGIC:
                version, offset, sealed_len = 1, 0, STREAM_LEGACY_SEALED_SIZE
            elif len(head) == 7 and head[4] == VERSION_V2:
                version, offset, sealed_len = VERSION_V2, 5, STREAM_LEGACY_SEALED_SIZE
            elif len(head) == 7 and head[4] == VERSION_V4:
                version, offset, sealed_len = VERSION_V4, 7, struct.unpack('>H', head[5:7])[0]
            else:
                raise ValueError("Unsupported or corrupted header")

            if sealed_len != STREAM_LEGACY_SEALED_SIZE:
                return False

            fd.seek(offset)
            sealed = fd.read(sealed_len)
            if len(sealed) != sealed_len:
                raise ValueError("Corrupted header")

            if sealed == bytes(sealed_len):
                return False

            trailer = _stream_trailer(fd, size)

            try:
                key = _GCE.asymmetric_decrypt(prv_key, sealed)
            except Exception:
                # An interrupted overwrite of the key of the header is
                # completed if the appended key is encrypted for this keypair
                if trailer is None:
                    raise

                key = _GCE.asymmetric_decrypt(prv_key, trailer)
            else:
                if trailer is not None:
                    try:
                        appended = constant_time.bytes_eq(_GCE.asymmetric_decrypt(prv_key, trailer), key)
                    except Exception:
                        appended = False

                    if not appended:
                        # Not the key of the file: the remains of an
                        # interrupted append, removed and appended again
                        size -= STREAM_TRAILER_SIZE
                        os.ftruncate(fd.fileno(), size)
                        trailer = None

            if trailer is None:
                if version == VERSION_V4:
                    # The remains of an interrupted upgrade, ignored by the
                    # reading of the file, are removed
                    pos = offset + sealed_len + V4_NONCE_PREFIX_SIZE
                    while True:
                        fd.seek(pos)
                        hdr = fd.read(5)
                        if len(hdr) != 5:
                            raise ValueError("Corrupted v4 stream: truncated")
                        flag, frame_len = struct.unpack('>BI', hdr)
                        pos += 5 + frame_len
                        if pos > size:
                            raise ValueError("Corrupted v4 stream: truncated")
                        if flag:
                            break

                    if pos != size:
                        fd.truncate(pos)
                        size = pos

                trailer = _GCE.asymmetric_encrypt(pub_key, key)

                try:
                    fd.seek(size)
                    if fd.write(trailer + STREAM_TRAILER_MAGIC) != STREAM_TRAILER_SIZE:
                        raise OSError("Unable to append the file key")
                    os.fsync(fd.fileno())
                except Exception:
                    os.ftruncate(fd.fileno(), size)
                    raise

                trailer = _stream_trailer(fd, size + STREAM_TRAILER_SIZE)

            # The key of the header is removed only once the appended one is read back from the file
            if trailer is None or not constant_time.bytes_eq(_GCE.asymmetric_decrypt(prv_key, trailer), key):
                raise ValueError("The file key appended to the file is not the key of the file")

            fd.seek(offset)
            if fd.write(bytes(sealed_len)) != sealed_len:
                raise OSError("Unable to overwrite the file key")
            os.fsync(fd.fileno())

        return True

    @staticmethod
    def streaming_encryption_open(mode: str, user_key: Union[bytes, str], filepath: str) -> _StreamingEncryptionObject:
        return _StreamingEncryptionObject(mode, user_key, filepath)


GCE = _GCE()
