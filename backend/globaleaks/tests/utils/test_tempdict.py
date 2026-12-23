from globaleaks.tests import helpers
from globaleaks.utils.tempdict import TempDict


class TestObject:
    callbacks_count = 0

    def __init__(self, obj_id):
        self.id = obj_id

    def expireCallback(self):
        TestObject.callbacks_count += 1


class TestTempDict(helpers.TestGL):
    def test_timeout(self):
        timeout = 1337

        xxx = TempDict(timeout=timeout)

        for x in range(1, timeout + 1):
            xxx[x] = TestObject(x)
            self.assertEqual(len(xxx), x)
            self.test_reactor.advance(1)

        for x in range(1, timeout + 1):
            self.assertEqual(len(xxx), timeout - x)
            self.test_reactor.advance(1)

        self.assertEqual(len(xxx), 0)

        self.assertEqual(TestObject.callbacks_count, timeout)

    def test_a_value_replaced_does_not_remove_the_new_one(self):
        class Value:
            def __init__(self, obj_id):
                self.id = obj_id

        xxx = TempDict(timeout=100)

        xxx['key'] = Value(1)
        self.test_reactor.advance(60)
        xxx['key'] = Value(2)

        self.test_reactor.advance(60)
        self.assertEqual(xxx['key'].id, 2)

        self.test_reactor.advance(40)
        self.assertNotIn('key', xxx)

    def test_the_timer_of_a_value_removes_only_that_value(self):
        # A thread replacing a value leaves the cancellation of its timer to
        # the reactor: the timer may fire before it
        class Value:
            pass

        xxx = TempDict(timeout=100)
        xxx['key'] = Value()
        new = Value()
        dict.__setitem__(xxx, 'key', new)

        self.test_reactor.advance(100)
        self.assertIs(dict.get(xxx, 'key'), new)

    def test_max_size(self):
        max_size = 10

        xxx = TempDict(timeout=1337, max_size=max_size)

        # A bare value (no expireCallback) keeps eviction from touching the
        # shared TestObject counter; timer cancellation is asserted via the
        # reactor below instead.
        class Value:
            pass

        # Insert well beyond the cap; the store must never exceed max_size.
        for x in range(1, 3 * max_size + 1):
            xxx[x] = Value()
            self.assertLessEqual(len(xxx), max_size)

        self.assertEqual(len(xxx), max_size)

        # The most recent max_size entries are retained; the oldest are evicted.
        self.assertEqual(sorted(xxx.keys()),
                         list(range(2 * max_size + 1, 3 * max_size + 1)))

        # Evicted entries' expiration timers are cancelled rather than leaked:
        # the reactor holds exactly one pending delayed call per live entry.
        self.assertEqual(len(self.test_reactor.getDelayedCalls()), max_size)


class TestTempDictFromThreads(helpers.TestGL):
    def test_timers_are_handled_by_the_reactor(self):
        # The timers are delayed calls of the reactor, that are to be handled
        # only from its thread, also for the entries set and removed by another one
        import threading

        from twisted.internet import reactor, threads
        from twisted.internet.defer import Deferred

        threads_seen = []

        class Reactor:
            running = True

            def callFromThread(self, f, *args):
                return reactor.callFromThread(f, *args)

            def callLater(self, delay, f, *args):
                call = reactor.callLater(delay, f, *args)
                threads_seen.append(('set', threading.current_thread()))
                cancel = call.cancel
                call.cancel = lambda: (threads_seen.append(('cancel', threading.current_thread())), cancel())[1]
                return call

        class Value:
            pass

        xxx = TempDict(timeout=1337)
        self.patch(xxx, 'reactor', Reactor())

        def in_thread():
            xxx[1] = Value()
            xxx[2] = Value()
            del xxx[1]

        def check(_):
            # Once the reactor has run what the thread asked
            d = Deferred()
            reactor.callLater(0, d.callback, None)

            def verify(_):
                self.assertEqual(list(xxx), [2])
                del xxx[2]
                # The first entry is removed before the reactor sets its timer
                self.assertEqual(threads_seen, [('set', threading.current_thread()),
                                                ('cancel', threading.current_thread())])

            return d.addCallback(verify)

        return threads.deferToThread(in_thread).addCallback(check)
