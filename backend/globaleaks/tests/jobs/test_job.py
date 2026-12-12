from twisted.internet import defer

from globaleaks.jobs import job as job_module
from globaleaks.jobs.job import JobsMonitor, LoopingJob

from globaleaks.tests import helpers


class LoopingJobX(LoopingJob):
    interval = 2
    operation_called = 0

    def run(self):
        self.operation_called += 1


class TestLoopingJob(helpers.TestGL):
    def test_base_scheduler(self):
        """
        This function asseses the functionalities of a scheduler in calling
        the run() function periodically.
        """
        job = LoopingJobX()

        self.assertEqual(job.operation_called, 0)

        self.test_reactor.advance(1)

        self.assertEqual(job.operation_called, 1)

        self.test_reactor.advance(1)

        self.assertEqual(job.operation_called, 1)

        for i in range(2, 10):
            self.test_reactor.advance(2)
            self.assertEqual(job.operation_called, i)

        return job.stop()


class FakeTime:
    now = 1000000

    @classmethod
    def time(cls):
        return cls.now


class WorkingJob(LoopingJob):
    monitor_interval = 60

    def get_delay(self):
        # the job is run by the tests
        return 10 ** 9

    @defer.inlineCallbacks
    def operation(self):
        self.working = defer.Deferred()
        yield self.working
        yield self.sleep(3600)


class PausingJob(LoopingJob):
    monitor_interval = 60
    pause = 4 * 3600

    def get_delay(self):
        # the job is run by the tests
        return 10 ** 9

    @defer.inlineCallbacks
    def operation(self):
        yield self.sleep(self.pause)

        self.blocked = defer.Deferred()
        yield self.blocked


class TestJobsMonitor(helpers.TestGL):
    def setUp(self):
        self.patch(job_module, 'time', FakeTime)
        self.patch(FakeTime, 'now', FakeTime.now)

        self.errors = []
        self.patch(type(helpers.State), 'schedule_exception_email',
                   lambda state, tid, error: self.errors.append(error))

        return helpers.TestGL.setUp(self)

    def elapse(self, seconds):
        FakeTime.now += seconds
        self.test_reactor.advance(seconds)

    def test_the_pause_of_a_job_is_not_reported(self):
        """
        The time taken by a job, counted from the end of its pause, is
        compared with its limit in the same unit: compared in milliseconds
        with a limit in seconds it was always negative, and no job was ever
        reported
        """
        job = PausingJob()
        job.run()

        monitor = JobsMonitor([job])

        self.elapse(job.pause - 1)
        monitor.operation()
        self.assertEqual(self.errors, [])

        # the time is counted from the end of the pause, that is reached on
        # its own step: the clock moves before the reactor fires the pause
        self.elapse(1)
        self.elapse(job.monitor_interval - 1)
        monitor.operation()
        self.assertEqual(self.errors, [])

        self.elapse(2)
        monitor.operation()
        self.assertEqual(self.errors, ['Job PausingJob is taking more than 1 minutes to execute\n'])

        job.blocked.callback(None)
        self.assertIsNone(job.active)


class TestJobStop(helpers.TestGL):
    def test_stop_interrupts_the_pause_of_a_job(self):
        """
        The stop of a job waits for the run in course, and a run that is
        pausing for hours kept the shutdown waiting for as long
        """
        errors = []
        self.patch(PausingJob, 'on_error', lambda job, e: errors.append(e))

        job = PausingJob()
        job.run()
        self.assertIsNotNone(job.active)

        stopped = job.stop()

        self.assertTrue(stopped.called)
        self.assertIsNone(job.active)
        self.assertIsNone(job.sleeping)
        self.assertFalse(hasattr(job, 'blocked'))
        self.assertEqual(errors, [])

        # nothing is left behind to fire at the end of the pause
        self.assertEqual([c for c in self.test_reactor.getDelayedCalls() if c.getTime() == PausingJob.pause], [])

    def test_stop_ends_a_working_job_at_its_next_pause(self):
        errors = []
        self.patch(WorkingJob, 'on_error', lambda job, e: errors.append(e))

        job = WorkingJob()
        job.run()

        stopped = job.stop()
        self.assertFalse(stopped.called)

        job.working.callback(None)

        self.assertTrue(stopped.called)
        self.assertIsNone(job.sleeping)
        self.assertEqual(errors, [])
