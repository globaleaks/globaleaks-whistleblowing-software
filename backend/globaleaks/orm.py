import contextlib
import functools
import inspect
import json
import secrets
import sqlite3
import sys
import threading
import time

from sqlalchemy import __version__ as sqlalchemy_version, create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool, QueuePool

from twisted.internet import reactor
from twisted.internet.threads import deferToThreadPool

from globaleaks.models import AuditLog


_ORM = {
    'debug': False,
    'db_uri': "sqlite:///:memory:",
    'thread_pool': None
}

_ORM_TRANSACTION_RETRIES = 20

# The engines of get_session, one per database: their connections are reused
# by the following transactions
_ENGINES = {}
_ENGINES_LOCK = threading.Lock()

# The connections kept open, as the threads always running in the ORM thread
# pool: each one keeps its page cache (PRAGMA cache_size). Further connections
# are opened when needed and closed after use, without limits, so that no
# transaction waits for a connection.
_POOL_SIZE = 4

# The connections are reused with SQLAlchemy 1.4 and later; with the previous
# versions every session opens its own engine and connection
POOLED = tuple(int(x) for x in sqlalchemy_version.split('.')[:2]) >= (1, 4)

# The writes are verified by triggers with SQLAlchemy 2.0 and later, whose
# pooled connections keep the triggers once installed, and with Python 3.12
# and later, whose sqlite3 module sets the defensive mode of the connections
RESTRICTED = int(sqlalchemy_version.split('.')[0]) >= 2 and sys.version_info >= (3, 12)


SQLITE_DELETE=9
SQLITE_FUNCTION=31
SQLITE_INSERT=18
SQLITE_READ=20
SQLITE_SELECT=21
SQLITE_TRANSACTION=22
SQLITE_UPDATE=23


# The public keys: once set they are not changed, see may_change_key
KEY_COLUMNS = {'internaltip': ['crypto_pub_key', 'crypto_tip_pub_key'],
               'user': ['crypto_pub_key']}

# The public keys stored in the config table
KEY_CONFIG = ['crypto_escrow_pub_key']

# The columns that never change once the row exists, as no code of the
# application writes them but at the creation of the row
FROZEN_COLUMNS = {'internaltip': ['deprecated_crypto_files_pub_key'],
                  'receivertip': ['deprecated_crypto_files_prv_key']}

# The variables of the config table that never change nor are deleted while
# their tenant exists
FROZEN_CONFIG = []


def may_change_key(state, old, new):
    """
    A public key can be set, but not replaced nor removed except within
    allow_key_change: the upgrade of a key, freshly generated, is verified
    with the private key by the rekeying
    """
    return not old or old == new or state['keys']


def may_change_config_key(state, old_tid, old_name, old_value, new_tid, new_name, new_value):
    """
    The public keys stored in the config table are subject to may_change_key.

    The new values are None for a deleted row.
    """
    moved = (old_tid, old_name) != (new_tid, new_name)
    if not moved and old_value == new_value:
        return True

    if old_name in KEY_CONFIG:
        new = '' if moved else json.loads(new_value)
        return may_change_key(state, json.loads(old_value), new)

    return True


def parse_protected_users(value):
    """
    Return the ids in the protected_users variable of a tenant, read as
    db_get_protected_users does: a value that is not a list protects nobody
    """
    try:
        value = json.loads(value or '[]')
    except ValueError:
        return []

    return value if isinstance(value, list) else []


def may_delete_audit_log(state):
    """
    The audit log is never changed; its rows are deleted only within
    allow_audit_log_deletion
    """
    return state['audit']


@contextlib.contextmanager
def _allow(session, permission):
    session.flush()
    state = _connection_state(session.connection())
    if state is not None:
        state[permission] = True

    try:
        yield
        session.flush()
    finally:
        if state is not None:
            state[permission] = False


def allow_key_change(session):
    """
    Allow the writes within the block to replace or remove public keys: to
    be used only where the code verified the change (e.g. with the private
    key)
    """
    return _allow(session, 'keys')


def allow_audit_log_deletion(session):
    """
    Allow the writes within the block to delete rows of the audit log: to be
    used only by the job applying its data retention
    """
    return _allow(session, 'audit')


def _connection_state(connection):
    """
    Return the state of a connection created by get_engine, None for the
    connections of the other engines (e.g. the ones of the migrations)
    """
    return connection.connection.info.get('gl')


