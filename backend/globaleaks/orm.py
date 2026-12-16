import secrets
import time
import sqlite3

from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from twisted.internet import reactor
from twisted.internet.threads import deferToThreadPool

from globaleaks.models import AuditLog


_ORM = {
    'debug': False,
    'db_uri': "sqlite:///:memory:",
    'thread_pool': None
}

_ORM_TRANSACTION_RETRIES = 20


SQLITE_DELETE=9
SQLITE_FUNCTION=31
SQLITE_INSERT=18
SQLITE_READ=20
SQLITE_SELECT=21
SQLITE_TRANSACTION=22
SQLITE_UPDATE=23


def make_db_uri(db_file):
    return 'sqlite:////' + db_file


def set_db_uri(db_uri):
    _ORM['db_uri'] = db_uri


def get_db_uri():
    return _ORM['db_uri']


def get_engine(db_uri=None, foreign_keys=True, orm_lockdown=True):
    if db_uri is None:
        db_uri = get_db_uri()

    engine = create_engine(db_uri, connect_args={'timeout': 30}, echo=_ORM['debug'])

    def authorizer_callback(action, table, column, sql_location, ignore):
        if action in [SQLITE_DELETE,
                      SQLITE_INSERT,
                      SQLITE_READ,
                      SQLITE_SELECT,
                      SQLITE_TRANSACTION,
                      SQLITE_UPDATE] or \
           (action == SQLITE_FUNCTION and column in ['count',
                                                     'length',
                                                     'lower',
                                                     'min',
                                                     'max',
                                                     'substr']):
            return sqlite3.SQLITE_OK
        else:
            return sqlite3.SQLITE_DENY

    @event.listens_for(engine, "connect")
    def do_connect(conn, connection_record):
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('PRAGMA synchronous=FULL')
        conn.execute('PRAGMA cache_size=-32000')
        conn.execute('PRAGMA secure_delete=ON')
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute('PRAGMA dqs_ddl=0')
        conn.execute('PRAGMA dqs_dml=0')

        if hasattr(conn, 'setconfig'):  # Python 3.12+
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW, False)
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)

        if foreign_keys:
            conn.execute('PRAGMA foreign_keys=ON')

        if orm_lockdown:
            conn.set_authorizer(authorizer_callback)

    return engine


def get_session(db_uri=None, foreign_keys=True):
    return sessionmaker(bind=get_engine(db_uri, foreign_keys))()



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

    session.add(entry)


def db_after_commit(session, function, *args):
    session.info.setdefault('after_commit', []).append((function, args))


class transact:
    """
    Class decorator for managing transactions.
    """

    def __init__(self, method):
        self.method = method
        self.instance = None

    def __get__(self, instance, owner):
        self.instance = instance
        return self

    def __call__(self, *args, **kwargs):
        return self.run(self._wrap, self.method, *args, **kwargs)

    def run(self, function, *args, **kwargs):
        return deferToThreadPool(reactor,
                                 get_thread_pool(),
                                 function,
                                 *args,
                                 **kwargs)

    def _wrap(self, function, *args, **kwargs):
        """
        Wrap provided function calling it inside a thread and
        passing the ORM session to it.
        """
        session = get_session()

        retries = 0

        try:
            while True:
                try:
                    if self.instance:
                        result = function(self.instance, session, *args, **kwargs)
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
