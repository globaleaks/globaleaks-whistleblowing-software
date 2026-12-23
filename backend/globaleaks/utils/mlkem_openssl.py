"""
ML-KEM-1024 provided by the OpenSSL library of the system (>= 3.5).

Used by globaleaks.utils.crypto when pyca/cryptography does not support
ML-KEM (< 48) while the system OpenSSL does, as in Debian 13 and Ubuntu
26.04: the implementation of OpenSSL is constant time.

The library is accessed with ctypes, with no type checking by Python:
  - every function used declares its argument and return types;
  - every output buffer has the size fixed by FIPS 203 for ML-KEM-1024 and
    the lengths returned by OpenSSL are verified against it;
  - every object allocated by OpenSSL is released in a finally clause and
    the C buffers holding secrets are wiped with OPENSSL_cleanse (the
    copies returned as Python objects are not);
  - every return value is checked; on failure the error queue of OpenSSL,
    shared with the ssl module, is cleared and ValueError is raised.

The module is usable only after load() succeeds: a library older than 3.5,
missing a function or failing the self test leaves it unused.
"""
import ctypes
import hmac

ALGORITHM = b'ML-KEM-1024'
SEED_SIZE = 64
PK_SIZE = 1568
CT_SIZE = 1568
SS_SIZE = 32

# OSSL_PARAM data type and EVP_PKEY_fromdata selections (openssl/core.h, openssl/evp.h)
OSSL_PARAM_OCTET_STRING = 5
EVP_PKEY_PUBLIC_KEY = 0x86
EVP_PKEY_KEYPAIR = 0x87

MIN_VERSION = 0x30500000

# The library is loaded by its soname, shared by every OpenSSL 3.x: looking
# it up (ctypes.util.find_library) would execute ldconfig, denied by the
# AppArmor profile. Other major versions are not used as not verified.
LIBRARY = 'libcrypto.so.3'


class _State:
    lib = None


_state = _State()


class OSSL_PARAM(ctypes.Structure):
    _fields_ = [('key', ctypes.c_char_p),
                ('data_type', ctypes.c_uint),
                ('data', ctypes.c_void_p),
                ('data_size', ctypes.c_size_t),
                ('return_size', ctypes.c_size_t)]


def _params(key, buf, size):
    """
    Return an OSSL_PARAM array holding an octet string parameter;
    buf must stay referenced until the array is used
    """
    params = (OSSL_PARAM * 2)()
    params[0].key = key
    params[0].data_type = OSSL_PARAM_OCTET_STRING
    params[0].data = ctypes.cast(buf, ctypes.c_void_p)
    params[0].data_size = size
    params[0].return_size = 0
    # params[1] is left zeroed: the end marker
    return params


_PROTOTYPES = {
    'OpenSSL_version_num': (ctypes.c_ulong, []),
    'ERR_clear_error': (None, []),
    'OPENSSL_cleanse': (None, [ctypes.c_void_p, ctypes.c_size_t]),
    'EVP_PKEY_CTX_new_from_name': (ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]),
    'EVP_PKEY_CTX_new_from_pkey': (ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]),
    'EVP_PKEY_CTX_free': (None, [ctypes.c_void_p]),
    'EVP_PKEY_fromdata_init': (ctypes.c_int, [ctypes.c_void_p]),
    'EVP_PKEY_fromdata': (ctypes.c_int, [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_int, ctypes.POINTER(OSSL_PARAM)]),
    'EVP_PKEY_free': (None, [ctypes.c_void_p]),
    'EVP_PKEY_get_octet_string_param': (ctypes.c_int, [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]),
    'EVP_PKEY_encapsulate_init': (ctypes.c_int, [ctypes.c_void_p, ctypes.c_void_p]),
    'EVP_PKEY_encapsulate': (ctypes.c_int, [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]),
    'EVP_PKEY_decapsulate_init': (ctypes.c_int, [ctypes.c_void_p, ctypes.c_void_p]),
    'EVP_PKEY_decapsulate': (ctypes.c_int, [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]),
}


def _fail(msg):
    _state.lib.ERR_clear_error()
    raise ValueError(msg)


def _cleanse(buf):
    _state.lib.OPENSSL_cleanse(buf, ctypes.sizeof(buf))


def _pkey(key, data, size, selection):
    """
    Return a new EVP_PKEY imported from a seed or from a public key; to be released with EVP_PKEY_free
    """
    if not isinstance(data, bytes) or len(data) != size:
        raise ValueError("Invalid ML-KEM-1024 key size")

    buf = ctypes.create_string_buffer(data, size)
    ctx = _state.lib.EVP_PKEY_CTX_new_from_name(None, ALGORITHM, None)
    try:
        if not ctx:
            _fail("ML-KEM-1024 not available")

        pkey = ctypes.c_void_p()
        if _state.lib.EVP_PKEY_fromdata_init(ctx) != 1 or \
           _state.lib.EVP_PKEY_fromdata(ctx, ctypes.byref(pkey), selection, _params(key, buf, size)) != 1 or \
           not pkey:
            _fail("Invalid ML-KEM-1024 key")

        return pkey
    finally:
        _state.lib.EVP_PKEY_CTX_free(ctx)
        _cleanse(buf)


def _pkey_ctx(pkey):
    ctx = _state.lib.EVP_PKEY_CTX_new_from_pkey(None, pkey, None)
    if not ctx:
        _fail("Unable to create the ML-KEM-1024 context")

    return ctx


