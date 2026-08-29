import json
from twisted.internet import defer
from twisted.internet.threads import deferToThread

from globaleaks.db import sync_refresh_tenant_cache
from globaleaks.handlers.base import connection_check
from globaleaks.rest import errors
from globaleaks.utils import dpop
from globaleaks.rest.cache import Cache
from globaleaks.state import State
from globaleaks.utils.ip import get_ip_identity
from globaleaks.utils.json import JSONEncoder
from globaleaks.utils.log import log
from globaleaks.utils.utility import deferred_sleep


USERS_ROLES = {'any', 'admin', 'analyst', 'auditor', 'custodian', 'receiver'}
BYPASS_PATHS = {b"/api/auth/token", b"/api/auth/type", b"/api/report"}

# CSP violation reports are accepted unauthenticated (browsers post them without
# credentials); these thresholds bound a flood so it cannot evict genuine
# reports from the bounded rotating CSP log nor impose sustained synchronous
# write load on the reactor. Excess reports are dropped.
CSP_REPORTS_PER_MINUTE_PER_IP = 30
CSP_REPORTS_PER_MINUTE_PER_SYSTEM = 1000

# A search of the reports decrypts the answers of all the reports of the user
# (about two seconds for ten thousand reports): the searches beyond this
# threshold are delayed, and refused once the delay reaches the longest one
SEARCHES_PER_MINUTE_PER_USER = 20

# A session pending a mandatory step (reset-token password change, forced
# password change, password-age expiry, or mandatory two-factor enrollment) is
# confined to this minimal set of endpoints: read its own preferences, perform
# the change/enrollment through operations, and refresh or close the session.
# The operations endpoint is further restricted to the allowed operation by
# UserOperationHandler.
ENFORCED_LIMITED_APIS = {b"/api/user/preferences", b"/api/user/operations", b"/api/auth/session"}

# The seconds of delay from which a request beyond a threshold is refused
RATE_LIMIT_MAX_DELAY = 60

def has_session_or_token(self):
    return self.token or self.session


def check_session_or_token(self):
    # Ensures a token or a session is included in the request
    if self.request.path not in BYPASS_PATHS and not has_session_or_token(self):
        raise errors.InternalServerError("Invalid request: No token and no session")


def check_dpop(self):
    # Enforce the RFC 9449 DPoP proof bound to the presented session. Sessions
    # presented via the X-Session header must carry a valid proof signed by the
    # bound key, matching the request method/URI and the session-token hash
    # (ath). Session-establishing handlers (login, submission) carry no session
    # yet and perform their own proof verification and binding.
    # A single request carries a single proof; verifying it once is sufficient
    # (a handler method is dispatched once in production). The guard keeps proof
    # verification idempotent so that a repeated invocation is not rejected as a
    # jti replay.
    if self.dpop_checked:
        return

    self.dpop_checked = True

    if self.session is None or self.session_id_cleartext is None:
        return

    proof, htm, htu = self.dpop_request_fields()
    self.dpop_thumbprint = dpop.verify_dpop_proof(proof, htm, htu,
                                                  thumbprint=self.session.dpop_jkt,
                                                  ath=dpop.compute_ath(self.session_id_cleartext))


def check_authentication(self, roles):
    # Performs role checks on the user session
    if isinstance(roles, str):
        roles = {roles}
    else:
        roles = set(roles)

    if 'any' in roles:
        return

    if self.session and self.session.tid == self.request.tid:
        if (self.session.properties.get('reset_token') or
            self.session.properties.get('password_change_needed') or
            self.session.properties.get('require_two_factor')) and \
           self.request.path not in ENFORCED_LIMITED_APIS:
            raise errors.ForbiddenOperation

        if ('user' in roles and self.session.role in USERS_ROLES) or \
           self.session.role in roles:
            # Enforce the session-owning tenant's connection policy on every
            # authenticated request, so that a session cannot be used from a
            # network or transport (e.g. non-Tor) that the tenant rejects,
            # regardless of how or where the session was originally minted.
            connection_check(self.session.tid, self.session.role,
                             self.request.client_ip, self.request.client_using_tor)
            return

    raise errors.NotAuthenticated


