import os

from datetime import timedelta
from unittest.mock import MagicMock, patch

from twisted.internet.defer import inlineCallbacks, succeed

from globaleaks import models
from globaleaks.handlers.whistleblower.submission import db_assign_submission_progressive
from globaleaks.jobs.delivery import Delivery, save_antivirus_status, write_plaintext_file
from globaleaks.jobs.notification import MailGenerator, Notification
from globaleaks.utils.crypto import GCE
from globaleaks.models.config import db_set_config_variable
from globaleaks.orm import transact, tw
from globaleaks.settings import Settings
from globaleaks.tests import helpers
from globaleaks.utils.utility import datetime_never, datetime_now, datetime_null

import globaleaks.jobs.notification as notif_mod
from globaleaks.db import refresh_tenant_cache
from globaleaks.handlers.admin import tenant
from globaleaks.jobs import notification as notification_job
import shutil
import tempfile
import json
from twisted.trial import unittest
from globaleaks.jobs.antivirus_decryptor import update_verification_status
from globaleaks.utils.securetempfile import SecureTemporaryFile
from types import SimpleNamespace

THRESHOLD_TO_EXPECTED_EMAILS = {28: 5, 14: 4, 7: 3, 3: 2, 1: 1}
THRESHOLDS = list(THRESHOLD_TO_EXPECTED_EMAILS.keys())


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


@transact
def get_mail_routing_flags(session):
    return [m.secondary_smtp for m in session.query(models.Mail)]


class TestSecondarySMTPRouting(helpers.TestGLWithPopulatedDB):
    @inlineCallbacks
    def generate_submission_mails(self):
        # The routing is asserted on the notifications a submission produces, so
        # the expiration alert is switched off: the reports of the populated
        # database fall inside its horizon and would add emails of a type the
        # tests do not select, making the assertions depend on the configured
        # threshold rather than on the routing.
        self.state.tenants[1].cache.notification.tip_expiration_threshold = 0

        yield self.perform_full_submission_actions()
        yield Delivery().run()

        notification = Notification()
        self.patch(Notification, 'sleep', lambda *_: succeed(None))
        yield notification.generate_emails()


