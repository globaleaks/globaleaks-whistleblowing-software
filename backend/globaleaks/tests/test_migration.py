"""
Test the migrations of the working directory.

For each version an empty and a populated working directory are stored in
data/workingdirs/empty/<version> and data/workingdirs/populated/<version>:
each holds the globaleaks.db of that version and whatever else of a working
directory (attachments, files, logs, ...) the migration to test needs, and
it is migrated whole.
"""
import json
import os
import shutil
import sqlite3

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from twisted.internet.defer import inlineCallbacks
from twisted.trial import unittest

from globaleaks import DATABASE_VERSION, FIRST_DATABASE_VERSION_SUPPORTED
from globaleaks.db import get_db_file, update_db
from globaleaks.handlers.auditlog import decrypt_log_data
from globaleaks.jobs.delivery import get_files_to_deliver
from globaleaks.models import Base
from globaleaks.settings import Settings
from globaleaks.tests import helpers


class TestMigrationRoutines(unittest.TestCase):
    def _test(self, path, version):
        helpers.init_state()
        shutil.copytree(os.path.join(path, str(version)), Settings.working_path, dirs_exist_ok=True)

        # TESTS PRECONDITIONS
        # Run preconditions if they exist, otherwise, run a no-op function
        getattr(self, f'preconditions_{version}', lambda: None)()

        ret = update_db()

        # TESTS POSTCONDITIONS
        # Run postconditions if they exist, otherwise, run a no-op function
        getattr(self, f'postconditions_{version}', lambda: None)()

        self.assertNotEqual(ret, -1)

        # the connections opened on the replaced database file are not reused
        self.assertEqual(get_db_file(Settings.working_path)[0], DATABASE_VERSION)

    def _execute(self, sql):
        connection = sqlite3.connect(os.path.join(Settings.working_path, 'globaleaks.db'))
        try:
            result = connection.execute(sql).fetchall()
            connection.commit()
            return result
        finally:
            connection.close()

    def preconditions_68(self):
        # An analyst still to activate holds no key to encrypt the statistical key to
        dbpath = os.path.join(Settings.working_path, 'globaleaks.db')
        with sqlite3.connect(dbpath) as conn:
            conn.execute("UPDATE user SET crypto_pub_key = '' WHERE id = '68411d07-2e28-4d16-a213-21879ee5e14d'")

        # A site with no name of its own, registered by an organization
        self._execute("UPDATE config SET value = '\"\"' WHERE tid = 3 AND var_name = 'name'")
        self._execute("INSERT INTO subscriber (tid, subdomain, language, name, surname, phone, email, "
                      "organization_name, organization_location, client_ip_address, client_user_agent, "
                      "registration_date, tos1, tos2) VALUES (3, 'platformb', 'en', '', '', '', '', "
                      "'Comune di Esempio', '', '', '', '2026-01-01 00:00:00', '', '')")

        # A copy of the key of the users of the root tenant held by the escrow
        # key of a secondary tenant, as written by the previous versions
        self._execute("UPDATE config SET value = '\"5.0.100\"' WHERE var_name = 'version'")
        self._execute("UPDATE user SET crypto_escrow_bkp2_key = 'key' WHERE tid = 1")
        self.assertTrue(self._execute("SELECT count(*) FROM user WHERE tid = 1 AND crypto_escrow_bkp2_key = 'key'")[0][0])

        # Entries about a file and a comment of a report, as written by the previous versions: under
        # the file or the comment, naming the report in the data or, the oldest, not at all
        wbfile_id, file_itip_id = self._execute("SELECT wf.id, f.internaltip_id FROM whistleblowerfile wf "
                                                "JOIN internalfile f ON wf.internalfile_id = f.id LIMIT 1")[0]
        ifile_id = self._execute("SELECT id FROM internalfile WHERE internaltip_id = '%s' LIMIT 1" % file_itip_id)[0][0]
        comment_id, comment_itip_id = self._execute("SELECT id, internaltip_id FROM comment LIMIT 1")[0]

        self.report_logs = {
            'access_file': (wbfile_id, json.dumps({'internaltip_id': file_itip_id}), file_itip_id, 'file_id'),
            'whistleblower_upload_file': (ifile_id, None, file_itip_id, 'file_id'),
            'add_comment': (comment_id, json.dumps({'internaltip_id': comment_itip_id}), comment_itip_id, 'comment_id')
        }

        for log_type, (object_id, data, _, _) in self.report_logs.items():
            connection = sqlite3.connect(os.path.join(Settings.working_path, 'globaleaks.db'))
            connection.execute("INSERT INTO auditlog (tid, date, type, user_id, object_id, data) "
                               "VALUES (1, '2026-01-01 00:00:00', ?, 'user', ?, ?)", (log_type, object_id, data))
            connection.commit()
            connection.close()

    def postconditions_68(self):
        # The site with no name takes the one of its organization, the others keep theirs
        names = dict(self._execute("SELECT tid, value FROM config WHERE var_name = 'name' AND tid IN (2, 3)"))
        self.assertEqual(names, {2: '"Platform A"', 3: '"Comune di Esempio"'})

        dbpath = os.path.join(Settings.working_path, 'globaleaks.db')
        with sqlite3.connect(dbpath) as conn:
            keys = dict(conn.execute("SELECT id, crypto_global_stat_prv_key FROM user WHERE id IN "
                                     "('68411d07-2e28-4d16-a213-21879ee5e14d', '7ec773d3-f1dd-4ed6-9c1f-eba508725b08')"))

            stat_pub_keys = dict(conn.execute("SELECT tid, value FROM config WHERE var_name = 'crypto_stat_pub_key'"))
            stat_escrow_copies = dict(conn.execute("SELECT tid, value FROM config WHERE var_name = 'crypto_stat_prv_key'"))

        # The administrator gives the statistical key back: the root site, where nobody holds it,
        # forgets it and receives a new one kept for its escrow, while the secondary sites keep
        # theirs through the copy escrowed to the root site
        self.assertEqual(keys['68411d07-2e28-4d16-a213-21879ee5e14d'], '')
        self.assertEqual(keys['7ec773d3-f1dd-4ed6-9c1f-eba508725b08'], '')
        self.assertNotIn(stat_pub_keys.get(1, ''), ('', '""'))
        self.assertNotIn(stat_escrow_copies.get(1, ''), ('', '""'))
        self.assertNotEqual(stat_pub_keys[2], '')

        # The change of a temporary redaction names the one it replaced by its correct key; the
        # redaction is gone and the entry, pertaining to no report, is encrypted with the key of
        # the logs born with the migration, that the suite generates as the pair of the test keys
        with sqlite3.connect(dbpath) as conn:
            data, crypto_key, tid = conn.execute("SELECT data, crypto_key, tid FROM auditlog WHERE type = 'update_redaction'").fetchone()
            log_pub_key = conn.execute("SELECT value FROM config WHERE tid = ? AND var_name = 'crypto_log_pub_key'", (tid,)).fetchone()[0]

        self.assertEqual(crypto_key, 'log')
        self.assertEqual(json.loads(log_pub_key), helpers.USER_PUB_KEY.decode())
        data = json.dumps(decrypt_log_data(helpers.USER_PRV_KEY, json.loads(data)))

        self.assertIn('old_temporary_redaction', data)
        self.assertNotIn('old_remporary_redaction', data)

        self.assertFalse(self._execute("SELECT count(*) FROM user WHERE tid = 1 AND crypto_escrow_bkp2_key != ''")[0][0])

        # The entries about a file and a comment of a report name the report, and are encrypted with
        # its key; what they are about is named in their data
        for log_type, (object_id, _, itip_id, key) in self.report_logs.items():
            entries = self._execute("SELECT object_id, crypto_key, data FROM auditlog WHERE type = '%s'" % log_type)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0][0], itip_id)
            self.assertNotEqual(entries[0][1], 'log')
            if not entries[0][1]:
                self.assertEqual(json.loads(entries[0][2])[key], object_id)


    def preconditions_69(self):
        # A text question and a choice the fork let be statistical alike
        dbpath = os.path.join(Settings.working_path, 'globaleaks.db')
        with sqlite3.connect(dbpath) as conn:
            for field_id, field_type in (('statistical-text', 'inputbox'), ('statistical-choice', 'selectbox')):
                conn.execute("INSERT INTO field (id, tid, x, y, width, label, description, hint, placeholder, "
                             "required, multi_entry, triggered_by_score, type, instance, statistical) "
                             "VALUES (?, 1, 0, 0, 0, '{}', '{}', '{}', '{}', 0, 0, 0, ?, 1, 1)", (field_id, field_type))

    def postconditions_69(self):
        dbpath = os.path.join(Settings.working_path, 'globaleaks.db')
        with sqlite3.connect(dbpath) as conn:
            statistical = dict(conn.execute("SELECT id, statistical FROM field WHERE id IN ('statistical-text', 'statistical-choice')"))

        self.assertFalse(statistical['statistical-text'])
        self.assertTrue(statistical['statistical-choice'])

def test(path, version):
    return lambda self: self._test(path, version)


path = os.path.join(helpers.DATA_DIR, 'workingdirs', 'populated')


for i in range(FIRST_DATABASE_VERSION_SUPPORTED, DATABASE_VERSION + 1):
    setattr(TestMigrationRoutines, f"test_db_migration_{i}", test(path, i))


class TestIndexes(helpers.TestGL):
    @inlineCallbacks
    def test_the_jobs_look_for_the_rows_to_deliver_through_the_indexes(self):
        # The indexes are created with the tables, on a new database: the
        # one archived for the tests is older than them
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append((statement, parameters))

        event.listen(Engine, 'before_cursor_execute', record)
        self.addCleanup(event.remove, Engine, 'before_cursor_execute', record)
        yield get_files_to_deliver()

        statement, parameters = [x for x in statements if 'FROM internalfile' in x[0]][0]

        engine = create_engine('sqlite://')
        Base.metadata.create_all(engine)
        with engine.connect() as conn:
            plan = ' '.join(row[-1] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + statement, parameters))

        self.assertIn('ix_internalfile_new', plan)