def decorator_require_session_or_token(f):
    # Decorator that ensures a token or a session is included in the request
    def wrapper(self, *args, **kwargs):
        check_session_or_token(self)
        return f(self, *args, **kwargs)

    return wrapper


def decorator_authentication(f, roles):
    # Decorator that performs role checks on the user session
    def wrapper(self, *args, **kwargs):
        check_authentication(self, roles)
        return f(self, *args, **kwargs)

    return wrapper


def decorator_dpop(f):
    # Decorator that enforces the DPoP proof bound to the presented session
    def wrapper(self, *args, **kwargs):
        check_dpop(self)
        return f(self, *args, **kwargs)

    return wrapper


def decorator_require_permission(f, permission):
    # Decorator that enforces the permission declared by the handler on the
    # authenticated session. It wraps every method, reads included: an area an
    # administrator does not manage is one it does not read either, its content
    # being as much part of the area as its configuration. A handler that
    # declares no permission (permission is None) is left open. The declaration
    # is a single permission or a collection of alternatives of which the
    # session must hold at least one. It runs after the authentication
    # decorator, so the session is present and its tenant already reconciled;
    # the check fails closed on a missing session.
    permissions = (permission,) if isinstance(permission, str) else permission

    def wrapper(self, *args, **kwargs):
        if permissions and not (self.session and any(self.session.has_permission(p) for p in permissions)):
            raise errors.ForbiddenOperation

        return f(self, *args, **kwargs)

    return wrapper


def decorator_cache_get(f):
    # Decorator that checks if the requests resource is cached
    def wrapper(self, *args, **kwargs):
        c = Cache.get(self.request.tid, self.request.path, self.request.language)
        if c is None:
            # A change committed while the request is served invalidates the
            # cache before the answer, read before it, would be stored there
            # and served until the next change
            generation = Cache.generation(self.request.tid)
            d = defer.maybeDeferred(f, self, *args, **kwargs)
            d.addCallback(lambda data: Cache.set(self.request.tid, self.request.path, self.request.language, b'application/json', json.dumps(data, cls=JSONEncoder), generation)[1])
            return d
        self.request.setHeader(b'Content-type', c[0])
        return c[1]

    return wrapper


def decorator_cache_invalidate(f):
    def wrapper(self, *args, **kwargs):
        d = defer.maybeDeferred(f, self, *args, **kwargs)

        def callback(result):
            # The handler may find out that it has changed nothing
            if not self.invalidate_cache:
                return result

            # The tenant of the request, or the one that the handler tells
            # to have changed (see BaseHandler.invalidate_cache_tid)
            tid = self.request.tid if self.invalidate_cache_tid is None else self.invalidate_cache_tid

            # The root tenant is refreshed with all the others, depending
            # on its configuration, unless the handler changes only data
            # of its own tenant (see BaseHandler.invalidate_cache_of_tenant_only)
            only = self.invalidate_cache_of_tenant_only
            Cache.invalidate(tid, only)

            # Once more at the end of the refresh: an answer read meanwhile
            # from the tenants not yet refreshed would be stored as current
            d = deferToThread(sync_refresh_tenant_cache, tid, only)
            d.addErrback(lambda failure: log.err("Unable to refresh the cache of tenant %d: %s", tid, failure.getErrorMessage()))
            d.addBoth(lambda _: Cache.invalidate(tid, only))
            return result

        d.addCallback(callback)

        return d

    return wrapper