def _table_keys(dbapi_connection, table):
    """
    Return the columns of a table, the ones of its primary key and the sets
    of columns identifying a row of it: its primary key and its unique
    constraints

    :param dbapi_connection: The connection, whose state allows the PRAGMAs
    :param table: The name of the table
    """
    info = dbapi_connection.execute('PRAGMA main.table_info("%s")' % table).fetchall()
    columns = [x[1] for x in info]
    primary = [x[1] for x in sorted(info, key=lambda x: x[5]) if x[5]]
    keys = [primary] if primary else []

    for index in dbapi_connection.execute('PRAGMA main.index_list("%s")' % table).fetchall():
        # a partial index does not identify every row
        if index[2] and not index[4]:
            key = [x[2] for x in dbapi_connection.execute('PRAGMA main.index_info("%s")' % index[1])]

            # an index on an expression has no column to compare: no model has one
            if None in key:
                continue

            if key not in keys:
                keys.append(key)

    return columns, primary, keys


def _db_create_triggers(dbapi_connection, state):
    """
    Install on the connection the TEMP triggers verifying the writes that no
    code of the application is to perform: they are not stored in the
    database and are installed once the tables exist.

    Every trigger aborts the statement with 'Forbidden write'; the decisions
    are taken by the functions registered on the connection (see get_engine)
    on the permissions of the connection state.
    """
    tables = {x[0] for x in dbapi_connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not {'auditlog', 'config', 'tenant', 'user'} <= tables:
        return

    statements = []
    trigger_names = set()

    def trigger(name, op, table, condition):
        # IF NOT EXISTS would silently skip a trigger having the name of another one
        assert name not in trigger_names, name
        trigger_names.add(name)
        statements.append('CREATE TEMP TRIGGER IF NOT EXISTS "gl_%s" BEFORE %s ON main."%s" '
                          'WHEN %s BEGIN SELECT RAISE(ABORT, \'Forbidden write\'); END' %
                          (name, op, table, condition))

    # Audit log: its rows are never updated, and are deleted only by the job
    # applying its data retention (allow_audit_log_deletion), also when
    # replaced by INSERT OR REPLACE.
    trigger('auditlog_immutable_update', 'UPDATE', 'auditlog', '1')
    trigger('auditlog_immutable_delete', 'DELETE', 'auditlog', 'NOT gl_may_delete_audit_log()')

    # Protected users: the list of the users that cannot be deleted nor have
    # their password reset is inserted empty with its tenant and goes away
    # with it; it is changed only by gl-admin, with a connection of its own:
    # nothing of the application updates or deletes it.
    trigger('config_protected_users_insert', 'INSERT', 'config',
            "NEW.var_name = 'protected_users' AND CAST(NEW.value AS TEXT) <> '[]'")
    trigger('config_protected_users_update', 'UPDATE', 'config',
            "(OLD.var_name = 'protected_users' OR NEW.var_name = 'protected_users') AND "
            "(OLD.tid IS NOT NEW.tid OR OLD.var_name IS NOT NEW.var_name OR OLD.value IS NOT NEW.value)")
    trigger('config_protected_users_delete', 'DELETE', 'config',
            "OLD.var_name = 'protected_users' AND EXISTS (SELECT 1 FROM main.\"tenant\" WHERE id = OLD.tid)")

    # Public keys: once set, the public key of a user or of a report
    # (KEY_COLUMNS) and the escrow public key of a tenant (KEY_CONFIG) are not
    # replaced nor removed by anyone. The code verifying a change with the
    # private key (e.g. the upgrade of a key) allows it with allow_key_change.
    for table, columns in KEY_COLUMNS.items():
        for column in columns:
            trigger('%s_%s_update' % (table, column), 'UPDATE', table,
                    'OLD."%s" IS NOT NEW."%s" AND NOT gl_may_change_key(OLD."%s", NEW."%s")' %
                    (column, column, column, column))

    names = ', '.join("'%s'" % x for x in KEY_CONFIG)
    trigger('config_key_update', 'UPDATE', 'config',
            '(OLD.var_name IN (%s) OR NEW.var_name IN (%s)) AND '
            'NOT gl_may_change_config_key(OLD.tid, OLD.var_name, OLD.value, NEW.tid, NEW.var_name, NEW.value)' % (names, names))
    trigger('config_key_delete', 'DELETE', 'config',
            'OLD.var_name IN (%s) AND EXISTS (SELECT 1 FROM main."tenant" WHERE id = OLD.tid) AND '
            'NOT gl_may_change_config_key(OLD.tid, OLD.var_name, OLD.value, NULL, NULL, NULL)' % names)

    # Frozen columns and variables: written with the row, not changed after
    for table, columns in FROZEN_COLUMNS.items():
        for column in columns:
            trigger('%s_%s_frozen' % (table, column), 'UPDATE OF "%s"' % column, table,
                    'OLD."%s" IS NOT NEW."%s"' % (column, column))

    if FROZEN_CONFIG:
        frozen = ', '.join("'%s'" % x for x in FROZEN_CONFIG)
        trigger('config_frozen_update', 'UPDATE', 'config',
                '(OLD.var_name IN (%s) OR NEW.var_name IN (%s)) AND '
                '(OLD.tid IS NOT NEW.tid OR OLD.var_name IS NOT NEW.var_name OR OLD.value IS NOT NEW.value)' % (frozen, frozen))
        trigger('config_frozen_delete', 'DELETE', 'config',
                'OLD.var_name IN (%s) AND EXISTS (SELECT 1 FROM main."tenant" WHERE id = OLD.tid)' % frozen)

    # The protected users themselves are deleted only with their tenant
    protected_users = "(SELECT value FROM main.\"config\" WHERE tid = OLD.tid AND var_name = 'protected_users')"
    trigger('user_protected_delete', 'DELETE', 'user',
            'gl_is_protected_user(OLD.id, %s) AND '
            'EXISTS (SELECT 1 FROM main."tenant" WHERE id = OLD.tid)' % protected_users)

    # On every table:
    #
    # - the id of a row and its tenant (tid) never change, so that what refers
    #   to a row by its id (e.g. the list of the protected users) and the
    #   tenant owning it stay valid for as long as the row exists; the other
    #   keys (e.g. the username, the name of a variable) may change;
    #
    # - no code of the application replaces a row (INSERT OR REPLACE, UPDATE OR
    #   REPLACE, ON CONFLICT REPLACE): that deletes the row holding the same
    #   key and puts the new one in its place, without any trigger of the
    #   update firing (e.g. the ones of the public keys). The writes of a key
    #   that another row already holds are refused, whatever the way the
    #   statement resolves the conflict.
    state['ddl'] = True
    try:
        for table in sorted(tables):
            if table.startswith('sqlite_'):
                continue

            columns, primary, keys = _table_keys(dbapi_connection, table)
            if not keys:
                continue

            def held(exclude_old):
                return 'EXISTS (SELECT 1 FROM main."%s" WHERE %s(%s))' % \
                    (table, 'rowid <> OLD.rowid AND ' if exclude_old else '',
                     ' OR '.join('(%s)' % ' AND '.join('"%s" = NEW."%s"' % (c, c) for c in key) for key in keys))

            def quoted(names):
                return ', '.join('"%s"' % c for c in names)

            immutable = [c for c in ['id', 'tid'] if c in columns]
            if immutable:
                trigger('%s_identity_update' % table, 'UPDATE OF %s' % quoted(immutable), table,
                        ' OR '.join('OLD."%s" IS NOT NEW."%s"' % (c, c) for c in immutable))

            trigger('%s_replace_insert' % table, 'INSERT', table, held(False))
            trigger('%s_replace_update' % table, 'UPDATE OF %s' % quoted(sorted({c for key in keys for c in key})), table, held(True))
    finally:
        state['ddl'] = False

    state['ddl'] = True
    try:
        for statement in statements:
            dbapi_connection.execute(statement)
    finally:
        state['ddl'] = False

    state['triggers'] = True


@event.listens_for(Session, 'after_begin')
def _session_after_begin(session, transaction, connection):
    state = _connection_state(connection)
    if state is None:
        return

    state['audit'] = state['keys'] = False

    if RESTRICTED and state['lockdown'] and not state['triggers']:
        _db_create_triggers(connection.connection.dbapi_connection, state)


def make_db_uri(db_file):
    return 'sqlite:////' + db_file


def set_db_uri(db_uri):
    _ORM['db_uri'] = db_uri


def get_db_uri():
    return _ORM['db_uri']


def get_engine(db_uri=None, foreign_keys=True, orm_lockdown=True, pooled=False):
    """
    :param pooled: Keep the connections open to be reused, by any thread
    """
    if db_uri is None:
        db_uri = get_db_uri()

    kwargs = {}
    connect_args = {'timeout': 30}
    if pooled and ':memory:' not in db_uri:
        if sqlite3.threadsafety != 0:
            # A connection is used by a thread at a time; when returned to
            # the pool its transaction is rolled back, releasing its locks
            connect_args['check_same_thread'] = False
            kwargs = {'poolclass': QueuePool, 'pool_size': _POOL_SIZE, 'max_overflow': -1}
        else:
            kwargs = {'poolclass': NullPool}

    engine = create_engine(db_uri, connect_args=connect_args, echo=_ORM['debug'], **kwargs)

    @event.listens_for(engine, "connect")
    def do_connect(conn, connection_record):
        state = connection_record.info['gl'] = {'audit': False, 'ddl': False, 'lockdown': orm_lockdown, 'triggers': False}

        def authorizer_callback(action, table, column, sql_location, ignore):
            # The sequence of the ids is maintained by SQLite alone, also
            # when denied here: no trigger can be put on it, and the id of a
            # deleted tenant would be given to a new one
            if not state['ddl'] and table == 'sqlite_sequence' and \
               action in [SQLITE_DELETE, SQLITE_INSERT, SQLITE_UPDATE]:
                return sqlite3.SQLITE_DENY

            if state['ddl'] or \
               action in [SQLITE_DELETE,
                          SQLITE_INSERT,
                          SQLITE_READ,
                          SQLITE_SELECT,
                          SQLITE_TRANSACTION,
                          SQLITE_UPDATE] or \
               (action == SQLITE_FUNCTION and column in ['count',
                                                         'gl_is_protected_user',
                                                         'gl_may_change_config_key',
                                                         'gl_may_change_key',
                                                         'gl_may_delete_audit_log',
                                                         'length',
                                                         'lower',
                                                         'min',
                                                         'max',
                                                         'substr']):
                return sqlite3.SQLITE_OK
            else:
                return sqlite3.SQLITE_DENY

        conn.execute('PRAGMA journal_mode=DELETE')
        # EXTRA syncs also the removal of the journal: with FULL a power loss may
        # undo the last commit, and the keys of the files are encrypted again
        # for the key of their report just after the commit writing it
        conn.execute('PRAGMA synchronous=EXTRA')
        conn.execute('PRAGMA cache_size=-32000')
        conn.execute('PRAGMA secure_delete=ON')
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute('PRAGMA dqs_ddl=0')
        conn.execute('PRAGMA dqs_dml=0')

        # The rows replaced by INSERT OR REPLACE fire the DELETE triggers
        conn.execute('PRAGMA recursive_triggers=ON')

        if hasattr(conn, 'setconfig'):  # Python 3.12+
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW, False)
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)

        if foreign_keys:
            conn.execute('PRAGMA foreign_keys=ON')

        if orm_lockdown:
            conn.create_function('gl_may_delete_audit_log', 0,
                                 lambda: may_delete_audit_log(state))
            conn.create_function('gl_may_change_key', 2,
                                 lambda old, new: may_change_key(state, old, new))
            conn.create_function('gl_may_change_config_key', 6,
                                 lambda *args: may_change_config_key(state, *args))
            conn.create_function('gl_is_protected_user', 2,
                                 lambda user_id, protected_users: user_id in parse_protected_users(protected_users))
            conn.set_authorizer(authorizer_callback)

    return engine


