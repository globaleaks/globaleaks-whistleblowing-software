from datetime import timedelta
from types import SimpleNamespace
from twisted.internet.defer import inlineCallbacks, succeed

from globaleaks import models
from globaleaks.db import refresh_tenant_cache
from globaleaks.handlers.admin import tenant
from globaleaks.jobs import notification as notification_job
from globaleaks.jobs.delivery import Delivery
from globaleaks.jobs.notification import Notification
from globaleaks.models.config import db_set_config_variable
from globaleaks.orm import transact, tw
from globaleaks.tests import helpers
from globaleaks.utils.utility import datetime_never, datetime_now, datetime_null

@transact
def simulate_unread_tips(session):
    # Simulate that 8 days has passed recipients have not accessed reports
    for user in session.query(models.User):
        user.reminder_date = datetime_null()

    for rtip in session.query(models.ReceiverTip):
        rtip.last_access = datetime_null()

    for itip in session.query(models.InternalTip):
        itip.update_date = datetime_now() - timedelta(8)


@transact
def enable_reminders(session):
    for itip in session.query(models.InternalTip):
        itip.reminder_date = datetime_now() - timedelta(1)

@transact
def disable_reminders(session):
    for itip in session.query(models.InternalTip):
        itip.reminder_date = datetime_never()


class TestNotification(helpers.TestGLWithPopulatedDB):
    @inlineCallbacks
    def test_notification(self):
        yield self.test_model_count(models.User, 9)

        yield self.test_model_count(models.InternalTip, 0)
        yield self.test_model_count(models.ReceiverTip, 0)
        yield self.test_model_count(models.InternalFile, 0)
        yield self.test_model_count(models.ReceiverFile, 0)
        yield self.test_model_count(models.Comment, 0)
        yield self.test_model_count(models.Mail, 0)

        yield self.perform_full_submission_actions()

        yield self.test_model_count(models.InternalTip, 2)
        yield self.test_model_count(models.ReceiverTip, 4)
        yield self.test_model_count(models.InternalFile, 4)
        yield self.test_model_count(models.WhistleblowerFile, 0)
        yield self.test_model_count(models.ReceiverFile, 0)
        yield self.test_model_count(models.Comment, 4)
        yield self.test_model_count(models.Mail, 0)

        yield Delivery().run()

        yield self.test_model_count(models.InternalTip, 2)
        yield self.test_model_count(models.ReceiverTip, 4)
        yield self.test_model_count(models.InternalFile, 4)
        yield self.test_model_count(models.WhistleblowerFile, 8)
        yield self.test_model_count(models.ReceiverFile, 0)
        yield self.test_model_count(models.Comment, 4)
        yield self.test_model_count(models.Mail, 0)

        notification = Notification()
        notification.skip_sleep = True

        yield notification.generate_emails()

        yield self.test_model_count(models.Mail, 4)

        yield notification.spool_emails()

        yield self.test_model_count(models.Mail, 0)

        yield simulate_unread_tips()

        # Disable the unread reminder and ensure no unread reminders are sent
        tw(db_set_config_variable, 1, 'timestamp_daily_notifications', 0)
        save_var = self.state.tenants[1].cache.unread_reminder_time
        self.state.tenants[1].cache.unread_reminder_time = 0
        yield notification.generate_emails()
        yield self.test_model_count(models.Mail, 0)

        # Re-enable the unread reminder and ensure unread reminders are sent
        tw(db_set_config_variable, 1, 'timestamp_daily_notifications', 0)
        self.state.tenants[1].cache.unread_reminder_time = save_var
        yield notification.generate_emails()
        yield self.test_model_count(models.Mail, 2)

        yield notification.spool_emails()

        tw(db_set_config_variable, 1, 'timestamp_daily_notifications', 0)
        yield enable_reminders()
        yield notification.generate_emails()
        yield self.test_model_count(models.Mail, 2)
        yield notification.spool_emails()
        yield disable_reminders()

        tw(db_set_config_variable, 1, 'timestamp_daily_notifications', 0)
        yield notification.generate_emails()
        yield self.test_model_count(models.Mail, 0)

        yield self.set_itips_expiration_as_near_to_expire()

        # Disable the expiration reminders and ensure expiration reminders are not sent
        tw(db_set_config_variable, 1, 'timestamp_daily_notifications', 0)
        save_var = self.state.tenants[1].cache.notification.tip_expiration_threshold
        self.state.tenants[1].cache.notification.tip_expiration_threshold = 0
        yield notification.generate_emails()
        yield self.test_model_count(models.Mail, 0)

        # Re-enable the expiration reminders and ensure expiration reminders are sent
        tw(db_set_config_variable, 1, 'timestamp_daily_notifications', 0)
        self.state.tenants[1].cache.notification.tip_expiration_threshold = save_var
        yield notification.generate_emails()
        yield self.test_model_count(models.Mail, 2)

        yield notification.spool_emails()

        yield self.test_model_count(models.Mail, 0)