def decorator_rate_limit(f):
    def wrapper(self, *args, **kwargs):
        root_tenant = State.tenants.get(1)
        if not root_tenant:
            return

        delay = False
        refuse = False
        block = False
        client_ip = get_ip_identity(self.request.client_ip).encode()
        tid = str(self.request.tid).encode()
        path = self.request.path
        if path in (b'/api/auth/authentication', b'/api/auth/tokenauth', b'/api/auth/receiptauth'):
            # Login endpoints are throttled regardless of any presented session:
            # a session must not exempt the caller from the login thresholds
            # (e.g. minting unlimited submission sessions via empty receipts)
            if not self.request.client_using_tor:
                delay = State.RateLimit.check(b"logins_per_minute_per_tenant_per_ip:" + tid + b":" + client_ip,
                                              root_tenant.cache.threshold_logins_per_minute_per_tenant_per_ip,
                                              60)

                # The counter per IP address is the only one beyond which a
                # login is refused: it is consumed by every login, also by
                # the ones already delayed by the counter above, that
                # would otherwise keep it from ever being exhausted
                refuse = State.RateLimit.check(b"logins_per_minute_per_ip:" + client_ip,
                                               root_tenant.cache.threshold_logins_per_minute_per_ip,
                                               60)

                delay = delay or refuse

            delay = delay or \
                    State.RateLimit.check(b"logins_per_minute_per_tenant:" + tid,
                                          root_tenant.cache.threshold_logins_per_minute_per_tenant,
                                          60)

            delay = delay or \
                    State.RateLimit.check(b"logins_per_minute_per_system",
                                          root_tenant.cache.threshold_logins_per_minute_per_system,
                                          60)
        elif path == b'/api/support':
            # Support requests are throttled regardless of any presented
            # session or token: a token-only caller must not be able to
            # enqueue unbounded administrator notification mail.
            if not self.request.client_using_tor:
                block = State.RateLimit.check(b"support_per_hour_per_tenant_per_ip:" + tid + b":" + client_ip,
                                              root_tenant.cache.threshold_support_per_hour_per_tenant_per_ip,
                                              3600) > 0

                block = block or \
                        State.RateLimit.check(b"support_per_hour_per_ip:" + client_ip,
                                              root_tenant.cache.threshold_support_per_hour_per_ip,
                                              3600) > 0

            block = block or \
                    State.RateLimit.check(b"support_per_hour_per_tenant:" + tid,
                                          root_tenant.cache.threshold_support_per_hour_per_tenant,
                                          3600) > 0

            block = block or \
                    State.RateLimit.check(b"support_per_hour_per_system",
                                          root_tenant.cache.threshold_support_per_hour_per_system,
                                          3600) > 0

        elif path == b'/api/signup':
            # Signup is public and allocates persistent tenant state plus
            # administrator notification mail: a token-only caller must not be
            # able to register unbounded tenants. Signup is served only on the
            # root tenant, so per-IP limits are enforced (skipped on Tor, where
            # the client IP is not meaningful) together with a per-system
            # backstop that also bounds Tor traffic.
            if not self.request.client_using_tor:
                block = State.RateLimit.check(b"signups_per_minute_per_ip:" + client_ip,
                                              root_tenant.cache.threshold_signups_per_minute_per_ip,
                                              60) > 0

                block = block or \
                        State.RateLimit.check(b"signups_per_hour_per_ip:" + client_ip,
                                              root_tenant.cache.threshold_signups_per_hour_per_ip,
                                              3600) > 0

            block = block or \
                    State.RateLimit.check(b"signups_per_hour_per_system",
                                          root_tenant.cache.threshold_signups_per_hour_per_system,
                                          3600) > 0

        elif path == b'/api/report':
            if not self.request.client_using_tor:
                block = State.RateLimit.check(b"reports_csp_per_minute_per_ip:" + client_ip,
                                              CSP_REPORTS_PER_MINUTE_PER_IP,
                                              60) > 0

            block = block or \
                    State.RateLimit.check(b"reports_csp_per_minute_per_system",
                                          CSP_REPORTS_PER_MINUTE_PER_SYSTEM,
                                          60) > 0

        elif path == b'/api/recipient/rtips/search' and self.session:
            delay = State.RateLimit.check(b"searches_per_minute_per_user:" + self.session.user_id.encode(),
                                          SEARCHES_PER_MINUTE_PER_USER,
                                          60)
            refuse = delay

        elif self.session:
            user_id = self.session.user_id.encode()

            if self.session.role == 'whistleblower' and path.startswith(b'/api/whistleblower/'):
                if self.request.path == b'/api/whistleblower/submission':
                    if not self.request.client_using_tor:
                        block = State.RateLimit.check(b"reports_per_hour_per_tenant_per_ip:" + tid + b":" + client_ip,
                                                      root_tenant.cache.threshold_reports_per_hour_per_tenant_per_ip,
                                                      3600) > 0

                        block = block or \
                                State.RateLimit.check(b"reports_per_hour_per_ip:" + client_ip,
                                                      root_tenant.cache.threshold_reports_per_hour_per_ip,
                                                      3600) > 0

                    block = block or \
                            State.RateLimit.check(b"reports_per_hour_per_tenant:" + tid,
                                                  root_tenant.cache.threshold_reports_per_hour_per_tenant,
                                                  3600) > 0

                    block = block or \
                            State.RateLimit.check(b"reports_per_hour_per_system",
                                                  root_tenant.cache.threshold_reports_per_hour_per_system,
                                                  3600) > 0
                else:
                    if not self.upload_handler:
                        refuse = State.RateLimit.check(b"operations_per_second_per_report:" + user_id,
                                                       root_tenant.cache.threshold_operations_per_second_per_report,
                                                       1)

                        refuse = refuse or \
                                 State.RateLimit.check(b"operations_per_minute_per_report:" + user_id,
                                                       root_tenant.cache.threshold_operations_per_minute_per_report,
                                                       60)

                        # Beyond the threshold per hour the requests are only
                        # delayed: a whistleblower reading and answering a
                        # report for an hour exceeds it with no flood
                        delay = refuse or \
                                State.RateLimit.check(b"operations_per_hour_per_report:" + user_id,
                                                      root_tenant.cache.threshold_operations_per_hour_per_report,
                                                      3600)

        if block:
            raise errors.ForbiddenOperation()

        elif delay:
            # The delay doubles at every request beyond the threshold: once
            # it reaches the longest one the request is refused, as the
            # requests sent all together would otherwise be only queued and
            # all run within that delay, whatever the threshold. The exponent
            # is bounded not to overflow on a long row of requests.
            #
            # Only the requests beyond the thresholds of a single client (per
            # IP address, per report) are refused: the ones of a tenant and
            # of the system are exhausted by anyone, and over Tor are the
            # only ones, so that refusing beyond them would let a few requests
            # a second have the logins of every user of a tenant refused.
            # The same goes for the threshold per tenant per IP address, of
            # a login a minute, that the users of a tenant behind the same
            # address exhaust by merely logging in together. Beyond those
            # the requests are only delayed.
            timeout = min(RATE_LIMIT_MAX_DELAY, 0.2 * 2 ** min(delay, 16))
            if refuse and 0.2 * 2 ** min(refuse, 16) >= RATE_LIMIT_MAX_DELAY:
                raise errors.ForbiddenOperation()

            d = deferred_sleep(timeout)
            d.addCallback(lambda _: f(self, *args, **kwargs))
            return d

        return f(self, *args, **kwargs)

    return wrapper


def decorate_method(h, method):
    """
    The wrappers are built on the function as written, also when the method is inherited from a
    handler already decorated: every class gets a single layer of checks, made of its own settings,
    and never the checks of its parent wrapped once more in its own.
    """
    roles = getattr(h, 'check_roles')
    if isinstance(roles, str):
        roles = {roles}

    original = getattr(h, method)
    original = getattr(original, 'undecorated', original)

    f = original

    if State.settings.enable_api_cache:
        if method == 'get':
            if h.cache_resource:
                f = decorator_cache_get(f)
        elif method in ['delete', 'post', 'put']:
            if h.invalidate_cache:
                f = decorator_cache_invalidate(f)

    permission = getattr(h, 'require_permission', None)
    if isinstance(permission, dict):
        permission = permission.get(method)

    f = decorator_require_permission(f, permission)

    if method in ['delete', 'post', 'put']:
        f = decorator_rate_limit(f)
        f = decorator_require_session_or_token(f)

    f = decorator_dpop(f)
    f = decorator_authentication(f, roles)

    f.undecorated = original

    setattr(h, method, f)
