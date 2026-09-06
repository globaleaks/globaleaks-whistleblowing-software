import functools
import json
import os
import sqlalchemy
import sqlite3
import threading
from sqlalchemy import text
from twisted.internet.defer import inlineCallbacks
from twisted.trial.unittest import SkipTest

from globaleaks import models, orm
from globaleaks.models import Tenant
from globaleaks.orm import allow_audit_log_deletion, allow_key_change, db_write_lock, dispose_engines, get_db_uri, get_engine, get_session, transact, tw
from globaleaks.settings import Settings
from globaleaks.tests import helpers
from globaleaks.handlers.admin.tenant import db_create as db_create_tenant
from globaleaks.utils.crypto import GCE


class TransactMethods:
    @transact
    def method(self, session, arg):
        return self, arg

    @staticmethod
    @transact
    def static_method(session, arg):
        return arg

    @classmethod
    @transact
    def class_method(cls, session, arg):
        return arg


@transact
def transact_function(session, arg):
    return arg


class TestORM(helpers.TestGL):
    initialize_test_database_using_archived_db = False

    @transact
    def _transact_with_success(self, session):
        self.db_add_config(session)

    @transact
    def _transact_with_exception(self, session):
        self.db_add_config(session)
        raise Exception("antani")

    def db_add_config(self, session):
        tenant_data = {'active': True, 'name': 'GlobaLeaks', 'profile': 'default', 'subdomain': 'subdomain'}
        db_create_tenant(session, tenant_data, is_tenant=True)

    @inlineCallbacks
    def test_transact_with_stuff(self):
        yield self._transact_with_success()

        # now check data actually written
        session = get_session()
        self.assertEqual(session.query(Tenant).count(), 3)

    @inlineCallbacks
    def test_transaction_with_exception(self):
        session = get_session()
        count1 = session.query(Tenant).count()

        yield self.assertFailure(self._transact_with_exception(), Exception)

        count2 = session.query(Tenant).count()

        self.assertEqual(count1, count2)

    def test_transact_decorate_function(self):
        @transact
        def transaction(session):
            self.assertTrue(session.query)

        return transaction()

    def test_write_lock(self):
        """db_write_lock acquires the database write lock at once."""
        session = get_session()
        conn = sqlite3.connect(get_db_uri().split('sqlite:///', 1)[1].split('?')[0], timeout=0)
        try:
            db_write_lock(session)
            self.assertRaises(sqlite3.OperationalError, conn.execute, "UPDATE tenant SET active = active")
            session.rollback()
            conn.execute("UPDATE tenant SET active = active")
            conn.rollback()
        finally:
            conn.close()
            session.close()

    @inlineCallbacks
    def test_transact_runs_on_the_instance_it_is_called_on(self):
        """
        A transaction runs on the instance it has been called on, also when
        the transaction of another instance is requested before it starts
        """
        class Handler:
            @transact
            def transaction(self, session):
                return self

        first, second = Handler(), Handler()

        transaction = first.transaction

        # The access alone was enough to move the transaction on the other instance
        second.transaction

        self.assertIs((yield transaction()), first)
        self.assertIs((yield second.transaction()), second)

    @inlineCallbacks
    def test_transact_refuses_class_methods(self):
        self.assertRaises(TypeError, TransactMethods.class_method, 1)
        self.assertRaises(TypeError, TransactMethods().class_method, 1)

        # A class is an argument as any other
        self.assertIs((yield TransactMethods.static_method(TransactMethods)), TransactMethods)
        self.assertIs((yield transact_function(TransactMethods)), TransactMethods)

        instance = TransactMethods()
        self.assertEqual((yield instance.method(TransactMethods)), (instance, TransactMethods))

        # A callable without a qualified name is not a class method
        self.assertEqual((yield transact(functools.partial(lambda arg, session: arg, 1))()), 1)

    @inlineCallbacks
    def test_authorizer_callback_denied(self):
        session = get_session()

        # Denied operation, such as DROP TABLE (we expect an exception)
        yield self.assertRaises(sqlalchemy.exc.DatabaseError, session.execute, sqlalchemy.text("DROP TABLE Tenant"))

    def test_connections_are_reused(self):
        if not orm.POOLED:
            raise SkipTest('The connections are reused with SQLAlchemy 1.4 and later')

        def connection():
            session = get_session()
            try:
                return session.connection().connection.dbapi_connection
            finally:
                session.close()

        first = connection()
        self.assertIs(connection(), first)

        # by another thread
        ret = []
        t = threading.Thread(target=lambda: ret.append(connection()))
        t.start()
        t.join()
        self.assertIs(ret[0], first)

        # not after the replacement of the database file
        dispose_engines()
        self.assertIsNot(connection(), first)

    def test_returned_connections_hold_no_lock(self):
        if not orm.POOLED:
            raise SkipTest('The connections are reused with SQLAlchemy 1.4 and later')

        self.patch(orm, '_POOL_SIZE', 1)
        dispose_engines()

        session = get_session()
        session.execute(text('UPDATE tenant SET id = id WHERE id = -1'))
        session.close()

        # the write lock is released when the connection returns to the pool,
        # also by a transaction neither committed nor rolled back
        session = get_engine(foreign_keys=True, pooled=False, orm_lockdown=False).connect()
        try:
            with session.begin():
                session.exec_driver_sql('PRAGMA busy_timeout = 0')
                session.execute(text('UPDATE tenant SET id = id WHERE id = -1'))
        finally:
            session.close()

    def test_do_connect_pragmas_values(self):
        # Test that verifies that the PRAGMA configurations are effectively applied
        dstpath = os.path.join(Settings.working_path, 'globaleaks.db')
        engine = get_engine(db_uri="sqlite:////" + dstpath, foreign_keys=True, orm_lockdown=False)

        # Connect to the database
        with engine.connect() as conn:
            result = conn.execute(text("PRAGMA secure_delete")).fetchone()
            self.assertEqual(result[0], 1)  # 1 stands for ON

            result = conn.execute(text("PRAGMA temp_store")).fetchone()
            self.assertEqual(result[0], 2)  # 2 stands for MEMORY

            result = conn.execute(text("PRAGMA trusted_schema")).fetchone()
            self.assertEqual(result[0], 0)  # 0 stands for OFF

            result = conn.execute(text("PRAGMA foreign_keys")).fetchone()
            self.assertEqual(result[0], 1)  # 1 stands for ON

            result = conn.execute(text("PRAGMA journal_mode")).fetchone()
            self.assertEqual(result[0].upper(), "DELETE")

            result = conn.execute(text("PRAGMA synchronous")).fetchone()
            self.assertEqual(result[0], 3)  # EXTRA = 3

            result = conn.execute(text("PRAGMA cache_size")).fetchone()
            self.assertEqual(result[0], -32000) # 32MB


