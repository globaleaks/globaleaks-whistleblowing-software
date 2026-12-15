import json
import mimetypes
import os
import re
import hashlib
import unicodedata

from datetime import datetime
from urllib.parse import quote


from nacl.encoding import Base64Encoder
from twisted.internet import abstract
from twisted.internet.defer import DeferredLock, inlineCallbacks
from twisted.protocols.basic import FileSender
from twisted.python.failure import Failure

from globaleaks.utils.ip import get_ip_identity
from globaleaks import models
from globaleaks.orm import transact
from globaleaks.rest import errors
from globaleaks.sessions import Sessions
from globaleaks.settings import Settings
from globaleaks.state import State
from globaleaks.transactions import db_get_user
from globaleaks.utils import dpop
from globaleaks.utils.crypto import GCE, sha256
from globaleaks.utils.ip import check_ip
from globaleaks.utils.log import log
from globaleaks.utils.securetempfile import SecureTemporaryFile
from globaleaks.utils.utility import datetime_now

mimetypes.add_type('text/javascript', '.js')


# RFC 7230 token characters; a value made only of these needs no quoting.
_token_chars = frozenset(
    "!#$%&'*+-.0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ^_`abcdefghijklmnopqrstuvwxyz|~"
)


def quote_header_value(value):
    """
    Quote a header parameter value (port of werkzeug.http.quote_header_value).

    A bare token is returned unchanged; anything else is wrapped in double
    quotes with `\\` and `"` backslash-escaped. The escaping is what prevents
    an attacker-controlled filename from breaking out of the quoted-string.
    """
    if not value:
        return '""'

    if _token_chars.issuperset(value):
        return value

    value = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{value}"'


def sanitize_filename(filename):
    """
    Reduce a client-supplied filename to a bare, line-break-free basename.

    `os.path.basename` drops any directory components (path traversal), and
    `splitlines()` removes every line-boundary character (CR, LF, and the wider
    set Python recognises: VT, FF, FS/GS/RS, NEL, LS, PS). This is the single
    sanitization step shared by both ends of a file's lifecycle: it cleans the
    name stored at upload time (then reflected into the UI, emails and the
    Content-Disposition header) and is reapplied as defense in depth when a
    download header is built.
    """
    return ''.join(os.path.basename(filename).splitlines())


def content_disposition_attachment(filename):
    """
    Build a safe Content-Disposition "attachment" header value (RFC 6266).

    Port of the logic in werkzeug.utils.send_file: the filename of a download
    can be attacker-controlled (e.g. a whistleblower chooses the name of an
    uploaded attachment), so a raw name could otherwise break out of the
    quoted-string and dictate the filename the recipient's browser saves
    (Content-Disposition spoofing).

    An ASCII name is emitted as a single, escaped "filename". A non-ASCII name
    additionally gets a percent-encoded "filename*" (RFC 5987) for modern
    browsers, with an ASCII-folded "filename" fallback for legacy clients.
    """
    filename = sanitize_filename(filename)

    try:
        filename.encode('ascii')
    except UnicodeEncodeError:
        fallback = unicodedata.normalize('NFKD', filename).encode('ascii', 'ignore').decode('ascii')
        encoded = quote(filename, safe="!#$&+-.^_`|~")  # safe = RFC 8187 attr-char (ex RFC 5987)
        return f"attachment; filename={quote_header_value(fallback)}; filename*=UTF-8''{encoded}"

    return f'attachment; filename={quote_header_value(filename)}'


def decode_utf16_string(string):
    try:
        string = Base64Encoder.decode(string)
    except ValueError:
        raise errors.InvalidAuthentication

    if len(string) % 2:
        raise errors.InvalidAuthentication

    uint8_array = [c for c in string]
    uint16_array = []
    for i in range(len(uint8_array)):
        if not (i%2):
             uint16_array.append(uint8_array[i] | (uint8_array[i+1] << 8))
    return ''.join(map(chr, uint16_array))


def serve_file(request, fo):
    filesender = FileSender()

    def on_success(byte):
        fo.close()

    def on_error(error):
        filesender.consumer.unregisterProducer()
        fo.close()

    if request.finished:
        fo.close()
        return None

    d = filesender.beginFileTransfer(fo, request)
    d.addCallback(on_success)
    d.addErrback(on_error)

    return d


