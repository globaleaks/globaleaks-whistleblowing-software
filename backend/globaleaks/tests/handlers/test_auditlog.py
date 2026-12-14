import sqlite3

from collections import Counter
from datetime import datetime, timedelta
from types import SimpleNamespace

from twisted.internet.defer import inlineCallbacks
from twisted.trial import unittest

from globaleaks import models
from globaleaks.handlers import analyst, auditlog, auditor
from globaleaks.handlers.admin import auditlog as admin_auditlog
from globaleaks.handlers.admin.operation import AdminOperationHandler, enable_encryption
from globaleaks.handlers.recipient import rtip
from globaleaks.handlers.user import auditlog as user_auditlog
from globaleaks.handlers.user.keys import db_check_site_keys, db_create_site_keys, db_share_site_keys
from globaleaks.jobs.delivery import Delivery
from globaleaks.models.config import ConfigFactory
from globaleaks.orm import db_log, transact
from globaleaks.rest import errors
from globaleaks.settings import Settings
from globaleaks.state import State
from globaleaks.tests import helpers

# The implementation of the audit log is shared and exported on two areas: the
# behaviour is exercised on both, so that the two exports cannot drift apart
EXPORTED_HANDLERS = [
    ('AuditLog', auditlog.AuditLogHandler),
    ('AccessLog', auditlog.AccessLogHandler),
    ('DebugLog', auditlog.DebugLogHandler),
    ('JobsTiming', auditlog.JobsTimingHandler),
    ('TipsCollection', auditlog.TipsCollectionHandler),
    ('UsersAudit', auditlog.UsersAuditHandler)
]


class TestExports(unittest.TestCase):
    def test_each_area_binds_the_shared_implementation_to_its_own_role(self):
        for module, role in [(admin_auditlog, 'admin'), (auditor, 'auditor')]:
            for name, implementation in EXPORTED_HANDLERS:
                handler = getattr(module, name)

                # The export adds the role and nothing else: what is served
                # comes from the shared implementation
                self.assertTrue(issubclass(handler, implementation))
                self.assertEqual(handler.check_roles, role)

                # The administrative area scopes who reads the log; the auditor
                # reads it by the role it holds
                expected = 'can_manage_auditlog' if role == 'admin' else None
                self.assertEqual(handler.require_permission, expected)


class AuditLogBehaviour:
    """
    The checks the audit log satisfies on whichever area it is exported; the
    """
    role = None

    def audit_request(self):
        user_id = None if self.role == 'admin' else self.dummy_analyst['id']
        return self.request({}, user_id=user_id, role=self.role)

    @inlineCallbacks
    def test_get(self):
        yield self.perform_full_submission_actions()

        response = yield self.audit_request().get()

        self.assertTrue(isinstance(response, list))

        # A full submission run records, for each of the two reports, its
        # creation, the files attached to it and the comments exchanged on it
        types = Counter(entry['type'] for entry in response)

        self.assertEqual(types['whistleblower_new_report'], 2)
        self.assertEqual(types['whistleblower_add_answers'], 2)
        self.assertEqual(types['whistleblower_upload_file'], 4)
        self.assertEqual(types['whistleblower_add_comment'], 2)
        self.assertEqual(types['add_comment'], 2)
        self.assertEqual(len(response), sum(types.values()))

    @inlineCallbacks
    def test_the_entries_name_who_acted(self):
        yield self.perform_full_submission_actions()

        response = yield self.audit_request().get()

        # The reader reaches no other API: the entries carry the username
        self.assertTrue(all('username' in entry for entry in response))

    def test_get_as_recipient_is_refused(self):
        # The log is read by the two areas that export it and by no other role
        handler = self.request({}, role='receiver')

        return self.assertRaises(errors.NotAuthenticated, handler.get)