class TestDelivery(helpers.TestGLWithPopulatedDB):
    @transact
    def count_files_to_deliver(self, session):
        return session.query(models.InternalFile).filter(models.InternalFile.new.is_(True)).count()

    @inlineCallbacks
    def test_a_file_whose_writing_fails_is_delivered_at_the_following_run(self):
        """
        A file is marked as delivered only once written: marked before, a
        failed writing lost the file for good, leaving on the disk what was
        written of it
        """
        from globaleaks.jobs import delivery

        # The uploads left by the tests that precede are not of this test
        others = len(self.state.TempUploadFiles)

        yield self.perform_full_submission_actions()

        def failing_write(key, sf, dest_path):
            with sf.open('r') as f, open(dest_path, 'wb') as partial:
                partial.write(f.read(1))

            raise OSError('No space left on device')

        with patch.object(delivery, 'write_encrypted_file', failing_write):
            yield Delivery().run()

        self.assertEqual(os.listdir(Settings.attachments_path), [])
        self.assertEqual((yield self.count_files_to_deliver()), 4)
        yield self.test_model_count(models.WhistleblowerFile, 0)
        self.assertEqual(len(self.state.TempUploadFiles), others + 4)

        yield Delivery().run()

        self.assertEqual(len(os.listdir(Settings.attachments_path)), 4)
        self.assertEqual((yield self.count_files_to_deliver()), 0)
        yield self.test_model_count(models.WhistleblowerFile, 8)
        self.assertEqual(len(self.state.TempUploadFiles), others)

    def use_clock(self):
        """
        Let the time of the retries of the delivery be the one moved by the test
        """
        from globaleaks.jobs import delivery

        self.now = 0
        self.patch(delivery, 'time', SimpleNamespace(monotonic=lambda: self.now))

    @inlineCallbacks
    def test_a_file_whose_writing_keeps_failing_is_written_less_and_less_often_and_given_up(self):
        """
        A file that cannot be written was written again, whole, at every
        run and without an end, keeping its upload from expiring
        """
        from globaleaks.jobs import delivery

        self.use_clock()
        others = len(self.state.TempUploadFiles)

        yield self.perform_full_submission_actions()

        attempts = []

        def failing_write(key, sf, dest_path):
            attempts.append(dest_path)
            raise OSError('Read-only file system')

        self.patch(delivery, 'write_encrypted_file', failing_write)

        job = Delivery()

        for i in range(1, delivery.MAX_ATTEMPTS):
            yield job.run()
            self.assertEqual(len(attempts), 4 * i)
            self.assertEqual(len(self.state.TempUploadFiles), others + 4)

            # the following attempt waits, each time the double
            self.now += min(delivery.MAX_RETRY_DELAY, delivery.RETRY_DELAY * 2 ** (i - 1)) - 1
            yield job.run()
            self.assertEqual(len(attempts), 4 * i)
            self.now += 1

        # the last attempt: the files are given up
        yield job.run()
        self.assertEqual(len(attempts), 4 * delivery.MAX_ATTEMPTS)
        self.assertEqual(os.listdir(Settings.attachments_path), [])
        self.assertEqual((yield self.count_files_to_deliver()), 0)
        self.assertEqual(len(self.state.TempUploadFiles), others)

        self.now += delivery.MAX_RETRY_DELAY
        yield job.run()
        self.assertEqual(len(attempts), 4 * delivery.MAX_ATTEMPTS)

    @inlineCallbacks
    def test_a_file_written_but_not_marked_as_delivered_is_written_less_and_less_often_and_given_up(self):
        """
        A file written whose marking as delivered failed (e.g. a database
        that cannot be written) was written again, whole, at every run and
        without an end, keeping its upload from expiring
        """
        from globaleaks.jobs import delivery

        self.use_clock()
        others = len(self.state.TempUploadFiles)

        yield self.perform_full_submission_actions()

        attempts = []
        write_encrypted_file = delivery.write_encrypted_file

        def counting_write(key, sf, dest_path):
            attempts.append(dest_path)
            return write_encrypted_file(key, sf, dest_path)

        def failing_delivery(ifile_id):
            raise Exception('database is locked')

        self.patch(delivery, 'write_encrypted_file', counting_write)
        failing = patch.object(delivery, 'file_delivery', failing_delivery)
        failing.start()
        self.addCleanup(failing.stop)

        job = Delivery()

        yield job.run()
        self.assertEqual(len(attempts), 4)

        # the following attempt waits
        self.now += delivery.RETRY_DELAY - 1
        yield job.run()
        self.assertEqual(len(attempts), 4)

        for _ in range(delivery.MAX_ATTEMPTS - 1):
            self.now += delivery.MAX_RETRY_DELAY
            yield job.run()

        # the files are given up: their uploads are no longer kept from
        # expiring and they are no longer written, only marked once possible
        self.assertEqual(len(attempts), 4 * delivery.MAX_ATTEMPTS)
        self.assertEqual(len(self.state.TempUploadFiles), others)
        self.assertEqual((yield self.count_files_to_deliver()), 4)

        failing.stop()

        self.now += delivery.MAX_RETRY_DELAY
        yield job.run()
        self.assertEqual(len(attempts), 4 * delivery.MAX_ATTEMPTS)
        self.assertEqual(len(os.listdir(Settings.attachments_path)), 4)
        self.assertEqual((yield self.count_files_to_deliver()), 0)
        yield self.test_model_count(models.WhistleblowerFile, 8)
        self.assertEqual(job.failures, {})

    @transact
    def delete_the_reports(self, session):
        from globaleaks.handlers.recipient.rtip import db_delete_itip

        for itip_id, in session.query(models.InternalTip.id):
            db_delete_itip(session, itip_id)

    @inlineCallbacks
    def test_the_failures_of_the_files_no_longer_to_be_delivered_are_forgotten(self):
        """
        The failures of a file that is deleted while waiting for its
        following attempt (e.g. with its report) were kept for good
        """
        from globaleaks.jobs import delivery

        yield self.perform_full_submission_actions()

        def failing_write(key, sf, dest_path):
            raise OSError('Read-only file system')

        self.patch(delivery, 'write_encrypted_file', failing_write)

        job = Delivery()

        yield job.run()
        self.assertEqual(len(job.failures), 4)

        yield self.delete_the_reports()

        yield job.run()
        self.assertEqual(job.failures, {})

    @inlineCallbacks
    def test_a_file_whose_upload_is_removed_from_the_disk_is_not_delivered_empty(self):
        """
        An upload removed from the disk (see Cleaning) was created again
        empty by its reading, and delivered as a file of no content
        """
        yield self.perform_full_submission_actions()

        for sf in self.state.TempUploadFiles.values():
            if os.path.exists(sf.filepath):
                os.unlink(sf.filepath)

        yield Delivery().run()

        self.assertEqual(os.listdir(Settings.attachments_path), [])
        self.assertEqual(os.listdir(Settings.tmp_path), [])
        self.assertEqual((yield self.count_files_to_deliver()), 0)

    def test_a_file_is_written_from_its_beginning_under_its_name_only_once_complete(self):
        from globaleaks.jobs import delivery
        from globaleaks.utils.securetempfile import SecureTemporaryFile

        sf = SecureTemporaryFile(Settings.tmp_path)
        with sf.open('w') as f:
            f.write(b'content')

        # a previous writing has stopped after reading part of the file
        with sf.open('r') as f:
            f.read(3)

        dest_path = os.path.join(Settings.attachments_path, 'file')

        # On the disk with its name before the file is marked as delivered:
        # the file before it is renamed, the directory after
        synced = []
        fsync = delivery.fsync
        self.patch(delivery, 'fsync', lambda path: synced.append((path, os.listdir(Settings.attachments_path))) or fsync(path))

        delivery.write_file(None, sf, dest_path)

        self.assertEqual(synced, [(dest_path + '.tmp', ['file.tmp']), (Settings.attachments_path, ['file'])])

        self.assertEqual(os.listdir(Settings.attachments_path), ['file'])
        with open(dest_path, 'rb') as f:
            self.assertEqual(f.read(), b'content')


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
        self.patch(Notification, 'sleep', lambda *_: succeed(None))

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

        yield self.test_model_count(models.Mail, 0)