def db_write_lock(session):
    """
    Acquire the database write lock and discard the data read before.

    pysqlite begins a transaction only at the first write statement, so a
    transaction reading a value and writing data computed from it could
    otherwise work on a value changed meanwhile by another transaction: a
    no-op UPDATE acquires the lock.
    """
    session.flush()
    session.execute(text('UPDATE tenant SET id = id WHERE id = -1'))
    session.expire_all()


def _get_shared_engine(db_uri, foreign_keys):
    key = (db_uri or get_db_uri(), foreign_keys)

    with _ENGINES_LOCK:
        engine = _ENGINES.get(key)
        if engine is None:
            engine = _ENGINES[key] = get_engine(key[0], foreign_keys, pooled=True)

    return engine


def dispose_engines():
    """
    Close the connections kept open by the engines of get_session: to be
    called when the database file is replaced (e.g. by a migration), as the
    open connections would keep using the previous file.
    """
    with _ENGINES_LOCK:
        engines = list(_ENGINES.values())
        _ENGINES.clear()

    for engine in engines:
        engine.dispose()


def get_session(db_uri=None, foreign_keys=True):
    if not POOLED:
        return sessionmaker(bind=get_engine(db_uri, foreign_keys))()

    return sessionmaker(bind=_get_shared_engine(db_uri, foreign_keys))()