def connection_check(tid, role, client_ip, client_using_tor):
    """
    Accept or refuse a connection in relation to the platform settings

    :param tid: A tenant ID
    :param role: A user role
    :param client_ip: A client IP
    :param client_using_tor: A boolean for signaling Tor use
    """
    cache = State.tenants[tid].cache
    ip_filter_enabled_key = f'ip_filter_{role}_enable'
    ip_filter_key = f'ip_filter_{role}'
    https_allowed_key = f'https_{role}'

    ip_filter_enabled = cache.get(ip_filter_enabled_key)
    if ip_filter_enabled:
        ip_filter = cache.get(ip_filter_key)
        if not check_ip(client_ip, ip_filter):
            raise errors.InvalidAuthentication

    https_allowed = cache.get(https_allowed_key)
    if not https_allowed and not client_using_tor:
        raise errors.InvalidAuthentication


def db_confirmation_check(session, tid, user_id, secret, password=False, derived=None):
    """
    Verify the confirmation of an operation: the code of the two factor
    authentication, if enabled and if the password is not required, otherwise
    the password

    :param derived: The key of a password of the previous kind derived before
                    the transaction (see auth.legacy_calculate_key_and_hash)
    :return: True if the credential verified is the strongest one of the user:
             False for the password of a user having the two factor
             authentication enabled
    """
    from globaleaks.handlers.auth import db_get_legacy_key_and_hash

    user = db_get_user(session, tid, user_id)

    if user.two_factor_secret and not password:
        State.totp_verify(user.two_factor_secret, secret)
    else:
        if len(user.hash) == 64:
            try:
                hash = sha256(Base64Encoder.decode(secret.encode())).decode()
            except ValueError:
                # Not a key derived from a password (e.g. a two factor authentication code)
                raise errors.InvalidAuthentication
        else:
            _, hash = db_get_legacy_key_and_hash(derived, secret, user.salt)

        if not GCE.check_equality(hash, user.hash):
            raise errors.InvalidAuthentication

    return not (password and user.two_factor_secret)


@transact
def confirmation_check(session, tid, user_id, secret, password=False, derived=None):
    return db_confirmation_check(session, tid, user_id, secret, password, derived)


@transact
def get_confirmation_legacy_salt(session, tid, user_id, password=False):
    """
    Return the salt of the password of the previous kind a confirmation is
    to be verified with, None if it is not
    """
    user = db_get_user(session, tid, user_id)

    if (user.two_factor_secret and not password) or len(user.hash) == 64:
        return None

    return user.salt



def open_tip_file(cc, wrapped_tip_prv_key, name, path, wrapped_files_prv_key=None):
    """
    Decrypt the name of a file of a report and open the file for decryption,
    to be run in a thread: the key of a report is decapsulated with the hybrid KEM

    :param cc: The private key of the user or of the whistleblower
    :param wrapped_tip_prv_key: Its copy of the key of the report
    :param wrapped_files_prv_key: Its copy of the key of the files of the
                                  previous encryption models, if any
    :return: A tuple (name, file object)
    """
    tip_prv_key = GCE.asymmetric_decrypt_b64(cc, wrapped_tip_prv_key)
    name = GCE.content_decrypt_b64(tip_prv_key, name).decode()

    try:
        return name, GCE.streaming_encryption_open('DECRYPT', tip_prv_key, path)
    except Exception:
        if not wrapped_files_prv_key:
            raise

        files_prv_key = GCE.asymmetric_decrypt_b64(cc, wrapped_files_prv_key)
        return name, GCE.streaming_encryption_open('DECRYPT', files_prv_key, path)