class TestAntivirusDeliveryToggle(helpers.TestGLWithPopulatedDB):
    @transact
    def set_antivirus_enabled(self, session, enabled):
        db_set_config_variable(session, 1, 'antivirus_enabled', enabled)

    @transact
    def get_first_internal_file_id(self, session):
        return session.query(models.InternalFile.id).order_by(models.InternalFile.creation_date).first()[0]

    @transact
    def get_internal_file_states(self, session):
        return [(ifile.state, ifile.verification_date) for ifile in session.query(models.InternalFile).all()]

    @transact
    def get_internal_file_state(self, session, file_id):
        ifile = session.query(models.InternalFile).filter_by(id=file_id).one()
        return ifile.state, ifile.verification_date


class TestScanBeforeDelivery(unittest.TestCase):
    """
    A file is scanned before it is delivered: the scanner reads it a chunk at a time,
    and the writers then read it whole from the start.
    """
    def setUp(self):
        self.patch(Notification, 'sleep', lambda *_: succeed(None))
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


class TestPeriodicExpirationReminders(helpers.TestGLWithPopulatedDB):
    @transact
    def create_expiring_tip(self, session, tid, context_id, user_ids, days_until_exp):
        itip = models.InternalTip()
        itip.context_id = context_id
        itip.tid = tid
        itip.progressive = db_assign_submission_progressive(session, tid)
        itip.status = 'opened'
        itip.expiration_date = datetime_now() + timedelta(days=days_until_exp)
        itip.creation_date = datetime_now()
        itip.update_date = datetime_now()
        itip.last_access = datetime_now()

        itip.receipt_hash = GCE.generate_receipt()
        itip.crypto_prv_key = "test_prv_key"
        itip.crypto_pub_key = "test_pub_key"
        itip.crypto_tip_pub_key = "test_tip_pub_key"
        itip.crypto_tip_prv_key = "test_tip_prv_key"
        itip.deprecated_crypto_files_pub_key = "test_files_pub_key"

        session.add(itip)
        session.flush()

        user_ids = [user_ids[0]]
        for user_id in user_ids:
            rtip = models.ReceiverTip()
            rtip.internaltip_id = itip.id
            rtip.receiver_id = user_id
            session.add(rtip)
            session.flush()

        return itip.id

    @inlineCallbacks
    def run_simulation(
        self,
        downtime_hours=None,
        downtime_start_hour=0,
        downtime_every_x_days=1,
        days=90
    ):
        """
        Simulate notifications with optional periodic daily downtime period.
        """
        notif = Notification()
        self.patch(Notification, 'sleep', lambda *_: succeed(None))
        MailGenerator.simulate_mode = True
        MailGenerator.reset_stats()

        orig_datetime_now = notif_mod.datetime_now
        baseline = datetime_now()

        downtime_hours = downtime_hours or 3
        downtime_start_hour = downtime_start_hour or 0
        downtime_every_x_days = downtime_every_x_days or 1

        for day in range(days):
            is_downtime_day = (day % downtime_every_x_days == 0)

            if is_downtime_day and downtime_hours < 24:
                current_time = baseline + timedelta(days=day)
                notif_mod.datetime_now = lambda now=current_time: now
                yield notif.generate_emails()

        notif_mod.datetime_now = orig_datetime_now

        return MailGenerator.sent_reminders, MailGenerator.simulation_stats

    @inlineCallbacks
    def _test_threshold(self, threshold, downtime_hours=None, downtime_every_x_days=1, offset=0):
        """Core test logic parameterized by threshold and downtime"""
        context_id = self.dummy_context['id']

        # Alternate every 5 days between sending to both users and to user 1 only.
        for i in range(1, 30, 5):
            if i % 2:
                user_ids = [self.dummy_receiver_1['id'], self.dummy_receiver_2['id']]
            else:
                user_ids = [self.dummy_receiver_1['id']]

            yield self.create_expiring_tip(1, context_id, user_ids, days_until_exp=threshold + i)

        self.state.tenants[1].cache.notification.tip_expiration_threshold = threshold

        sent_reminders, simulation_stats = yield self.run_simulation(
            downtime_hours=downtime_hours,
            downtime_every_x_days=downtime_every_x_days,
            days=90
        )

        expected_count = THRESHOLD_TO_EXPECTED_EMAILS[threshold]
        expected_count -= offset

        # Per-user validation
        for uid in user_ids:
            user_data = simulation_stats['users'].get(str(uid), {})
            reminders_per_report = user_data.get('reminders_per_report', {})
            for reminders in reminders_per_report.values():
                self.assertGreaterEqual(
                    len(reminders), expected_count,
                    f"Each report should have at least {expected_count} reminders"
                )