def public_key(seed: bytes) -> bytes:
    """
    :return: The encapsulation key derived from a 64 bytes seed
    """
    pkey = _pkey(b'seed', seed, SEED_SIZE, EVP_PKEY_KEYPAIR)
    try:
        out = ctypes.create_string_buffer(PK_SIZE)
        outlen = ctypes.c_size_t(0)
        if _state.lib.EVP_PKEY_get_octet_string_param(pkey, b'pub', out, PK_SIZE, ctypes.byref(outlen)) != 1 or \
           outlen.value != PK_SIZE:
            _fail("Unable to export the ML-KEM-1024 public key")

        return out.raw
    finally:
        _state.lib.EVP_PKEY_free(pkey)


def encapsulate(pk: bytes):
    """
    :return: A tuple (shared secret, ciphertext)
    """
    pkey = _pkey(b'pub', pk, PK_SIZE, EVP_PKEY_PUBLIC_KEY)
    ctx = None
    ss = ctypes.create_string_buffer(SS_SIZE)
    try:
        ctx = _pkey_ctx(pkey)
        ct = ctypes.create_string_buffer(CT_SIZE)
        ctlen = ctypes.c_size_t(CT_SIZE)
        sslen = ctypes.c_size_t(SS_SIZE)
        if _state.lib.EVP_PKEY_encapsulate_init(ctx, None) != 1 or \
           _state.lib.EVP_PKEY_encapsulate(ctx, ct, ctypes.byref(ctlen), ss, ctypes.byref(sslen)) != 1 or \
           ctlen.value != CT_SIZE or sslen.value != SS_SIZE:
            _fail("ML-KEM-1024 encapsulation failed")

        return ss.raw, ct.raw
    finally:
        _cleanse(ss)
        if ctx:
            _state.lib.EVP_PKEY_CTX_free(ctx)
        _state.lib.EVP_PKEY_free(pkey)


class PrivateKey:
    """
    A private key imported once from its seed, for more decapsulations
    (the import of the key is about a fifth of a decapsulation)
    """
    def __init__(self, seed: bytes) -> None:
        self._pkey = None
        # Released also if the library is loaded again meanwhile
        self._free = _state.lib.EVP_PKEY_free
        self._pkey = _pkey(b'seed', seed, SEED_SIZE, EVP_PKEY_KEYPAIR)

    def decapsulate(self, ct: bytes) -> bytes:
        """
        :return: The shared secret (a pseudorandom value for an invalid ciphertext, as by FIPS 203)
        """
        if not isinstance(ct, bytes) or len(ct) != CT_SIZE:
            raise ValueError("Invalid ML-KEM-1024 ciphertext size")

        ctx = None
        ss = ctypes.create_string_buffer(SS_SIZE)
        try:
            ctx = _pkey_ctx(self._pkey)
            sslen = ctypes.c_size_t(SS_SIZE)
            if _state.lib.EVP_PKEY_decapsulate_init(ctx, None) != 1 or \
               _state.lib.EVP_PKEY_decapsulate(ctx, ss, ctypes.byref(sslen), ct, CT_SIZE) != 1 or \
               sslen.value != SS_SIZE:
                _fail("ML-KEM-1024 decapsulation failed")

            return ss.raw
        finally:
            _cleanse(ss)
            if ctx:
                _state.lib.EVP_PKEY_CTX_free(ctx)

    def __reduce__(self):
        # Not copied nor serialized: a copy would release the key twice
        raise TypeError("An ML-KEM-1024 private key cannot be copied")

    def __del__(self) -> None:
        if self._pkey:
            self._free(self._pkey)
            self._pkey = None


def decapsulate(seed: bytes, ct: bytes) -> bytes:
    """
    :return: The shared secret (a pseudorandom value for an invalid ciphertext, as by FIPS 203)
    """
    if not isinstance(ct, bytes) or len(ct) != CT_SIZE:
        raise ValueError("Invalid ML-KEM-1024 ciphertext size")

    return PrivateKey(seed).decapsulate(ct)


def _self_test():
    seed = bytes(range(SEED_SIZE))
    pk = public_key(seed)
    ss, ct = encapsulate(pk)
    if not hmac.compare_digest(decapsulate(seed, ct), ss):
        raise ValueError("ML-KEM-1024 self test failed")


def load(name=None):
    """
    Load the library and verify that it provides ML-KEM-1024

    :param name: The name of the library; by default the libcrypto of the system
    :return: True if the module is usable
    """
    _state.lib = None

    try:
        # PyDLL: the calls, below a millisecond, are performed without releasing
        # the GIL; a thread releasing it at each of the calls of an operation
        # waits each time for the other threads to yield it back (up to 5 ms):
        # beside a busy thread an encapsulation takes 30 ms instead of 1.4
        lib = ctypes.PyDLL(name or LIBRARY)

        for fname, (restype, argtypes) in _PROTOTYPES.items():
            f = getattr(lib, fname)
            f.restype = restype
            f.argtypes = argtypes

        if lib.OpenSSL_version_num() < MIN_VERSION:
            return False

        _state.lib = lib
        _self_test()
    except Exception:
        if _state.lib is not None:
            _state.lib.ERR_clear_error()
        _state.lib = None

    return _state.lib is not None