def enable_orm_debug():
    _ORM['debug'] = True


def set_thread_pool(thread_pool):
    _ORM['thread_pool'] = thread_pool


def get_thread_pool():
    return _ORM['thread_pool']


def db_add(session, model_class, model_fields):
    obj = model_class(model_fields)
    session.add(obj)
    session.flush()
    return obj


def db_query(session, selector, filter=None):
    if isinstance(selector, tuple):
        q = session.query(*selector)
    else:
        q = session.query(selector)

    if filter is None:
        return q

    if isinstance(filter, tuple):
        return q.filter(*filter)
    else:
        return q.filter(filter)


def db_get(session, selector, filter=None):
    return db_query(session, selector, filter).one()


def db_del(session, selector, filter=None):
    db_query(session, selector, filter).delete(synchronize_session=False)


def db_log(session, **kwargs):
    entry = AuditLog()

    for key, value in kwargs.items():
         setattr(entry, key, value)

    # Imported here: the encryption of the entries reaches the configuration and the reports
    from globaleaks.handlers.auditlog import db_encrypt_log_entry  # noqa: PLC0415
    db_encrypt_log_entry(session, entry)

    session.add(entry)


def db_after_commit(session, function, *args):
    session.info.setdefault('after_commit', []).append((function, args))


class transact:
    """
    Class decorator for managing transactions.
    """

    def __init__(self, method):
        self.method = method
        self.checked = False

    def __get__(self, instance, owner):
        if instance is None:
            return self

        # The instance is bound to the call: kept on the decorator, shared
        # by all the instances, a transaction could run, or be retried, on
        # the instance of a call following it
        return functools.partial(self._call, instance)

    def __call__(self, *args, **kwargs):
        return self._call(None, *args, **kwargs)

    def _check(self):
        """
        Refuse the class methods: a classmethod calls the decorator with
        the class as first argument, that would be taken as the session
        """
        owner = sys.modules.get(getattr(self.method, '__module__', None))
        for name in getattr(self.method, '__qualname__', '').split('.')[:-1]:
            owner = getattr(owner, name, None)

        if inspect.isclass(owner) and \
           isinstance(inspect.getattr_static(owner, self.method.__name__, None), classmethod):
            raise TypeError("%s: transact does not support class methods" % self.method.__qualname__)

        self.checked = True

    def _call(self, instance, *args, **kwargs):
        if not self.checked:
            self._check()

        return self.run(self._wrap, instance, self.method, *args, **kwargs)

    def run(self, function, *args, **kwargs):
        return deferToThreadPool(reactor,
                                 get_thread_pool(),
                                 function,
                                 *args,
                                 **kwargs)

    def _wrap(self, instance, function, *args, **kwargs):
        """
        Wrap provided function calling it inside a thread and
        passing the ORM session to it.
        """
        session = get_session()

        retries = 0

        try:
            while True:
                try:
                    if instance is not None:
                        result = function(instance, session, *args, **kwargs)
                    else:
                        result = function(session, *args, **kwargs)

                    session.commit()
                except OperationalError as e:
                    session.rollback()
                    session.info.pop('after_commit', None)

                    if "database is locked" not in str(e):
                        raise

                    retries += 1

                    if retries >= _ORM_TRANSACTION_RETRIES:
                        raise RuntimeError("Transaction failed with too many retries")

                    time.sleep(0.2 * secrets.SystemRandom().uniform(1, 2 ** retries))
                except Exception:
                    session.rollback()
                    raise
                else:
                    for f, a in session.info.pop('after_commit', []):
                        reactor.callFromThread(f, *a)

                    return result
        finally:
            session.close()


class transact_sync(transact):
    def run(self, function, *args, **kwargs):
        return function(*args, **kwargs)


@transact
def tw(session, f, *args, **kwargs):
    return f(session, *args, **kwargs)