def make_test(threshold, downtime_hours=None, downtime_every_x_days=1, offset=0):
    @inlineCallbacks
    def test(self):
        yield self._test_threshold(threshold, downtime_hours=downtime_hours, downtime_every_x_days=downtime_every_x_days, offset=offset)
    return test


# Dynamically attach test cases
for threshold in THRESHOLDS:
    # No downtime
    setattr(
        TestPeriodicExpirationReminders,
        f"test_threshold_{threshold}_no_downtime_all_emails_sent",
        make_test(threshold)
    )

    # 3-hour nightly downtime every day
    setattr(
        TestPeriodicExpirationReminders,
        f"test_threshold_{threshold}_downtime_of_3h_every_day_all_emails_sent",
        make_test(threshold, downtime_hours=3, downtime_every_x_days=1)
    )

    # 24-hour downtime every 10 days
    setattr(
        TestPeriodicExpirationReminders,
        f"test_threshold_{threshold}_downtime_of_24h_every_10days_1_emails_off",
        make_test(threshold, downtime_hours=24, downtime_every_x_days=10, offset=1)
    )

class TestAntivirusDeliveryToggle(helpers.TestGLWithPopulatedDB):
    @transact
    def set_antivirus_enabled(self, session, enabled):
        db_set_config_variable(session, 1, 'antivirus_enabled', enabled)

    @transact
    def get_first_internal_file_id(self, session):
        return session.query(models.InternalFile.id).order_by(models.InternalFile.creation_date).first()[0]

    @transact
    def get_internal_file_states(self, session):
        return [(ifile.state, ifile.verification_date) for ifile in session.query(models.InternalFile).all()]

    @transact
    def get_internal_file_state(self, session, file_id):
        ifile = session.query(models.InternalFile).filter_by(id=file_id).one()
        return ifile.state, ifile.verification_date

    @inlineCallbacks
    def test_delivery_keeps_files_pending_when_antivirus_disabled(self):
        yield self.perform_minimal_submission_actions()
        yield self.set_antivirus_enabled(False)
        yield Delivery().run()

        file_states = yield self.get_internal_file_states()
        self.assertTrue(file_states)
        for state, verification_date in file_states:
            self.assertEqual(state, 'pending')
            self.assertIsNone(verification_date)

    @inlineCallbacks
    def test_delivery_keeps_files_pending_on_scan_error(self):
        yield self.perform_minimal_submission_actions()
        yield self.set_antivirus_enabled(True)

        with patch('globaleaks.jobs.delivery.FileAnalysis.scan_file', return_value=succeed('error')):
            yield Delivery().run()

        file_states = yield self.get_internal_file_states()
        self.assertTrue(file_states)
        for state, verification_date in file_states:
            self.assertEqual(state, 'pending')
            self.assertIsNone(verification_date)

    @inlineCallbacks
    def test_delivery_discards_inflight_scan_result_after_antivirus_is_disabled(self):
        yield self.perform_minimal_submission_actions()
        yield self.set_antivirus_enabled(True)
        file_id = yield self.get_first_internal_file_id()

        yield self.set_antivirus_enabled(False)
        yield save_antivirus_status(file_id, 'safe', 'internal')

        state, verification_date = yield self.get_internal_file_state(file_id)
        self.assertEqual(state, 'pending')
        self.assertIsNone(verification_date)

    @inlineCallbacks
    def test_decryptor_discards_inflight_scan_result_after_antivirus_is_disabled(self):
        yield self.perform_minimal_submission_actions()
        yield self.set_antivirus_enabled(True)
        file_id = yield self.get_first_internal_file_id()

        yield self.set_antivirus_enabled(False)
        yield update_verification_status(file_id, 'safe')

        state, verification_date = yield self.get_internal_file_state(file_id)
        self.assertEqual(state, 'pending')
        self.assertIsNone(verification_date)