class TestForbiddenWrites(helpers.TestGLWithPopulatedDB):
    """
    The writes that no code of the application performs are refused whatever
    the statement: here the statements stand for statements altered by an
    injection
    """
    if not orm.RESTRICTED:
        skip = 'The writes are verified with SQLAlchemy 2.0 and Python 3.12 and later'

    @transact
    def execute(self, session, sql, **params):
        session.execute(text(sql), params)

    @transact
    def execute_allowing(self, session, allow, sql, **params):
        with allow(session):
            session.execute(text(sql), params)

    @inlineCallbacks
    def assertForbidden(self, sql, **params):
        e = yield self.assertFailure(self.execute(sql, **params), sqlalchemy.exc.IntegrityError)
        self.assertIn('Forbidden write', str(e), sql)

    @transact
    def count_audit_log(self, session, id):
        return session.query(models.AuditLog).filter(models.AuditLog.id == id).count()

    @inlineCallbacks
    def test_the_sequence_of_the_ids_is_not_written(self):
        for sql in ["DELETE FROM sqlite_sequence WHERE name = 'tenant'",
                    "UPDATE sqlite_sequence SET seq = 0 WHERE name = 'tenant'"]:
            yield self.assertFailure(self.execute(sql), sqlalchemy.exc.DatabaseError)

        # The ids still are assigned
        def add_tenant(session):
            tenant = Tenant()
            session.add(tenant)
            session.flush()
            return tenant.id

        first = yield tw(add_tenant)
        self.assertEqual((yield tw(add_tenant)), first + 1)

    @inlineCallbacks
    def test_rows_are_not_replaced(self):
        user_ids = yield self.get_user_ids(2)

        # The row of a user with another public key
        columns = [c.name for c in models.User.__table__.c]
        copy = "INSERT OR REPLACE INTO user (%s) SELECT %s FROM user WHERE id = :id" % \
               (', '.join(columns), ', '.join("'other'" if c == 'crypto_pub_key' else c for c in columns))

        for sql in [copy,
                    "INSERT OR REPLACE INTO enabledlanguage (tid, name) VALUES (1, 'en')",
                    "INSERT INTO enabledlanguage (tid, name) VALUES (1, 'en') ON CONFLICT DO NOTHING"]:
            yield self.assertForbidden(sql, **({'id': user_ids[0]} if ':id' in sql else {}))

        # The rows are inserted and deleted as ever
        yield self.execute("INSERT INTO enabledlanguage (tid, name) VALUES (1, 'xx')")
        yield self.execute("DELETE FROM enabledlanguage WHERE tid = 1 AND name = 'xx'")

    @inlineCallbacks
    def test_the_identity_of_the_rows_does_not_change(self):
        user_ids = yield self.get_user_ids(2)

        for sql in ["UPDATE user SET id = 'x' WHERE id = :id",
                    "UPDATE user SET tid = 1 WHERE id = :id",
                    "UPDATE config SET tid = 3 WHERE tid = 2 AND var_name = 'subdomain'",
                    "UPDATE tenant SET id = 1000 WHERE id = 2"
                    ]:
            yield self.assertForbidden(sql, **({'id': user_ids[0]} if ':id' in sql else {}))

        # The other columns, the keys that are not an id (e.g. the username) and
        # the writes that change nothing are not refused
        yield self.execute("UPDATE user SET name = 'x', username = 'renamed', id = id, tid = tid WHERE id = :id", id=user_ids[0])
        yield self.execute("UPDATE config SET var_name = 'x' WHERE tid = 2 AND var_name = 'subdomain'")

    @inlineCallbacks
    def test_frozen_columns_and_variables_do_not_change(self):
        yield self.perform_minimal_submission_actions()

        # the triggers are installed on the connections opened afterwards
        self.patch(orm, 'FROZEN_CONFIG', ['subdomain'])
        orm.dispose_engines()
        self.addCleanup(orm.dispose_engines)

        for sql in ["UPDATE internaltip SET deprecated_crypto_files_pub_key = 'x'",
                    "UPDATE receivertip SET deprecated_crypto_files_prv_key = 'x'",
                    "UPDATE config SET value = '\"x\"' WHERE tid = 2 AND var_name = 'subdomain'",
                    "UPDATE config SET var_name = 'x' WHERE tid = 2 AND var_name = 'subdomain'",
                    "DELETE FROM config WHERE tid = 2 AND var_name = 'subdomain'"]:
            yield self.assertForbidden(sql)

        # The writes that change nothing and the other columns and variables are not refused
        yield self.execute("UPDATE internaltip SET deprecated_crypto_files_pub_key = deprecated_crypto_files_pub_key")
        yield self.execute("UPDATE config SET value = value WHERE tid = 2 AND var_name = 'subdomain'")
        yield self.execute("UPDATE config SET value = value WHERE tid = 1 AND var_name = 'hostname'")

    @inlineCallbacks
    def test_audit_log(self):
        yield self.execute("INSERT INTO auditlog (id, tid, type, date, crypto_key) VALUES (1000000, 1, 'test', '2026-01-01 00:00:00', '')")

        for sql in ["UPDATE auditlog SET type = 'x' WHERE id = 1000000",
                    "DELETE FROM auditlog WHERE id = 1000000",
                    "INSERT OR REPLACE INTO auditlog (id, tid, type, date, crypto_key) VALUES (1000000, 1, 'x', '2026-01-01 00:00:00', '')"]:
            yield self.assertForbidden(sql)

        # Only the job applying the data retention deletes its rows
        yield self.execute_allowing(allow_audit_log_deletion, "DELETE FROM auditlog WHERE id = 1000000")
        self.assertEqual((yield self.count_audit_log(1000000)), 0)

    @transact
    def get_user_ids(self, session, tid):
        return [x for x, in session.query(models.User.id).filter(models.User.tid == tid).order_by(models.User.id)]

    @inlineCallbacks
    def test_protected_users(self):
        # The list of a site is inserted empty with it, and not for a site inheriting
        helpers.set_protected_users(2, [])

        for sql in ["UPDATE config SET value = '[\"x\"]' WHERE tid = 2 AND var_name = 'protected_users'",
                    "UPDATE config SET var_name = 'x' WHERE tid = 2 AND var_name = 'protected_users'",
                    "DELETE FROM config WHERE tid = 2 AND var_name = 'protected_users'",
                    "INSERT OR REPLACE INTO config (tid, var_name, value, update_date) VALUES (2, 'protected_users', '[]', '1970-01-01 00:00:00')",
                    # the row of the root tenant is missing in the archived database
                    "INSERT INTO config (tid, var_name, value, update_date) VALUES (1, 'protected_users', '[\"x\"]', '1970-01-01 00:00:00')"]:
            yield self.assertForbidden(sql)

        # gl-admin changes them with a connection of its own
        helpers.set_protected_users(2, ['x'])
        yield self.assertForbidden("UPDATE config SET value = '[]' WHERE tid = 2 AND var_name = 'protected_users'")

        # The list goes away with its tenant
        yield self.execute("DELETE FROM tenant WHERE id = 2")

    @inlineCallbacks
    def test_protected_users_are_deleted_only_with_their_tenant(self):
        user_ids = yield self.get_user_ids(2)
        delete = "DELETE FROM user WHERE id = :id"

        helpers.set_protected_users(2, [user_ids[0]])
        yield self.assertForbidden(delete, id=user_ids[0])

        # The other users and the users of a value that is not a list are deleted
        yield self.execute(delete, id=user_ids[1])

        helpers.set_protected_users(2, user_ids[0])
        yield self.execute(delete, id=user_ids[0])

        # The protected user goes away with its tenant
        helpers.set_protected_users(3, [(yield self.get_user_ids(3))[0]])
        yield self.execute("DELETE FROM tenant WHERE id = 3")

    @inlineCallbacks
    def test_public_keys_cannot_be_replaced(self):
        prv_key, pub_key = helpers.GCE_orig_generate_keypair(pq=False)
        upgraded_pub_key = GCE.get_public_key(GCE.upgrade_private_key(prv_key)).decode()
        pub_key = pub_key.decode()
        other_pub_key = helpers.GCE_orig_generate_keypair(pq=False)[1].decode()
        other_upgraded_pub_key = helpers.GCE_orig_generate_keypair(pq=True)[1].decode()

        user_id = self.dummy_receiver_1['id']
        sql = "UPDATE user SET crypto_pub_key = :key WHERE id = :id"
        yield self.execute_allowing(allow_key_change, sql, key='', id=user_id)

        # A key is set, not even with the upgrade of the key: the composite
        # key is freshly generated, the rekeying verifies it with the private key
        yield self.execute(sql, key=pub_key, id=user_id)
        for key in [other_pub_key, '', other_upgraded_pub_key, upgraded_pub_key]:
            yield self.assertForbidden(sql, key=key, id=user_id)

        yield self.execute_allowing(allow_key_change, sql, key=upgraded_pub_key, id=user_id)
        for key in [pub_key, other_upgraded_pub_key]:
            yield self.assertForbidden(sql, key=key, id=user_id)

        yield self.execute_allowing(allow_key_change, sql, key=other_pub_key, id=user_id)

    @inlineCallbacks
    def test_escrow_public_key_cannot_be_replaced(self):
        set_key = "UPDATE config SET value = :value WHERE tid = :tid AND var_name = 'crypto_escrow_pub_key'"
        for tid in [1, 3]:
            yield self.execute_allowing(allow_key_change, set_key, value=json.dumps('key'), tid=tid)

        for sql in ["UPDATE config SET value = '\"other\"' WHERE tid = 1 AND var_name = 'crypto_escrow_pub_key'",
                    "UPDATE config SET value = '\"\"' WHERE tid = 1 AND var_name = 'crypto_escrow_pub_key'",
                    "UPDATE config SET var_name = 'x' WHERE tid = 1 AND var_name = 'crypto_escrow_pub_key'",
                    "DELETE FROM config WHERE tid = 1 AND var_name = 'crypto_escrow_pub_key'",
                    "INSERT OR REPLACE INTO config (tid, var_name, value, update_date) "
                    "VALUES (1, 'crypto_escrow_pub_key', '\"other\"', '1970-01-01 00:00:00')"]:
            yield self.assertForbidden(sql)

        # The key of a tenant is removed with the tenant
        yield self.execute("DELETE FROM tenant WHERE id = 3")

        yield self.execute_allowing(allow_key_change, set_key, value=json.dumps(''), tid=1)
        yield self.execute(set_key, value=json.dumps('new'), tid=1)

    @inlineCallbacks
    def test_tenant_rows(self):
        users = yield self.get_users(2)
        admin = Principal('user', [x[0] for x in users if x[1] == 'admin'][0], 2, admin=True)
        receiver = Principal('user', self.dummy_receiver_1['id'], 1)

        for principal, tid in [(receiver, 1), (admin, 3), (Principal('anonymous', tid=1), 1)]:
            for sql in ["UPDATE tenant SET active = active WHERE id = :tid",
                        "DELETE FROM tenant WHERE id = :tid"]:
                yield self.assertForbidden(principal, sql, tid=tid)

        for principal in [receiver, admin, Principal('anonymous', tid=1)]:
            yield self.assertForbidden(principal, "INSERT INTO tenant (id) VALUES (100)")

        yield self.as_principal(admin, "UPDATE tenant SET active = active WHERE id = 2")
        yield self.as_principal(Principal('user', self.dummy_admin['id'], 1, admin=True), "UPDATE tenant SET active = active WHERE id = 3")

        # Nor the sequence of the ids is changed, that would give the id of a
        # deleted tenant to a new one
        for sql in ["DELETE FROM sqlite_sequence",
                    "UPDATE sqlite_sequence SET seq = 0",
                    "INSERT INTO sqlite_sequence (name, seq) VALUES ('x', 0)"]:
            yield self.assertFailure(self.as_principal(SYSTEM, sql), sqlalchemy.exc.DatabaseError)

        # The id of a tenant never changes, as the rows going away only with
        # their tenant would be deleted while its row is elsewhere
        for principal in [admin, Principal('user', self.dummy_admin['id'], 1, admin=True), SYSTEM]:
            yield self.assertForbidden(principal, "UPDATE tenant SET id = 100 WHERE id = 2")

    @transact
    def count_audit_log(self, session, id):
        return session.query(models.AuditLog).filter(models.AuditLog.id == id).count()

    @transact
    def execute_allowing(self, session, allow, sql, **params):
        with allow(session):
            session.execute(text(sql), params)

    @inlineCallbacks
    def test_archived_schemas(self):
        root_admin = Principal('user', self.dummy_admin['id'], 1, admin=True)
        anonymous = Principal('anonymous', tid=2)

        yield self.as_principal(anonymous, "INSERT INTO archivedschema (hash, schema) VALUES ('test', '[]')")

        for principal in [SYSTEM, root_admin, anonymous]:
            yield self.assertForbidden(principal, "UPDATE archivedschema SET schema = '{}' WHERE hash = 'test'")
            yield self.assertForbidden(principal, "INSERT OR REPLACE INTO archivedschema (hash, schema) VALUES ('test', '{}')")

        yield self.assertForbidden(anonymous, "DELETE FROM archivedschema WHERE hash = 'test'")

        yield self.as_principal(SYSTEM, "DELETE FROM archivedschema WHERE hash = 'test'")

    @inlineCallbacks
    def test_configuration_tables(self):
        users = yield self.get_users(2)
        admin = Principal('user', [x[0] for x in users if x[1] == 'admin'][0], 2, admin=True)
        receiver = Principal('user', self.dummy_receiver_1['id'], 1)
        settings = Principal('user', self.dummy_receiver_1['id'], 1, settings=True)

        statements = {
            'context': "UPDATE context SET id = id WHERE tid = :tid",
            'receiver_context': "DELETE FROM receiver_context WHERE context_id IN (SELECT id FROM context WHERE tid = :tid)",
            'step': "UPDATE step SET id = id WHERE questionnaire_id IN (SELECT id FROM questionnaire WHERE tid = :tid)",
            'config': "UPDATE config SET value = value || '' WHERE tid = :tid AND var_name = 'name'",
            'enabledlanguage': "UPDATE enabledlanguage SET name = name WHERE tid = :tid",
            'file': "INSERT INTO file (id, tid, name) VALUES ('test-' || :tid, :tid, 'test')",
        }

        for principal in [receiver, Principal('anonymous', tid=1)]:
            for sql in statements.values():
                yield self.assertForbidden(principal, sql, tid=1)

        # The general settings are written also with the permission
        # can_edit_general_settings: of config and config_l10n, the variables
        # of the general settings; of file, the logo
        l10n = "UPDATE config_l10n SET value = value || '' WHERE tid = :tid AND var_name = '%s'"
        logo = "INSERT INTO file (id, tid, name) VALUES ('test-' || :tid, :tid, 'logo')"
        yield self.as_principal(settings, statements['config'], tid=1)
        yield self.as_principal(settings, statements['enabledlanguage'], tid=1)
        yield self.as_principal(settings, statements['file'], tid=1)
        for sql in [statements['context'], statements['receiver_context']]:
            yield self.assertForbidden(settings, sql, tid=1)

        yield self.assertForbidden(settings, statements['config'], tid=2)

        # The counters are only incremented by one
        counter = "UPDATE config SET value = %s WHERE tid = :tid AND var_name = 'counter_submissions'"
        yield self.as_principal(Principal('anonymous', tid=1), counter % 'value + 1', tid=1)
        for value in ['value + 2', 'value - 1', '0']:
            yield self.assertForbidden(Principal('anonymous', tid=1), counter % value, tid=1)

        yield self.assertForbidden(Principal('anonymous', tid=1), counter % 'value + 1', tid=2)

        for sql in statements.values():
            yield self.as_principal(admin, sql, tid=2)
            yield self.assertForbidden(admin, sql, tid=1)

    @inlineCallbacks
    def test_protected_users(self):
        root_admin = Principal('user', self.dummy_admin['id'], 1, admin=True)

        # a tenant holds no value equal to the one it inherits
        helpers.set_protected_users(2, [])

        for principal in [root_admin, SYSTEM]:
            for sql in ["UPDATE config SET value = '[\"x\"]' WHERE tid = 2 AND var_name = 'protected_users'",
                        "UPDATE config SET var_name = 'x' WHERE tid = 2 AND var_name = 'protected_users'",
                        "DELETE FROM config WHERE tid = 2 AND var_name = 'protected_users'",
                        "INSERT OR REPLACE INTO config (tid, var_name, value, update_date) VALUES (2, 'protected_users', '[]', '1970-01-01 00:00:00')",
                        # the row of the root tenant is missing in the archived database
                        "INSERT INTO config (tid, var_name, value, update_date) VALUES (1, 'protected_users', '[\"x\"]', '1970-01-01 00:00:00')"]:
                yield self.assertForbidden(principal, sql)

        # gl-admin changes them with a connection of its own
        helpers.set_protected_users(2, ['x'])
        yield self.assertForbidden(SYSTEM, "UPDATE config SET value = '[]' WHERE tid = 2 AND var_name = 'protected_users'")

        # The list goes away with its tenant
        yield self.as_principal(root_admin, "DELETE FROM tenant WHERE id = 2")

    @inlineCallbacks
    def test_protected_users_are_changed_only_by_the_protected_users(self):
        user_id = (yield self.get_users(2))[0][0]
        root_admin = Principal('user', self.dummy_admin['id'], 1, admin=True)
        update = "UPDATE user SET name = 'x' WHERE id = :id"
        delete = "DELETE FROM user WHERE id = :id"

        helpers.set_protected_users(2, [user_id])
        for principal in [root_admin, SYSTEM]:
            yield self.assertForbidden(principal, delete, id=user_id)

        yield self.assertForbidden(root_admin, update, id=user_id)
        yield self.as_principal(Principal('user', user_id, 2), update, id=user_id)
        yield self.as_principal(SYSTEM, update, id=user_id)

        # The operations on all the users remain (e.g. asking a new password to everyone)
        yield self.as_principal(root_admin, "UPDATE user SET password_change_needed = 1 WHERE id = :id", id=user_id)

        # A value that is not a list protects nobody, as for the application
        helpers.set_protected_users(2, user_id)
        yield self.as_principal(root_admin, update, id=user_id)

        helpers.set_protected_users(2, [self.dummy_admin['id'], user_id])
        yield self.as_principal(root_admin, update, id=user_id)

        # The protected user goes away with its tenant
        helpers.set_protected_users(2, [user_id])
        yield self.as_principal(root_admin, "DELETE FROM tenant WHERE id = 2")

    @inlineCallbacks
    def test_credentials_of_the_other_users(self):
        sql = "UPDATE user SET hash = 'x' WHERE id = :id"
        receiver_id = self.dummy_receiver_1['id']
        root_admin = Principal('user', self.dummy_admin['id'], 1, admin=True)

        yield self.assertForbidden(root_admin, sql, id=receiver_id)
        yield self.as_principal(Principal('user', receiver_id, 1), sql, id=receiver_id)
        yield self.execute(sql, id=receiver_id)
        yield helpers.run_as_principal(root_admin, self.execute_allowing, allow_credentials_change, sql, id=receiver_id)

    @inlineCallbacks
    def test_escrow_keys_of_a_tenant(self):
        users = yield self.get_users(2)
        admin = Principal('user', [x[0] for x in users if x[1] == 'admin'][0], 2, admin=True)
        sql = "UPDATE config SET value = :value WHERE tid = 1 AND var_name = :name"

        # a tenant holds no value equal to the one it inherits
        for name in ['crypto_escrow_pub_key', 'crypto_escrow_prv_key']:
            yield self.execute("INSERT OR IGNORE INTO config (tid, var_name, value, update_date) "
                               "VALUES (1, :name, :value, '1970-01-01 00:00:00')", name=name, value=json.dumps(''))

        yield self.execute_allowing(allow_key_change, sql, value=json.dumps(''), name='crypto_escrow_pub_key')

        for principal in [Principal('user', self.dummy_receiver_1['id'], 1),
                      Principal('user', self.dummy_receiver_1['id'], 1, settings=True),
                      admin]:
            for name in ['crypto_escrow_pub_key', 'crypto_escrow_prv_key']:
                yield self.assertForbidden(principal, sql, value=json.dumps('key'), name=name)

        yield self.as_principal(Principal('user', self.dummy_admin['id'], 1, admin=True), sql,
                            value=json.dumps('key'), name='crypto_escrow_pub_key')

    @inlineCallbacks
    def test_audit_log(self):
        root_admin = Principal('user', self.dummy_admin['id'], 1, admin=True)
        yield self.execute("INSERT INTO auditlog (id, tid, type, date, crypto_key) VALUES (1000000, 1, 'test', '2026-01-01 00:00:00', '')")

        for principal in [SYSTEM, root_admin]:
            for sql in ["UPDATE auditlog SET type = 'x' WHERE id = 1000000",
                        "DELETE FROM auditlog WHERE id = 1000000",
                        "INSERT OR REPLACE INTO auditlog (id, tid, type, date, crypto_key) VALUES (1000000, 1, 'x', '2026-01-01 00:00:00', '')"]:
                yield self.assertForbidden(principal, sql)

        yield self.execute_allowing(allow_audit_log_deletion, "DELETE FROM auditlog WHERE id = 1000000")
        self.assertEqual((yield self.count_audit_log(1000000)), 0)
