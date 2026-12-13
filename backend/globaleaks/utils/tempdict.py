from twisted.internet import reactor
from twisted.internet.error import AlreadyCalled, AlreadyCancelled
from twisted.python.threadable import isInIOThread


class TempDict(dict):
    reactor = reactor
    reset_timeout_on_access = True

    def __init__(self, timeout=300, max_size=0):
        self.timeout = timeout
        self.max_size = max_size
        dict.__init__(self)

    def in_reactor(self, f, *args):
        """
        Run in the thread of the reactor what sets, resets or cancels the timer of an entry

        The timers are delayed calls of the reactor, that are to be handled
        only from its thread: from another one (e.g. a transaction opening or
        revoking a session) a timer could be lost, leaving an entry that never
        expires. The thread does not wait for the reactor, that at the stop of
        the service is in turn waiting for the threads of the transactions.
        A reactor that is not running, or a clock in place of it, has no other
        thread to be reached from.
        """
        if not getattr(self.reactor, 'running', False) or isInIOThread():
            f(*args)
        else:
            self.reactor.callFromThread(f, *args)

    def set_timer(self, key, value, replaced):
        self.cancel_timer(replaced)

        # The entry may have been removed, or replaced, meanwhile
        if dict.get(self, key) is value and value.expireCall is None:
            value.expireCall = self.reactor.callLater(self.timeout, self.expire, key, value)

    def expire(self, key, value):
        # The timer removes its own value only: the value may have been
        # replaced by a thread whose cancellation of the timer is still to run
        if dict.get(self, key) is value:
            self.__delitem__(key)

    @staticmethod
    def cancel_timer(expireCall):
        if expireCall is not None:
            try:
                expireCall.cancel()
            except (AlreadyCalled, AlreadyCancelled):
                # The only exceptions DelayedCall.cancel() can raise (per Twisted docs).
                pass

    def reset_timer(self, value):
        if value.expireCall is not None:
            try:
                value.expireCall.reset(self.timeout)
            except (AlreadyCalled, AlreadyCancelled):
                # Same as DelayedCall.cancel(): these are the only documented raises.
                pass

    def __setitem__(self, key, value):
        # When a maximum size is configured, evict the oldest entry before
        # inserting a new one so that neither the store nor the reactor's
        # delayed-call queue can grow without bound. Eviction is routed through
        # __delitem__ so the evicted entry's expiration timer is cancelled
        # rather than leaked. dict preserves insertion order, so the first key
        # returned by the iterator is the oldest.
        if self.max_size and key not in self and len(self) >= self.max_size:
            self.__delitem__(next(iter(self)))

        # The timer of a value stored again, or of the value it replaces, is
        # replaced: left running it would remove the new value before its time
        previous = dict.get(self, key)
        if previous is not None and previous is not value:
            expireCall, previous.expireCall = previous.expireCall, None
            self.in_reactor(self.cancel_timer, expireCall)

        replaced = getattr(value, 'expireCall', None)
        value.expireCall = None

        dict.__setitem__(self, key, value)

        self.in_reactor(self.set_timer, key, value, replaced)

    def __delitem__(self, key):
        value = self.pop(key, None)

        if value:
            expireCall, value.expireCall = value.expireCall, None
            self.in_reactor(self.cancel_timer, expireCall)

            if hasattr(value, 'expireCallback') and value.expireCallback:
                value.expireCallback()

    def reset_timeout(self, value):
        if value:
            self.in_reactor(self.reset_timer, value)

    def get(self, key):
        value = dict.get(self, key)

        if self.reset_timeout_on_access:
            self.reset_timeout(value)

        return value