class TestScanBeforeDelivery(unittest.TestCase):
    """
    A file is scanned before it is delivered: the scanner reads it a chunk at a time,
    and the writers then read it whole from the start.
    """
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)

    @inlineCallbacks
    def test_the_file_delivered_after_a_scan_is_whole(self):
        content = os.urandom(200000)
        sf = SecureTemporaryFile(self.directory)
        with sf.open('w') as f:
            f.write(content)

        scanned = []

        def scan_file(stream):
            data = stream.read(4096)
            while data:
                scanned.append(data)
                data = stream.read(4096)
            return succeed('safe')

        scanner = MagicMock()
        scanner.scan_file.side_effect = scan_file

        # The job is not constructed: its constructor would schedule it on the reactor
        with patch('globaleaks.jobs.delivery.save_antivirus_status'):
            yield Delivery.__new__(Delivery)._scan(sf, 'a-file', 'internal', scanner)

        self.assertEqual(b''.join(scanned), content)

        destination = os.path.join(self.directory, 'delivered')
        write_plaintext_file(sf, destination)
        with open(destination, 'rb') as f:
            self.assertEqual(f.read(), content)

class TestNotificationSpool(helpers.TestGLWithPopulatedDB):
    def setUp(self):
        self.patch(Notification, 'sleep', lambda *_: succeed(None))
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

        def sendmail(state, tid, address, subject, body, use_smtp2=False):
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

        def sendmail(state, tid, address, subject, body, use_smtp2=False):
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
    def test_a_mail_failing_alone_is_left_alone_for_a_while(self):
        """
        A mail failed by a server that sends the following ones fails alone
        (e.g. too large for it): the server is never paused for it, and tried
        first at every run it would be tried for ever
        """
        yield self.add_mails(1, 1, 60, 'large')
        yield self.add_mails(1, 2)
        attempts = []

        def sendmail(state, tid, address, subject, body, use_smtp2=False):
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
        t = yield tenant.create({'active': True, 'profile': 'default', 'name': 'T2', 'subdomain': 't2'})
        yield refresh_tenant_cache()
        yield self.add_mails(1, 200, 60)
        yield self.add_mails(t['id'], 1)
        attempts = self.answer(lambda n: n > notification_job.MAX_CONSECUTIVE_FAILURES)

        notification = Notification()
        yield notification.spool_emails()
        yield notification.spool_emails()

        self.assertEqual(attempts[notification_job.MAX_CONSECUTIVE_FAILURES:], [t['id']])

    @inlineCallbacks
    def test_mails_of_a_disabled_tenant_do_not_hold_the_pool(self):
        """
        The mails of a tenant that has been disabled are not sent, and are
        not fetched either: fetched, the oldest hundred of them would be all
        that every run reads, leaving the mails of every other tenant unsent
        """
        t = yield tenant.create({'active': True, 'name': 'T2', 'subdomain': 't2', 'profile': 'default'})
        yield self.add_mails(t['id'], 100, 60)
        yield tenant.update(t['id'], dict(t, active=False), 'en')
        yield refresh_tenant_cache()

        yield self.add_mails(1, 1)
        attempts = self.answer(lambda n: True)

        yield Notification().spool_emails()

        self.assertEqual(attempts, [1])
        yield self.test_model_count(models.Mail, 100)