class TestAdminAuditLog(AuditLogBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = admin_auditlog.AuditLog
    role = 'admin'

    def test_get_without_the_permission_is_refused(self):
        # The log records what everyone did, so the reading is the privilege:
        # an administrator scoped out of the area does not read it
        handler = self.request({}, role='admin', permissions={'can_manage_auditlog': False})

        return self.assertRaises(errors.ForbiddenOperation, handler.get)


class TestAuditorAuditLog(AuditLogBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = auditor.AuditLog
    role = 'auditor'

    @inlineCallbacks
    def test_get_holds_no_administrative_permission(self):
        # The auditor reads the log by the role it holds: the permission
        # scoping the administrators says nothing about it
        handler = self.request({},
                               user_id=self.dummy_analyst['id'],
                               role='auditor',
                               permissions={'can_manage_auditlog': False})

        response = yield handler.get()

        self.assertTrue(isinstance(response, list))


class AccessLogBehaviour:
    role = None

    def test_get(self):
        user_id = None if self.role == 'admin' else self.dummy_analyst['id']
        handler = self.request({}, user_id=user_id, role=self.role)

        # During tests the file does not exists but this is enought to test
        return self.assertRaises(errors.ResourceNotFound, handler.get)


class TestAdminAccessLog(AccessLogBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = admin_auditlog.AccessLog
    role = 'admin'


class TestAuditorAccessLog(AccessLogBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = auditor.AccessLog
    role = 'auditor'


class TestAdminDebugLog(AccessLogBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = admin_auditlog.DebugLog
    role = 'admin'


class TestAuditorDebugLog(AccessLogBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = auditor.DebugLog
    role = 'auditor'


class TipsCollectionBehaviour:
    role = None

    @inlineCallbacks
    def test_get(self):
        yield self.perform_full_submission_actions()

        user_id = None if self.role == 'admin' else self.dummy_analyst['id']
        handler = self.request({}, user_id=user_id, role=self.role)
        response = yield handler.get()

        self.assertTrue(isinstance(response, list))
        self.assertEqual(len(response), 2)


class TestAdminTipsCollection(TipsCollectionBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = admin_auditlog.TipsCollection
    role = 'admin'


class TestAuditorTipsCollection(TipsCollectionBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = auditor.TipsCollection
    role = 'auditor'


class UsersAuditBehaviour:
    role = None

    @inlineCallbacks
    def test_get(self):
        user_id = None if self.role == 'admin' else self.dummy_analyst['id']
        handler = self.request({}, user_id=user_id, role=self.role)
        response = yield handler.get()

        self.assertTrue(isinstance(response, list))

        # The audit view of an account carries what the oversight looks at and
        # nothing of the configuration of the account itself
        for user in response:
            self.assertEqual(sorted(user.keys()),
                             ['creation_date', 'id', 'last_login', 'name', 'role', 'two_factor', 'username'])


class TestAdminUsersAudit(UsersAuditBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = admin_auditlog.UsersAudit
    role = 'admin'


class TestAuditorUsersAudit(UsersAuditBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = auditor.UsersAudit
    role = 'auditor'


class JobsTimingBehaviour:
    role = None

    @inlineCallbacks
    def test_get(self):
        user_id = None if self.role == 'admin' else self.dummy_analyst['id']

        # The timings of the jobs are the ones of the whole instance
        self.patch(State, 'jobs', [SimpleNamespace(name='job', last_executions=[1])])

        response = yield self.request({}, user_id=user_id, role=self.role).get()
        self.assertEqual(len(response), 1)

        response = yield self.request({}, user_id=user_id, role=self.role, tid=2).get()
        self.assertEqual(response, [])


class TestAdminJobsTiming(JobsTimingBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = admin_auditlog.JobsTiming
    role = 'admin'


class TestAuditorJobsTiming(JobsTimingBehaviour, helpers.TestHandlerWithPopulatedDB):
    _handler = auditor.JobsTiming
    role = 'auditor'


class TestReportAuditLog(helpers.TestHandlerWithPopulatedDB):
    """
    The audit log of a single report, read by whoever the report belongs to.
    """
    _handler = rtip.ReportAuditLog

    # what a recipient deletes from a report leaves on the log of the
    # report the fingerprints of what has been taken away, so that what is no
    # longer there stays verifiable.
    @inlineCallbacks
    def test_a_deleted_file_leaves_its_fingerprints_on_the_log_of_the_report(self):
        yield self.perform_full_submission_actions()
        yield Delivery().run()

        rtips_desc = yield self.get_rtips()
        rtip_desc = rtips_desc[0]

        # the recipient attaches a file of its own and then takes it away
        self._handler = rtip.ReceiverFileUpload
        handler = self.request(role='receiver',
                               user_id=rtip_desc['receiver_id'],
                               attachment=self.get_dummy_attachment(content=b'Hello World'))
        yield handler.post(rtip_desc['id'])

        rtips_desc = yield self.get_rtips()
        rfile_id = rtips_desc[0]['rfiles'][0]['id']

        self._handler = rtip.ReceiverFileDownload
        handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
        yield handler.delete(rfile_id)

        self._handler = rtip.ReportAuditLog
        handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
        logs = yield handler.get(rtip_desc['id'])

        deletions = [entry for entry in logs if entry['type'] == 'delete_file']
        self.assertEqual(len(deletions), 1)

        # the entry stays in the log of the report although the row it attests
        # is gone: what it names is the report, and the file inside itself
        self.assertEqual(deletions[0]['object_id'], rtip_desc['id'])
        self.assertEqual(deletions[0]['data']['file_id'], rfile_id)

        # and the fingerprints reach the reader opened, as the digests they are
        self.assertEqual(len(deletions[0]['data']['hash_sha256']), 64)
        self.assertEqual(len(deletions[0]['data']['hash_sha512']), 128)


class TestLogKey(helpers.TestHandlerWithPopulatedDB):
    """
    The key of the logs: held by the administrators and the auditors and kept for the escrow, it
    encrypts the data of the entries pertaining to no report, while the key of a report encrypts
    those of its report.
    """
    _handler = admin_auditlog.AuditLog

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.set_encryption(True)
        yield self.perform_full_submission_actions()

    @transact
    def set_encryption(self, session, value):
        ConfigFactory(session, 1).set_val('encryption', value)

    @transact
    def create_site_keys(self, session):
        db_create_site_keys(session, 1)

    @transact
    def log(self, session, **kwargs):
        db_log(session, tid=1, **kwargs)

    @transact
    def get_entries(self, session, **filters):
        query = session.query(models.AuditLog).filter(models.AuditLog.tid == 1)
        for key, value in filters.items():
            query = query.filter(getattr(models.AuditLog, key) == value)

        return [(e.type, e.crypto_key, e.data) for e in query]

    @transact
    def get_log_keys(self, session):
        return {user.id: user.crypto_log_prv_key for user in session.query(models.User).filter(models.User.tid == 1)}

    @transact
    def get_config(self, session, var_name):
        return ConfigFactory(session, 1).get_val(var_name)

    @transact
    def set_log_key(self, session, user_id, value):
        session.query(models.User).filter(models.User.id == user_id).one().crypto_log_prv_key = value

    @transact
    def share_site_keys(self, session, user_id):
        db_share_site_keys(session, 1, session.query(models.User).filter(models.User.id == user_id).one(), helpers.USER_PRV_KEY)

    @transact
    def check_site_keys(self, session):
        db_check_site_keys(session, 1)

    @inlineCallbacks
    def test_the_key_is_born_for_the_administrators_and_the_escrow(self):
        yield self.log(type='test_entry', data={'value': 1})
        self.assertEqual((yield self.get_entries(type='test_entry')), [('test_entry', '', {'value': 1})])

        yield self.create_site_keys()

        keys = yield self.get_log_keys()
        self.assertTrue(keys[self.dummy_admin['id']])
        self.assertFalse(keys[self.dummy_receiver_1['id']])
        self.assertFalse(keys[self.dummy_analyst['id']])
        self.assertTrue((yield self.get_config('crypto_log_prv_key')))

        # The entries kept in the clear so far stay as they are: the audit log is not rewritten
        self.assertEqual((yield self.get_entries(type='test_entry')), [('test_entry', '', {'value': 1})])

        # The ones written from now on are encrypted with it
        yield self.log(type='test_entry', data={'value': 2})
        [(_, crypto_key, data)] = [x for x in (yield self.get_entries(type='test_entry')) if x[1]]
        self.assertEqual(crypto_key, 'log')
        self.assertEqual(auditlog.decrypt_log_data(helpers.USER_PRV_KEY, data), {'value': 2})

    @inlineCallbacks
    def test_the_entries_of_a_report_take_the_key_of_the_report(self):
        yield self.create_site_keys()

        entries = yield self.get_entries(type='whistleblower_upload_file')
        self.assertTrue(entries)
        self.assertEqual({crypto_key for _, crypto_key, _ in entries}, {'tip'})

        # The history of the versions the upgrades read back stays in the clear
        yield self.log(type='version_update', user_id='system', data={'from': '5.0.0', 'to': '5.1.0'})
        self.assertEqual((yield self.get_entries(type='version_update'))[-1][1:], ('', {'from': '5.0.0', 'to': '5.1.0'}))

    @inlineCallbacks
    def test_the_administrator_reads_the_entries_of_the_site_and_not_those_of_the_reports(self):
        yield self.create_site_keys()
        yield self.log(type='test_entry', user_id=self.dummy_admin['id'], data={'value': 1})

        response = yield self.request({}, role='admin').get()

        self.assertEqual([e['data'] for e in response if e['type'] == 'test_entry'], [{'value': 1}])
        self.assertEqual({str(e['data']) for e in response if e['type'] == 'whistleblower_upload_file'}, {'None'})

    @inlineCallbacks
    def test_the_report_log_opens_the_entries_of_the_report(self):
        yield self.create_site_keys()

        rtip_desc = (yield self.get_rtips())[0]
        self._handler = rtip.ReportAuditLog
        logs = yield self.request(role='receiver', user_id=rtip_desc['receiver_id']).get(rtip_desc['id'])

        uploads = [e for e in logs if e['type'] == 'whistleblower_upload_file']
        self.assertTrue(uploads)
        self.assertEqual({e['object_id'] for e in uploads}, {rtip_desc['id']})
        self.assertTrue(all('file_id' in e['data'] for e in uploads))
        self.assertFalse(any('encrypted_data' in e for e in logs))

    @inlineCallbacks
    def test_an_account_without_the_key_does_not_read_the_entries_of_the_site(self):
        yield self.create_site_keys()
        yield self.log(type='test_entry', user_id=self.dummy_receiver_1['id'], data={'value': 1})

        self._handler = user_auditlog.UserAuditLog
        logs = yield self.request(role='receiver', user_id=self.dummy_receiver_1['id']).get()

        self.assertEqual([e['data'] for e in logs if e['type'] == 'test_entry'], [None])

    @inlineCallbacks
    def test_the_key_is_handed_at_the_login_and_taken_back_from_who_loses_the_role(self):
        yield self.create_site_keys()

        # The administrator reaches the key again through the escrow
        yield self.set_log_key(self.dummy_admin['id'], '')
        yield self.share_site_keys(self.dummy_admin['id'])
        self.assertTrue((yield self.get_log_keys())[self.dummy_admin['id']])

        # A recipient holding a copy gives it back
        yield self.set_log_key(self.dummy_receiver_1['id'], 'copy')
        yield self.check_site_keys()
        self.assertFalse((yield self.get_log_keys())[self.dummy_receiver_1['id']])

    @inlineCallbacks
    def test_a_site_enabling_the_encryption_receives_the_key(self):
        yield self.set_encryption(False)
        yield self.log(type='test_entry', data={'value': 1})
        self.assertFalse((yield self.get_config('crypto_log_pub_key')))
        self.assertEqual((yield self.get_entries(type='test_entry'))[0][1], '')

        yield enable_encryption(1, self.dummy_admin['id'])

        self.assertTrue((yield self.get_config('crypto_log_pub_key')))

        # The entries written before stay as they are: the audit log is not rewritten
        self.assertEqual((yield self.get_entries(type='test_entry'))[0][1], '')

        yield self.log(type='test_entry', data={'value': 2})
        self.assertEqual(sorted(x[1] for x in (yield self.get_entries(type='test_entry'))), ['', 'log'])

    def delay_changes_of_status(self, seconds):
        # The audit log is not rewritten by the connections of the application (see globaleaks.orm)
        # The dates are moved keeping their fractions of second, that datetime() of SQLite drops
        conn = sqlite3.connect(Settings.db_file_path)
        try:
            for x in conn.execute("SELECT id, creation_date FROM internaltip").fetchall():
                date = datetime.fromisoformat(x[1]) + timedelta(seconds=seconds)
                conn.execute("UPDATE auditlog SET date = ? WHERE type = 'update_report_status' AND object_id = ?",
                             (date.strftime('%Y-%m-%d %H:%M:%S.%f'), x[0]))
            conn.commit()
        finally:
            conn.close()

    @inlineCallbacks
    def test_the_statistics_read_the_changes_of_status_through_the_statistical_key(self):
        for rtip_desc in (yield self.get_rtips()):
            yield rtip.update_tip_submission_status(1, rtip_desc['receiver_id'], rtip_desc['id'], 'opened', None)

        entries = yield self.get_entries(type='update_report_status')
        self.assertTrue(entries)
        self.assertEqual({crypto_key for _, crypto_key, _ in entries}, {'tip'})

        self.delay_changes_of_status(3600)

        stats = yield analyst.get_stats(1, None, 'en', self.dummy_analyst['id'], helpers.USER_PRV_KEY)
        self.assertEqual(stats['avg_opening_time_hours'], 1)

        # Without the statistical key the changes of status cannot be read
        stats = yield analyst.get_stats(1, None, 'en', None, None)
        self.assertEqual(stats['avg_opening_time_hours'], 0)

    @inlineCallbacks
    def test_the_escrow_takes_its_copy_when_enabled_and_drops_it_when_disabled(self):
        yield self.create_site_keys()
        self.assertTrue((yield self.get_config('crypto_log_prv_key')))

        self._handler = AdminOperationHandler

        # The escrow of the root tenant is disabled only after the one of the other tenants
        for tid in (2, 3):
            yield self.request({'operation': 'toggle_escrow', 'args': {}}, role='admin', tid=tid).put()

        yield self.request({'operation': 'toggle_escrow', 'args': {}}, role='admin').put()
        self.assertFalse((yield self.get_config('crypto_log_prv_key')))

        yield self.request({'operation': 'toggle_escrow', 'args': {}}, role='admin').put()
        self.assertTrue((yield self.get_config('crypto_log_prv_key')))