class TestNotificationSpool(helpers.TestGLWithPopulatedDB):
    def setUp(self):
        self.patch(notification_job, 'deferred_sleep', lambda _: succeed(None))
        self.patch(notification_job, 'time', SimpleNamespace(monotonic=lambda: self.now))
        self.now = 0
        return helpers.TestGLWithPopulatedDB.setUp(self)

    @transact
    def add_mails(self, session, tid, count, age=0, name='user'):
        for i in range(count):
            mail = models.Mail({'tid': tid, 'address': '%s%d@example.org' % (name, i), 'subject': 'subject', 'body': 'body'})
            mail.creation_date = datetime_now() - timedelta(minutes=age)
            session.add(mail)

    def answer(self, results):
        """
        Let sendmail answer with the results given, in turn, recording the tenants of the mails tried
        """
        attempts = []

        def sendmail(state, tid, address, subject, body):
            attempts.append(tid)
            return succeed(results(len(attempts)))

        self.patch(type(self.state), 'sendmail', sendmail)

        return attempts

    @inlineCallbacks
    def test_failing_server_does_not_hold_the_pool(self):
        """
        A server failing mails in a row is left alone for a while; the mails
        it has failed are tried again after the others, just after the pause:
        tried first, two mails failing alone (e.g. for a mailbox full) made
        the server be paused at every run, and no other mail was ever sent
        """
        yield self.add_mails(1, 2, 60, 'full')
        yield self.add_mails(1, 2)
        sent = []

        tried = []

        def sendmail(state, tid, address, subject, body):
            tried.append(address)
            if address in failing:
                return succeed(False)

            sent.append(address)
            return succeed(True)

        failing = ['full0@example.org', 'full1@example.org']
        self.patch(type(self.state), 'sendmail', sendmail)

        notification = Notification()
        yield notification.spool_emails()
        self.assertEqual(sent, [])

        yield notification.spool_emails()
        self.assertEqual(sent, [])

        self.now += notification_job.SERVER_RETRY_DELAY
        yield notification.spool_emails()
        self.assertEqual(sorted(sent), ['user0@example.org', 'user1@example.org'])

        # The server having sent the others, they fail alone: they are not
        # tried first again just after their pause, making it be paused again
        attempts = len(tried)
        self.now += notification_job.SERVER_RETRY_DELAY
        yield notification.spool_emails()
        self.assertEqual(len(tried), attempts)

        failing.clear()
        self.now += notification_job.MAIL_RETRY_DELAY
        yield notification.spool_emails()
        yield self.test_model_count(models.Mail, 0)

    @inlineCallbacks
    def test_failing_server_is_paused_also_when_it_fails_a_mail_a_run(self):
        """
        The failures of a server are counted across the runs: a mail alone in
        the pool would otherwise be tried at every run while the server fails
        """
        yield self.add_mails(1, 1)
        attempts = self.answer(lambda n: False)

        notification = Notification()
        for _ in range(5):
            yield notification.spool_emails()

        self.assertEqual(len(attempts), notification_job.MAX_CONSECUTIVE_FAILURES)

    @inlineCallbacks
    def test_the_mails_of_a_pause_not_yet_resolved_are_kept(self):
        """
        The server paused again before sending any mail keeps the mails that
        made it be paused the first time, tried again with the others
        """
        failing = notification_job.MAX_CONSECUTIVE_FAILURES
        yield self.add_mails(1, failing, 60, 'first')
        self.answer(lambda n: False)

        notification = Notification()
        yield notification.spool_emails()
        self.assertEqual(len(notification.pausing_mails[1]), failing)

        self.now += notification_job.SERVER_RETRY_DELAY
        yield self.add_mails(1, failing, 60, 'second')
        yield notification.spool_emails()

        self.assertEqual(len(notification.pausing_mails[1]), 2 * failing)

    @inlineCallbacks
    def test_a_mail_failing_alone_is_left_alone_for_a_while(self):
        """
        A mail failed by a server that sends the following ones fails alone
        (e.g. too large for it): the server is never paused for it, and tried
        first at every run it would be tried for ever
        """
        yield self.add_mails(1, 1, 60, 'large')
        yield self.add_mails(1, 2)
        attempts = []

        def sendmail(state, tid, address, subject, body):
            attempts.append(address)
            return succeed(address != 'large0@example.org')

        self.patch(type(self.state), 'sendmail', sendmail)

        notification = Notification()
        for _ in range(3):
            yield notification.spool_emails()
            self.now += notification.interval

        self.assertEqual(attempts.count('large0@example.org'), 1)

        self.now += notification_job.SERVER_RETRY_DELAY
        yield notification.spool_emails()
        self.assertEqual(attempts.count('large0@example.org'), 2)

    @inlineCallbacks
    def test_refused_mails_do_not_pause_the_server(self):
        """
        A mail refused by the server (e.g. for its recipient) is not a
        failure of the server, and it is tried again only after a while
        """
        yield self.add_mails(1, 4)
        attempts = self.answer(lambda n: None if n <= 3 else True)

        notification = Notification()
        yield notification.spool_emails()
        self.assertEqual(len(attempts), 4)
        yield self.test_model_count(models.Mail, 3)

        yield notification.spool_emails()
        self.assertEqual(len(attempts), 4)

        self.answer(lambda n: True)
        self.now += notification_job.MAIL_RETRY_DELAY
        yield notification.spool_emails()
        yield self.test_model_count(models.Mail, 0)

    @inlineCallbacks
    def test_a_failing_server_does_not_hold_the_mails_of_the_other_servers(self):
        """
        The oldest mails, of a server that is paused, are not fetched:
        fetched, the hundred of them were all that every run read
        """
        t = yield tenant.create({'active': True, 'mode': 'default', 'name': 'T2', 'subdomain': 't2'})
        yield refresh_tenant_cache()
        yield self.add_mails(1, 200, 60)
        yield self.add_mails(t['id'], 1)
        attempts = self.answer(lambda n: n > notification_job.MAX_CONSECUTIVE_FAILURES)

        notification = Notification()
        yield notification.spool_emails()
        yield notification.spool_emails()

        self.assertEqual(attempts[notification_job.MAX_CONSECUTIVE_FAILURES:], [t['id']])

    @inlineCallbacks
    def test_a_tenant_not_in_default_mode_shares_the_pause_of_the_root_server(self):
        """
        The mails of a tenant not in the default mode are sent by the SMTP
        server of the root tenant (see State.sendmail): paused with it
        """
        t = yield tenant.create({'active': True, 'mode': 'whistleblowing.it', 'name': 'T2', 'subdomain': 't2'})
        yield refresh_tenant_cache()
        yield self.add_mails(1, notification_job.MAX_CONSECUTIVE_FAILURES, 60)
        yield self.add_mails(t['id'], 1)
        attempts = self.answer(lambda n: False)

        yield Notification().spool_emails()
        self.assertEqual(attempts, [1] * notification_job.MAX_CONSECUTIVE_FAILURES)

    @inlineCallbacks
    def test_mails_of_a_disabled_tenant_do_not_hold_the_pool(self):
        """
        The mails of a tenant that has been disabled are not sent, and are
        not fetched either: fetched, the oldest hundred of them would be all
        that every run reads, leaving the mails of every other tenant unsent
        """
        t = yield tenant.create({'active': True, 'mode': 'default', 'name': 'T2', 'subdomain': 't2'})
        yield self.add_mails(t['id'], 100, 60)
        yield tenant.update(t['id'], dict(t, active=False))
        yield refresh_tenant_cache()

        yield self.add_mails(1, 1)
        attempts = self.answer(lambda n: True)

        yield Notification().spool_emails()

        self.assertEqual(attempts, [1])
        yield self.test_model_count(models.Mail, 100)
