"""
Test the migrations of the working directory.

For each version an empty and a populated working directory are stored in
data/workingdirs/empty/<version> and data/workingdirs/populated/<version>:
each holds the globaleaks.db of that version and whatever else of a working
directory (attachments, files, logs, ...) the migration to test needs, and
it is migrated whole.
"""
import os
import shutil
import sqlite3

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from twisted.internet.defer import inlineCallbacks
from twisted.trial import unittest

from globaleaks import DATABASE_VERSION, FIRST_DATABASE_VERSION_SUPPORTED
from globaleaks.db import get_db_file, update_db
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

    def preconditions_68(self):
        # An analyst still to activate holds no key to encrypt the statistical key to
        dbpath = os.path.join(Settings.working_path, 'globaleaks.db')
        with sqlite3.connect(dbpath) as conn:
            conn.execute("UPDATE user SET crypto_pub_key = '' WHERE id = '68411d07-2e28-4d16-a213-21879ee5e14d'")

    def postconditions_68(self):
        dbpath = os.path.join(Settings.working_path, 'globaleaks.db')
        with sqlite3.connect(dbpath) as conn:
            keys = dict(conn.execute("SELECT id, crypto_global_stat_prv_key FROM user WHERE id IN "
                                     "('68411d07-2e28-4d16-a213-21879ee5e14d', '7ec773d3-f1dd-4ed6-9c1f-eba508725b08')"))

            stat_pub_keys = dict(conn.execute("SELECT tid, value FROM config WHERE var_name = 'crypto_stat_pub_key'"))

        # The administrator gives the statistical key back: the root site, where nobody holds it,
        # forgets it, while the secondary sites keep it through the copy escrowed to the root site
        self.assertEqual(keys['68411d07-2e28-4d16-a213-21879ee5e14d'], '')
        self.assertEqual(keys['7ec773d3-f1dd-4ed6-9c1f-eba508725b08'], '')
        self.assertEqual(stat_pub_keys.get(1, ''), '')
        self.assertNotEqual(stat_pub_keys[2], '')

        # The change of a temporary redaction names the one it replaced by its correct key
        with sqlite3.connect(dbpath) as conn:
            data = conn.execute("SELECT data FROM auditlog WHERE type = 'update_redaction'").fetchone()[0]

        self.assertIn('old_temporary_redaction', data)
        self.assertNotIn('old_remporary_redaction', data)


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