def open_tip_file_and_metadata(cc, wrapped_tip_prv_key, name, size, path, wrapped_files_prv_key=None):
    """
    Decrypt the name and the size of a file of a report and open the file for decryption,
    to be run in a thread (see open_tip_file)

    :return: A tuple (key of the report, name, size, file object)
    """
    tip_prv_key = GCE.asymmetric_decrypt_b64(cc, wrapped_tip_prv_key)
    name = GCE.content_decrypt_b64(tip_prv_key, name).decode()
    if size:
        size = int(GCE.content_decrypt_b64(tip_prv_key, str(size)).decode())

    try:
        return tip_prv_key, name, size, GCE.streaming_encryption_open('DECRYPT', tip_prv_key, path)
    except Exception:
        if not wrapped_files_prv_key:
            raise

        files_prv_key = GCE.asymmetric_decrypt_b64(cc, wrapped_files_prv_key)
        return tip_prv_key, name, size, GCE.streaming_encryption_open('DECRYPT', files_prv_key, path)


# The confirmations being verified, by the session counting them (see
# BaseHandler.check_confirmation)
confirmation_locks = {}


# The attempts of with_tip_key
TIP_KEY_ATTEMPTS = 5


class TipKeyChanged(Exception):
    """
    The copy of the key of a report read under the write lock is not the
    one decrypted before the transaction (e.g. upgraded meanwhile)
    """


def db_tip_key(tip_keys, copy):
    """
    Return the key of a report from the copy read under the write lock,
    decrypted before the transaction (see with_tip_key)

    :param tip_keys: The copies decrypted, {copy: key}, None without a user key
    """
    if tip_keys is None or not copy:
        return None

    if copy not in tip_keys:
        raise TipKeyChanged

    return tip_keys[copy]


@transact
def get_tip_key(session, tid, role, user_id, object_id, cc):
    """
    Return the copy of the key of a report held by a user, and the key: a
    whistleblower holds the one of its report, a recipient the one of its
    tip of the report object_id, a custodian the one of the identity access
    request object_id.

    The copy is decrypted after the query, in the thread of the transaction:
    a transaction only reading holds no lock once its query has returned
    (pysqlite begins a transaction only at the first write statement)

    :return: A tuple (copy, key), ('', None) without a copy
    """
    if role == 'whistleblower':
        ret = session.query(models.InternalTip.crypto_tip_prv_key) \
                     .filter(models.InternalTip.id == user_id,
                             models.InternalTip.tid == tid).one_or_none()
    elif role == 'custodian':
        ret = session.query(models.IdentityAccessRequestCustodian.crypto_tip_prv_key) \
                     .filter(models.IdentityAccessRequestCustodian.identityaccessrequest_id == object_id,
                             models.IdentityAccessRequestCustodian.custodian_id == user_id).one_or_none()
    else:
        ret = session.query(models.ReceiverTip.crypto_tip_prv_key) \
                     .filter(models.ReceiverTip.internaltip_id == object_id,
                             models.ReceiverTip.receiver_id == user_id).one_or_none()

    copy = ret[0] if ret else ''

    return copy, GCE.unwrap_key(cc, copy)


@inlineCallbacks
def with_tip_key(tid, role, user_id, object_id, cc, function, *args):
    """
    Perform a transaction writing the content of a report with the key of
    the report, decrypted before from the copy held by a user (see
    get_tip_key): the hybrid decapsulation (about 2 ms) is never performed
    under the write lock. While the copy read by the transaction
    under the write lock is not the one decrypted (e.g. upgraded meanwhile)
    the transaction is aborted and the copy is read and decrypted again.

    :param cc: The private key of the user
    :param function: The transaction, receiving the copies decrypted as tip_keys (see db_tip_key)
    """
    for _ in range(TIP_KEY_ATTEMPTS):
        tip_keys = None
        if cc:
            copy, key = yield get_tip_key(tid, role, user_id, object_id, cc)
            tip_keys = {copy: key} if copy else {}

        try:
            return (yield function(*args, tip_keys=tip_keys))
        except TipKeyChanged:
            pass

    # Not expected: a copy changes only at the upgrades of the keys
    raise errors.ForbiddenOperation


