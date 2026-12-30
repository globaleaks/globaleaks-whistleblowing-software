import os
import threading

from datetime import timedelta

from twisted.internet.defer import inlineCallbacks

from globaleaks import models
from globaleaks.jobs import cleaning, delivery
from globaleaks.orm import db_log, transact
from globaleaks.settings import Settings
from globaleaks.tests import helpers
from globaleaks.utils.utility import datetime_now
from globaleaks.handlers.admin import invite
from globaleaks.sessions import Sessions
import socket


class TestCleaning(helpers.TestGLWithPopulatedDB):
    @transact
    def check0(self, session):
        self.assertEqual(len(os.listdir(Settings.attachments_path)), 0)
        self.assertEqual(len(os.listdir(Settings.tmp_path)), 0)

        self.db_test_model_count(session, models.InternalTip, 0)
        self.db_test_model_count(session, models.ReceiverTip, 0)
        self.db_test_model_count(session, models.InternalFile, 0)
        self.db_test_model_count(session, models.WhistleblowerFile, 0)
        self.db_test_model_count(session, models.Comment, 0)
        self.db_test_model_count(session, models.Mail, 0)

    @transact
    def check1(self, session):
        self.assertEqual(len(os.listdir(Settings.attachments_path)), self.population_of_submissions * self.population_of_attachments)

        self.db_test_model_count(session, models.InternalTip, self.population_of_submissions)
        self.db_test_model_count(session, models.ReceiverTip, self.population_of_recipients * self.population_of_submissions)
        self.db_test_model_count(session, models.InternalFile, self.population_of_submissions * self.population_of_attachments)
        self.db_test_model_count(session, models.WhistleblowerFile, self.population_of_submissions * self.population_of_attachments * self.population_of_recipients)
        self.db_test_model_count(session, models.Comment, 4)
        self.db_test_model_count(session, models.Mail, 0)

    @transact
    def check2(self, session):
        self.assertEqual(len(os.listdir(Settings.attachments_path)), 0)

        self.db_test_model_count(session, models.InternalTip, 0)
        self.db_test_model_count(session, models.ReceiverTip, 0)
        self.db_test_model_count(session, models.InternalFile, 0)
        self.db_test_model_count(session, models.WhistleblowerFile, 0)
        self.db_test_model_count(session, models.Comment, 0)
        self.db_test_model_count(session, models.Mail, 0)

    @inlineCallbacks
    def test_job(self):
        # verify that the system starts clean
        yield self.check0()

        yield self.perform_full_submission_actions()

        yield delivery.Delivery().run()

        # verify tip creation
        yield self.check1()

        # mark files as uploaded on timestamp 0
        for f in os.listdir(Settings.attachments_path):
            path = os.path.join(Settings.attachments_path, f)
            os.utime(path, (0, 0))

        yield cleaning.Cleaning().run()

        # verify tips survive the scheduler if they are not expired
        yield self.check1()

        yield self.set_itips_expiration_as_expired()

        yield cleaning.Cleaning().run()

        # verify cascade deletion when tips expire
        yield self.check2()

    @inlineCallbacks
    def test_the_audit_logs_older_than_five_years_are_deleted(self):
        @transact
        def add_logs(session):
            for days in (6 * 365, 1):
                db_log(session, tid=1, type='test', date=datetime_now() - timedelta(days))

        @transact
        def get_logs(session):
            return [x.date < datetime_now() - timedelta(365) for x in session.query(models.AuditLog).filter(models.AuditLog.type == 'test')]

        # Also while a report exists, that the logs pertaining it keep
        yield self.perform_minimal_submission_actions()
        yield add_logs()
        yield cleaning.Cleaning().run()

        self.assertEqual((yield get_logs()), [False])

    @inlineCallbacks
    def test_the_audit_logs_of_the_existing_reports_are_kept(self):
        yield self.perform_minimal_submission_actions()

        @transact
        def add_logs(session):
            itip_id = session.query(models.InternalTip.id).first()[0]
            for object_id in (itip_id, 'deleted'):
                db_log(session, tid=1, type='test', object_id=object_id, date=datetime_now() - timedelta(6 * 365))

            return itip_id

        @transact
        def get_logs(session):
            return [x.object_id for x in session.query(models.AuditLog).filter(models.AuditLog.type == 'test')]

        itip_id = yield add_logs()
        yield cleaning.Cleaning().run()

        self.assertEqual((yield get_logs()), [itip_id])

    @inlineCallbacks
    def test_the_files_are_deleted_and_the_database_compacted_outside_of_the_reactor(self):
        """
        The overwriting of every expired file and the compaction of the
        database take long, and run on the reactor they kept every request
        waiting
        """
        path = os.path.join(Settings.attachments_path, 'expired')
        with open(path, 'wb') as f:
            f.write(b'x')
        os.utime(path, (0, 0))

        threads = []
        srm, compact_db = cleaning.srm, cleaning.compact_db
        self.patch(cleaning, 'srm', lambda path: threads.append(('srm', threading.current_thread())) or srm(path))
        self.patch(cleaning, 'compact_db', lambda: threads.append(('compact_db', threading.current_thread())) or compact_db())

        yield cleaning.Cleaning().operation()

        self.assertFalse(os.path.exists(path))
        self.assertEqual(sorted(name for name, _ in threads), ['compact_db', 'srm'])
        self.assertNotIn(threading.main_thread(), [thread for _, thread in threads])

    @inlineCallbacks
    def test_a_file_removed_meanwhile_does_not_stop_the_cleaning(self):
        """
        Run in a thread the deletion finds the files that are removed
        after being listed (e.g. an upload that is delivered): failing on
        them it left the following files, and the database, as they were
        """
        expired = []
        for path in (Settings.files_path, Settings.attachments_path, Settings.tmp_path, Settings.ramdisk_path):
            expired.append(os.path.join(path, 'expired'))
            with open(expired[-1], 'w') as f:
                f.write('content')

            os.utime(expired[-1], (0, 0))

        listdir = os.listdir

        def listdir_with_a_file_removed_meanwhile(path):
            return ['removed'] + listdir(path)

        compacted = []

        self.patch(cleaning.os, 'listdir', listdir_with_a_file_removed_meanwhile)
        self.patch(cleaning, 'compact_db', lambda: compacted.append(True))

        yield cleaning.Cleaning().operation()

        for path in expired:
            self.assertFalse(os.path.exists(path))

        self.assertEqual(compacted, [True])

    def test_the_sockets_of_tor_are_not_deleted(self):
        """
        Tor binds its sockets in the temporary directory once at its start:
        deleted after a day, the connections through Tor failed

        The cleaning tells them by their path: files stand for the sockets,
        that could not be bound on the paths of the directory of the tests,
        longer than the ones allowed to a socket
        """
        paths = [Settings.tor_control, Settings.socks_socket, Settings.tor_control + '_1', Settings.socks_socket + '_1']
        other = os.path.join(Settings.tmp_path, 'other')

        for path in paths + [other]:
            open(path, 'w').close()
            self.addCleanup(lambda path=path: os.path.exists(path) and os.remove(path))
            os.utime(path, (0, 0))

        cleaning.Cleaning().perform_secure_deletion_of_temporary_files()

        for path in paths:
            self.assertTrue(os.path.exists(path))

        self.assertFalse(os.path.exists(other))

    @inlineCallbacks
    def test_an_invitation_lasts_a_week(self):
        session = Sessions.new(1, self.dummy_admin['id'], 1, 'admin', 'admin')

        yield invite.create_invite(1, session, {'organization_name': 'Invited Organization',
                                                'email': 'invited@example.org',
                                                'mail_template': ''}, 'en')

        yield self.age_invites(6)
        yield cleaning.Cleaning().run()

        self.assertEqual((yield self.count_invites()), 1)

        yield self.age_invites(8)
        yield cleaning.Cleaning().run()

        self.assertEqual((yield self.count_invites()), 0)

    @transact
    def count_invites(self, session):
        return session.query(models.Subscriber).count()

    @transact
    def age_invites(self, session, days):
        session.query(models.Subscriber) \
               .update({'registration_date': datetime_now() - timedelta(days=days)})
