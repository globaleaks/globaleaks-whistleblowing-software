import struct
import threading
import time

from globaleaks.utils.crypto import sha256
from globaleaks.utils.lrucache import LRUCache
from globaleaks.utils.utility import uuid4

# Struct format: 2 doubles (tokens, last_checked), 1 unsigned int (rate_limit_count)
TOKENSTATE_STRUCT = struct.Struct('ddI')

class TokenBucket:
    __slots__ = ('refill_interval', 'refill_rate', 'capacity')

    def __init__(self, limit: int, refill_interval: int, initial_burst: int = 20):
        self.refill_interval = refill_interval
        self.refill_rate = limit / refill_interval
        self.capacity = initial_burst

    def update(self, tokens: float, last_checked: float, rate_limit_count: int) -> bytes:
        now = time.monotonic()
        elapsed = now - last_checked
        tokens = min(self.capacity, tokens + elapsed * self.refill_rate)

        if tokens >= 1:
            tokens -= 1
            rate_limit_count = 0
        else:
            rate_limit_count += 1

        # Pack updated state into bytes
        return TOKENSTATE_STRUCT.pack(tokens, now, rate_limit_count)


class RateLimit(LRUCache):
    seed = uuid4().encode()
    enabled = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # The counters of the system, of the tenants and of the users, as
        # many as the tenants and their users, are kept apart and never
        # evicted: the ones per session and per IP address are as many as
        # the clients want, and filling the cache with them would give back
        # a full budget to an exhausted counter (e.g. of the password resets
        # sent to a user).
        self.shared = {}

        # Counted by the reactor and by the threads of the transactions (e.g.
        # the password resets): two checks at once would take a single token
        self.lock = threading.Lock()

    @staticmethod
    def is_shared(key: bytes) -> bool:
        return key.endswith(b'_per_system') or b'_per_tenant:' in key or b'_per_user:' in key

    def clear(self):
        with self.lock:
            super().clear()
            self.shared.clear()

    def check(self, key: bytes, limit: int, refill_interval: int) -> int:
        if not self.enabled:
            return 0

        with self.lock:
            return self._check(key, limit, refill_interval)

    def _check(self, key: bytes, limit: int, refill_interval: int) -> int:
        store = self.shared if self.is_shared(key) else self

        hashed_key = sha256(self.seed + key)[:16]  # 16 bytes hash key

        if hashed_key not in store:
            now = time.monotonic()
            packed = TOKENSTATE_STRUCT.pack(float(limit), now, 0)
            store[hashed_key] = packed

        packed = store[hashed_key]
        tokens, last_checked, rate_limit_count = TOKENSTATE_STRUCT.unpack(packed)

        bucket = TokenBucket(limit, refill_interval)
        new_packed = bucket.update(tokens, last_checked, rate_limit_count)
        store[hashed_key] = new_packed

        _, _, new_rate_limit_count = TOKENSTATE_STRUCT.unpack(new_packed)
        return new_rate_limit_count
