"""
Test database migrations.

for each version one an empty and a populated db must be sessiond in directories:
 - db/empty
 - db/populated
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
        srcpath = os.path.join(path, 'globaleaks-%d.db' % version)
        dstpath = os.path.join(Settings.working_path, 'globaleaks.db')
        shutil.copyfile(srcpath, dstpath)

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
        # A copy of the key of the users of the root tenant held by the escrow
        # key of a secondary tenant, as written by the previous versions
        self._execute("UPDATE config SET value = '\"5.0.100\"' WHERE var_name = 'version'")
        self._execute("UPDATE user SET crypto_escrow_bkp2_key = 'key' WHERE tid = 1")
        self.assertTrue(self._execute("SELECT count(*) FROM user WHERE tid = 1 AND crypto_escrow_bkp2_key = 'key'")[0][0])

    def postconditions_68(self):
        self.assertFalse(self._execute("SELECT count(*) FROM user WHERE tid = 1 AND crypto_escrow_bkp2_key != ''")[0][0])


def test(path, version):
    return lambda self: self._test(path, version)


path = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'db', 'populated')


for i in range(FIRST_DATABASE_VERSION_SUPPORTED, DATABASE_VERSION + 1):
    setattr(TestMigrationRoutines, "test_db_migration_%d" % i, test(path, i))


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