class BaseHandler:
    check_roles = 'admin'
    handler_exec_time_threshold = 120
    cache_resource = False
    invalidate_cache = False

    # For the handlers changing only data of their own tenant (e.g. the
    # preferences of a user): on the root tenant the cache of the other
    # tenants, that depends on its configuration only, is then kept
    invalidate_cache_of_tenant_only = False

    # Set by the handlers of the root tenant changing another tenant (e.g.
    # creating it): the tenant refreshed is then that one alone, in place of
    # the root one and all the others with it
    invalidate_cache_tid = None
    root_tenant_only = False
    root_tenant_or_management_only = False
    # The permission required to reach the handler, reads included; None leaves it to the role
    # check; a single permission or a tuple of alternatives
    require_permission = None
    upload_handler = False
    uploaded_file = None
    allowed_mimetypes = []

    def __init__(self, state, request):
        self.name = type(self).__name__
        self.state = state
        self.request = request
        self.request.start_time = datetime.now()
        self.token = None

        # DPoP (RFC 9449): the cleartext session id presented in the X-Session
        # header (needed to compute the `ath` claim) and the verified thumbprint
        # of the request's DPoP proof (cached once verified).
        self.session_id_cleartext = None
        self.dpop_thumbprint = None
        self.dpop_checked = False

        # True when the request is authenticated solely by a session bearing
        # token, a path that is exempt from the DPoP proof of possession check.
        self.session_from_token = False

        self.session = self.get_session()

    def get_session(self):
        if hasattr(self, 'session'):
            return self.session

        session = None

        # Check token header and arg
        token = self.request.headers.get(b'x-token')
        token_arg = self.request.args.get(b"token")
        if token_arg:
            token = token_arg[0]

        if token:
            # Throttle token validation per client IP before the proof-of-work
            # verification so that a burst of invalid redemptions cannot
            # monopolize the reactor with synchronous Argon2 work. Tor clients
            # share an exit identity and are excluded to avoid penalizing them.
            if not self.request.client_using_tor and \
               State.RateLimit.check(b"token_validations_per_minute_per_ip:" + get_ip_identity(self.request.client_ip).encode(), 100, 60) > 0:
                return None

            try:
                self.token = self.state.tokens.validate(token)
                if self.token.session is not None and \
                   self.token.session.id in Sessions:
                    # The token keeps its own reference to the session object, so
                    # without re-checking liveness it would keep authenticating
                    # after logout, after Sessions.revoke() (used on password,
                    # role and permission changes) and after natural expiry: all
                    # of those only drop the entry from Sessions. The stored
                    # session id is already the hashed key used by Sessions.
                    session = self.token.session
                    self.session_from_token = True
            except Exception:
                return None

        # Check session header
        session_id = self.request.headers.get(b'x-session')
        if session_id:
            try:
                self.session_id_cleartext = session_id.decode()
            except UnicodeDecodeError:
                # Not the id of any session
                return

            session = Sessions.get(self.session_id_cleartext)
            self.session_from_token = False

        if session is None or session.tid != self.request.tid:
            return None

        if session.role != 'whistleblower' and \
           self.state.tenants[1].cache.get('log_accesses_of_internal_users', False):
             self.request.log_ip_and_ua = True

        return session

    def dpop_request_fields(self):
        """Return the (proof, htm, htu) tuple of the current request for DPoP."""
        return (self.request.headers.get(b'dpop'),
                self.request.method.decode(),
                self.dpop_htu())

    def dpop_htu(self):
        """
        Reconstruct the htu claim: the request path only, without scheme, host,
        query or fragment. See globaleaks.utils.dpop for why the binding is
        path-only rather than the full RFC 9449 request URI.

        request.path has been stripped of the tenant prefix by the API router,
        so both client and server compute the same value.
        """
        return self.request.path.decode()

    def get_dpop_thumbprint(self):
        """
        Verify the DPoP proof of a session-establishing request and return the
        thumbprint (jkt) to bind to the new session.

        When the request already carried a session whose proof was verified by
        check_dpop, that thumbprint is reused to avoid re-validating (and double
        -consuming the jti of) the same proof.
        """
        if self.dpop_thumbprint is None:
            self.dpop_thumbprint = dpop.verify_dpop_proof(*self.dpop_request_fields())

        return self.dpop_thumbprint

    @staticmethod
    def validate_python_type(value, python_type):
        """
        Return True if the python class instantiates the specified python_type.
        """
        if value is None:
            return True

        if python_type is int:
            try:
                int(value)
                return True
            except Exception:
                return False

        if python_type is bool and isinstance(value, str) and value in {'true', 'false'}:
            return True

        return isinstance(value, python_type)

    @staticmethod
    def validate_regexp(value, type):
        """
        Return True if the python class matches the given regexp.
        """
        return isinstance(value, str) and bool(re.match(type, value))

    @staticmethod
    def validate_type(value, type):
        retval = False

        if value is None:
            log.err("-- Invalid python_type, in [%s] expected %s", value, type)

        # if it's callable, than assumes is a primitive class
        elif callable(type):
            retval = BaseHandler.validate_python_type(value, type)
            if not retval:
                log.err("-- Invalid python_type, in [%s] expected %s", value, type)

        # value as "{foo:bar}"
        elif isinstance(type, dict):
            retval = BaseHandler.validate_request(value, type)
            if not retval:
                log.err("-- Invalid JSON/dict [%s] expected %s", value, type)

        # regexp
        elif isinstance(type, str):
            retval = BaseHandler.validate_regexp(value, type)
            if not retval:
                log.err("-- Failed Match in regexp [%s] against %s", value, type)

        # value as "[ type ]"
        elif isinstance(type, list):
            if not isinstance(value, list):
                return False

            # empty list is ok
            if not value:
                retval = True

            else:
                retval = all(BaseHandler.validate_type(x, type[0]) for x in value)
                if not retval:
                    log.err("-- List validation failed [%s] of %s", value, type)

        return retval

    @staticmethod
    def validate_request(request, request_template):
        """
        Takes a string that represents a JSON requests and checks to see if it
        conforms to the request type it is supposed to be.

        This request must be either a dict or a list. This function may be called
        recursively to validate sub-parameters that are also go GLType.
        """
        if not isinstance(request, (dict, list)):
            try:
                request = json.loads(request)
            except Exception:
                raise errors.InputValidationError

        if isinstance(request_template, dict):
            if not isinstance(request, dict):
                raise errors.InputValidationError

            success_check = 0
            keys_to_strip = []
            for key, value in request.items():
                if key not in request_template:
                    # strip whatever is not validated
                    #
                    # reminder: it's not possible to raise an exception for the
                    # in case more values are present because it's normal that the
                    # client will send automatically more data.
                    #
                    # e.g. the client will always send 'creation_date' attributes of
                    #      objects and attributes like this are present generally only
                    #      from the second request on.
                    #
                    keys_to_strip.append(key)
                    continue

                if not BaseHandler.validate_type(value, request_template[key]):
                    log.err("Received key %s: type validation fail", key)
                    raise errors.InputValidationError(f"Key ({key}) type validation failure")
                success_check += 1

            for key in keys_to_strip:
                del request[key]

            for key, value in request_template.items():
                if key not in request:
                    log.debug("Key %s expected but missing!", key)
                    log.debug("Received schema %s - Expected %s",
                              request.keys(), request_template.keys())
                    raise errors.InputValidationError(f"Missing key {key}")

                if not BaseHandler.validate_type(request[key], value):
                    log.err("Expected key: %s type validation failure", key)
                    raise errors.InputValidationError(f"Key ({key}) double validation failure")

                if isinstance(value, (dict, list)) and value:
                    BaseHandler.validate_request(request[key], value)

                success_check += 1

            if success_check != len(request_template) * 2:
                log.err("Success counter double check failure: %d", success_check)
                raise errors.InputValidationError("Success counter double check failure")

        elif isinstance(request_template, list):
            if not isinstance(request, list):
                raise errors.InputValidationError

            if not all(BaseHandler.validate_type(x, request_template[0]) for x in request):
                raise errors.InputValidationError(f"Not every element in {request} is {request_template[0]}")

        return request

    def redirect(self, url):
        self.request.setResponseCode(301)
        self.request.setHeader(b'location', url)

    def check_file_presence(self, filepath):
        if not os.path.exists(filepath) or not os.path.isfile(filepath):
            raise errors.ResourceNotFound

    @inlineCallbacks
    def check_confirmation(self, password=False):
        """
        Verify the confirmation of an operation, in a thread as every other
        transaction: on the reactor the query, and the key derivation of the
        passwords of the previous kind, would hold every other request
        """
        from globaleaks.handlers.auth import legacy_calculate_key_and_hash

        user_id = self.session.user_id

        @inlineCallbacks
        def verify():
            # A malformed confirmation fails as a wrong one
            secret = decode_utf16_string(self.request.headers.get(b'x-confirmation', b''))

            # The derivation of a password of the previous kind takes the
            # thread of the derivations, as the ones of the logins, and not
            # one of the transactions
            salt = yield get_confirmation_legacy_salt(self.session.user_tid, user_id, password)
            derived = yield legacy_calculate_key_and_hash(secret, salt)
            strongest = yield confirmation_check(self.session.user_tid, user_id, secret, password, derived)

            # The password does not restore the budget of a user having the two
            # factor authentication enabled: who knows it would alternate it
            # with the codes, trying them without a limit
            if strongest:
                self.budget_session().properties.pop('confirmation_failures', None)

        yield self.verify_within_budget(verify)

    @inlineCallbacks
    def verify_within_budget(self, verify):
        """
        Perform a verification of the credentials of the user of the session,
        counting its failures

        :param verify: A function raising InvalidAuthentication or
                       InvalidTwoFactorAuthCode on a wrong credential
        :return: The result of the function
        """
        # The credentials of a session are verified one at a time: verified
        # at once, each would be counted only once verified, and a row of them
        # sent together would all be verified beyond the budget
        holder = self.budget_session()
        lock = confirmation_locks.setdefault(holder.id, DeferredLock())
        yield lock.acquire()

        try:
            # The confirmations verified meanwhile may have exhausted the
            # budget and ended the session
            if self.session.id not in Sessions:
                raise errors.InvalidAuthentication

            try:
                ret = yield verify()
            except (errors.InvalidAuthentication, errors.InvalidTwoFactorAuthCode):
                # Count consecutive failures and drop the session once
                # the budget is exhausted: this prevents a session-holding attacker
                # from brute forcing the six-digit TOTP or the password used to
                # authorize sensitive operations (e.g. disable_2fa, get_recovery_key).
                # Counted on the session the user logged in with, as the sessions
                # opened from it on the other tenants (see Session.parent) are
                # opened again with a new budget
                failures = holder.properties.get('confirmation_failures', 0) + 1
                if failures >= 5:
                    # Also the session this one has been opened from (see
                    # Session.parent), which would open new ones with a new budget
                    Sessions.revoke(self.session.user_tid, self.session.user_id)
                    Sessions.revoke(self.session.tid, self.session.user_id)
                else:
                    holder.properties['confirmation_failures'] = failures

                raise

            return ret
        finally:
            lock.release()
            if not lock.locked and not lock.waiting:
                confirmation_locks.pop(holder.id, None)

    def budget_session(self):
        """
        Return the session counting the failed confirmations of the session of the request
        """
        parent = dict.get(Sessions, self.session.parent) if self.session.parent else None
        return parent if parent is not None else self.session

    def open_file(self, filepath):
        self.check_file_presence(filepath)

        return open(filepath, 'rb')

    def write_file(self, filename, filepath):
        if isinstance(filepath, str):
            compressed_path = filepath + '.br'

            accept_encoding = self.request.getHeader('Accept-Encoding')
            if accept_encoding and 'br' in accept_encoding and os.path.exists(compressed_path):
                self.request.compressed = True
                filepath = compressed_path

            fp = self.open_file(filepath)
        else:
            fp = filepath

        mimetype, _ = mimetypes.guess_type(filename)

        if mimetype not in self.allowed_mimetypes:
            mimetype = 'application/octet-stream'

        self.request.setHeader(b'Content-Type', mimetype)

        return serve_file(self.request, fp)

    def write_file_as_download(self, filename, fp):
        if isinstance(fp, str):
            fp = self.open_file(fp)

        self.request.setHeader(b'Content-Type', 'application/octet-stream')
        self.request.setHeader(b'Content-Disposition',
                               content_disposition_attachment(filename))

        return serve_file(self.request, fp)

    def serialize_download(self, fn, *args):
        # Serialize the exports of the reports per user: a user runs at most one
        # at a time and the rest queue rather than being rejected, so a single
        # user cannot multiply the decrypt/compress cost. The lock is dropped
        # once idle so download_locks stays bounded.
        key = self.session.user_id
        lock = self.state.download_locks.get(key)
        if lock is None:
            lock = DeferredLock()
            self.state.download_locks[key] = lock

        def drop_if_idle(result):
            if not lock.locked and not lock.waiting:
                self.state.download_locks.pop(key, None)
            return result

        # DeferredLock.run acquires the lock, runs fn, and releases it (even on
        # failure); drop_if_idle then prunes the map once no one is queued.
        return lock.run(fn, *args).addBoth(drop_if_idle)

    def process_file_upload(self):
        if b'flowFilename' not in self.request.args:
            return

        for key in (b'flowFilename', b'flowTotalSize', b'flowIdentifier',
                    b'flowChunkNumber', b'flowTotalChunks', b'file'):
            values = self.request.args.get(key)
            if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], bytes):
                raise errors.InputValidationError

        try:
            total_file_size = int(self.request.args[b'flowTotalSize'][0])
            chunk_number = int(self.request.args[b'flowChunkNumber'][0])
            total_chunks = int(self.request.args[b'flowTotalChunks'][0])
            file_id = self.request.args[b'flowIdentifier'][0].decode()
            filename = self.request.args[b'flowFilename'][0].decode()
        except (ValueError, UnicodeError):
            raise errors.InputValidationError

        if total_file_size < 0 or not file_id or not 1 <= chunk_number <= total_chunks:
            raise errors.InputValidationError

        # A file is uploaded once by a session, as a report is submitted once
        # (see db_create_submission): the client sends a file again with the
        # identifier it gave it when the response to its last chunk was lost,
        # and the file may be already attached and its temporary copy consumed
        # (see the delivery job). Its chunks are acknowledged as received, so
        # that the file is not attached twice nor sent again in full.
        if self.session and file_id in self.session.uploaded_files:
            return

        # The upload belongs to the session, and to the tenant, that started
        # it: the identifier is chosen by the client, and the chunks of
        # another session would be added to its file or attach it elsewhere
        owner = (self.request.tid, self.session.id if self.session else None)

        # (read without renewing its expiration, for a chunk to be refused)
        f = dict.get(self.state.TempUploadFiles, file_id)
        if f is not None and getattr(f, 'owner', None) != owner:
            raise errors.ResourceNotFound

        if f is None:
            # An upload starts from its first chunk: any other one belongs to
            # an upload whose file has expired, and acknowledged would let the
            # client complete an upload of which nothing is kept
            if chunk_number != 1:
                raise errors.ResourceNotFound

            if self.session and self.session.role == 'whistleblower':
                user_id = self.session.user_id.encode()
                block = State.RateLimit.check(b"attachments_per_hour_per_report:" + user_id,
                                              State.tenants[1].cache.threshold_attachments_per_hour_per_report,
                                              3600)
                if block:
                    raise errors.ForbiddenOperation()

            f = SecureTemporaryFile(Settings.tmp_path)
            f.owner = owner
            # The digests are accumulated on the cleartext chunks as they
            # arrive: the temporary file on disk is encrypted with an ephemeral
            # key, so hashing it afterwards would attest the ciphertext of a
            # key that dies with the process rather than the evidence itself.
            f.hash_sha256_ctx = hashlib.sha256()
            f.hash_sha512_ctx = hashlib.sha512()
            self.state.TempUploadFiles[file_id] = f

        # The file expires when no chunk is received for the timeout, however long the upload lasts
        self.state.TempUploadFiles.reset_timeout(f)

        max_file_size = self.state.tenants[self.request.tid].cache.maximum_filesize
        max_file_size_bytes = max_file_size * 1024 * 1024

        chunk_size = len(self.request.args[b'file'][0])
        if chunk_size > max_file_size_bytes or total_file_size > max_file_size_bytes:
            log.err("File upload request rejected: file too big", tid=self.request.tid)
            raise errors.FileTooBig(max_file_size)

        with f.open('w') as f:
            # Chunks are uploaded strictly in order (simultaneousUploads: 1). Anything that
            # is not the next expected chunk is a re-send of one already received (its
            # response was lost, e.g. on a connection the server closed after its idle
            # timeout): acknowledge it with the regular 201 without rewriting or
            # re-finalizing. Rewriting would duplicate bytes and desync the ChaCha20
            # keystream, while re-finalizing the last chunk would attach the file twice.
            # process_file_upload runs synchronously on the reactor thread, so this
            # check-and-write needs no lock.
            #
            # The file is finalized again only when its finalization has
            # failed, at the re-send of its last chunk: acknowledged as the
            # others, the file would be shown as uploaded and be attached to nothing.
            # Nothing is added to a file being finalized or already finalized.
            #
            # The last chunk of a file still being finalized is not
            # acknowledged: the finalization may fail, and the file be
            # attached to nothing while shown as uploaded. Refused, it is sent
            # again by the client, and acknowledged or finalized again.
            if f.finalization is not None:
                if f.finalization == 'running' and chunk_number == total_chunks:
                    raise errors.ForbiddenOperation

                return None

            if chunk_number == f.written_chunks + 1:
                # Checked on the chunks written: a chunk sent again is
                # already counted in the size of the file
                if f.size + chunk_size > max_file_size_bytes:
                    log.err("File upload request rejected: file too big", tid=self.request.tid)
                    raise errors.FileTooBig(max_file_size)

                f.write(self.request.args[b'file'][0])
                f.hash_sha256_ctx.update(self.request.args[b'file'][0])
                f.hash_sha512_ctx.update(self.request.args[b'file'][0])
                f.written_chunks += 1
            elif chunk_number != f.written_chunks:
                return None

            if chunk_number != total_chunks:
                return

            f.finalization = 'running'

        filename = sanitize_filename(filename)
        mime_type, _ = mimetypes.guess_type(filename)
        mime_type = mime_type or 'application/octet-stream'  # Default MIME type if None
        sha256_digest = f.hash_sha256_ctx.hexdigest()
        sha512_digest = f.hash_sha512_ctx.hexdigest()

        # Prepare the uploaded file metadata
        self.uploaded_file = {
            'id': file_id,
            'date': datetime_now(),
            'name': filename,
            'type': mime_type,
            'size': total_file_size,
            'filename': os.path.basename(f.filepath),
            'body': f,
            'description': self.request.args.get(b'description', [''])[0],
            'reference_id': self.request.args.get(b'reference_id', [''])[0],
            'visibility': self.request.args.get(b'visibility', [''])[0],
            'hash_sha256': sha256_digest,
            'hash_sha512': sha512_digest
        }

    def conclude_file_upload(self, result):
        """
        Record the outcome of the handling of the uploaded file (see process_file_upload)
        """
        self.uploaded_file['body'].finalization = None if isinstance(result, Failure) else 'done'

        if self.session and not isinstance(result, Failure):
            self.session.uploaded_files.add(self.uploaded_file['id'])

        return result

    def write_upload_plaintext_to_disk(self, destination):
        """
        :param destination: the path where to store the file
        :return: a descriptor dictionary for the saved file
        """
        try:
            log.debug('Creating file %s with %d bytes', destination, self.uploaded_file['size'])

            with self.uploaded_file['body'].open('r') as encrypted_file, open(destination, 'wb') as plaintext_file:
                while True:
                    chunk = encrypted_file.read(abstract.FileDescriptor.bufferSize)
                    if not chunk:
                        break

                    plaintext_file.write(chunk)

        finally:
            self.uploaded_file['path'] = destination

    def root_or_management_session(self):
        """
        Tell whether the request comes from the administrators of the platform
        """
        return self.request.tid == 1 or \
            bool(self.session and self.session.properties and
                 self.session.properties.get('management_session', False))

    def check_root_or_management_session(self):
        if not self.root_or_management_session():
            raise errors.ForbiddenOperation

    def check_execution_time(self):
        self.request.execution_time = datetime.now() - self.request.start_time

        if self.request.execution_time.seconds > self.handler_exec_time_threshold:
            err_tup = ("Handler [%s] exceeded execution threshold (of %d secs) with an execution time of %.2f seconds",
                       self.name, self.handler_exec_time_threshold, self.request.execution_time.seconds)
            log.err(*err_tup, tid=self.request.tid)
