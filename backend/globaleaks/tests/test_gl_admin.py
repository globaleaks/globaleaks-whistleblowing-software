"""
Tests for gl-admin backup and restore functionality.

These tests verify that the backup/restore logic correctly handles
directory recreation after shutil.rmtree().
"""
import argparse
import contextlib
import importlib.machinery
import io
import os
import shutil
import tarfile
import tempfile
import types

from twisted.internet.defer import inlineCallbacks
from twisted.trial import unittest

from globaleaks import models
from globaleaks.models.config import db_get_protected_users
from globaleaks.orm import allow_key_change, transact, tw
from globaleaks.settings import Settings
from globaleaks.tests import helpers
from globaleaks.utils.crypto import GCE


class TestGLAdminArguments(unittest.TestCase):
    def test_tid_has_a_short_form(self):
        loader = importlib.machinery.SourceFileLoader('gl_admin', os.path.join(Settings.src_path, 'bin', 'gl-admin'))
        gl_admin = types.ModuleType(loader.name)
        loader.exec_module(gl_admin)

        parser = gl_admin.parser
        for command in (['reset-password', 'user'], ['disable-2fa', 'user'], ['getvar', 'name'],
                        ['setvar', 'name', 'value'], ['protect-user', 'user'], ['unprotect-user', 'user'],
                        ['hybrid-status']):
            self.assertEqual(parser.parse_args([command[0], '-t', '3'] + command[1:]).tid, 3)


class TestGLAdminBackupRestore(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        # In a directory of its own: the tests may run in parallel
        self.backup_dir = tempfile.mkdtemp()
        self.backup_file = os.path.join(self.backup_dir, 'test_backup.tar.gz')

    def tearDown(self):
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir)

        shutil.rmtree(self.backup_dir)

    def _create_test_directory_structure(self):
        """Create a directory structure similar to /var/globaleaks"""
        os.makedirs(os.path.join(self.test_dir, 'files'), exist_ok=True)
        os.makedirs(os.path.join(self.test_dir, 'attachments'), exist_ok=True)
        os.makedirs(os.path.join(self.test_dir, 'log'), exist_ok=True)
        os.makedirs(os.path.join(self.test_dir, 'tmp'), exist_ok=True)

        # Create test files
        with open(os.path.join(self.test_dir, 'globaleaks.db'), 'w') as f:
            f.write('test database content')

        with open(os.path.join(self.test_dir, 'files', 'file1.txt'), 'w') as f:
            f.write('test file content')

        with open(os.path.join(self.test_dir, 'attachments', 'attach1.bin'), 'w') as f:
            f.write('test attachment content')

    def _perform_backup(self, workdir, backuppath):
        """Simulate gl-admin backup logic using tarfile"""
        with tarfile.open(backuppath, "w:gz") as tar:
            for item in os.listdir(workdir):
                if item != 'backups':
                    tar.add(os.path.join(workdir, item), arcname=item)

    def _perform_restore(self, workdir, backuppath):
        """Simulate gl-admin restore logic (fixed version with os.makedirs)"""
        shutil.rmtree(workdir)
        os.makedirs(workdir)

        with tarfile.open(backuppath, "r:gz") as tar:
            tar.extractall(path=workdir, filter='data')

    def test_rmtree_removes_directory(self):
        """Test that shutil.rmtree removes the entire directory including root"""
        self._create_test_directory_structure()

        # Verify directory exists before rmtree
        self.assertTrue(os.path.isdir(self.test_dir))

        shutil.rmtree(self.test_dir)

        # Verify directory no longer exists after rmtree
        self.assertFalse(os.path.exists(self.test_dir))

    def test_makedirs_recreates_directory(self):
        """Test that os.makedirs recreates the directory after rmtree"""
        self._create_test_directory_structure()

        shutil.rmtree(self.test_dir)
        self.assertFalse(os.path.exists(self.test_dir))

        os.makedirs(self.test_dir)
        self.assertTrue(os.path.isdir(self.test_dir))

    def test_restore_succeeds_with_makedirs(self):
        """Test that restore succeeds when directory is recreated after rmtree"""
        self._create_test_directory_structure()
        self._perform_backup(self.test_dir, self.backup_file)

        self._perform_restore(self.test_dir, self.backup_file)

        # Verify directory exists
        self.assertTrue(os.path.isdir(self.test_dir))

        # Verify files were restored
        self.assertTrue(os.path.isfile(os.path.join(self.test_dir, 'globaleaks.db')))
        self.assertTrue(os.path.isfile(os.path.join(self.test_dir, 'files', 'file1.txt')))
        self.assertTrue(os.path.isfile(os.path.join(self.test_dir, 'attachments', 'attach1.bin')))

    def test_restore_preserves_file_content(self):
        """Test that restore preserves the original file content"""
        self._create_test_directory_structure()

        # Store original content
        original_db_content = 'test database content'
        original_file_content = 'test file content'

        self._perform_backup(self.test_dir, self.backup_file)
        self._perform_restore(self.test_dir, self.backup_file)

        # Verify content
        with open(os.path.join(self.test_dir, 'globaleaks.db'), 'r') as f:
            self.assertEqual(f.read(), original_db_content)

        with open(os.path.join(self.test_dir, 'files', 'file1.txt'), 'r') as f:
            self.assertEqual(f.read(), original_file_content)

    def test_restore_preserves_directory_structure(self):
        """Test that restore preserves the original directory structure"""
        self._create_test_directory_structure()
        self._perform_backup(self.test_dir, self.backup_file)
        self._perform_restore(self.test_dir, self.backup_file)

        # Verify directory structure
        self.assertTrue(os.path.isdir(os.path.join(self.test_dir, 'files')))
        self.assertTrue(os.path.isdir(os.path.join(self.test_dir, 'attachments')))
        self.assertTrue(os.path.isdir(os.path.join(self.test_dir, 'log')))
        self.assertTrue(os.path.isdir(os.path.join(self.test_dir, 'tmp')))


class GLAdminRunner:
    def run_gl_admin(self, function, **kwargs):
        """
        Run a command of gl-admin, loaded from bin/gl-admin, without signaling the backend
        """
        loader = importlib.machinery.SourceFileLoader('gl_admin', os.path.join(Settings.src_path, 'bin', 'gl-admin'))
        gl_admin = types.ModuleType(loader.name)
        loader.exec_module(gl_admin)
        gl_admin.reset_gl_cache = lambda: None
        gl_admin.args = argparse.Namespace(workdir=Settings.working_path, **kwargs)
        getattr(gl_admin, function)(gl_admin.args)


class TestGLAdminProtectUser(GLAdminRunner, helpers.TestGLWithPopulatedDB):
    @inlineCallbacks
    def test_protect_user_without_the_row(self):
        # The archived database lacks the row of the root tenant, as a
        # database not yet updated at the startup
        self.assertEqual((yield tw(lambda session: session.query(models.Config)
                                                          .filter(models.Config.tid == 1,
                                                                  models.Config.var_name == 'protected_users').count())), 0)

        self.run_gl_admin('protect_user', tid=1, username='admin')
        self.assertEqual((yield tw(db_get_protected_users, 1)), [self.dummy_admin['id']])

        self.run_gl_admin('unprotect_user', tid=1, username='admin')
        self.assertEqual((yield tw(db_get_protected_users, 1)), [])


class TestGLAdminHybridStatus(GLAdminRunner, helpers.TestGLWithPopulatedDB):
    def hybrid_status(self, tid=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_gl_admin('hybrid_status', tid=tid)

        return out.getvalue()

    @inlineCallbacks
    def test_hybrid_status(self):
        if not GCE.is_pq_key(helpers.USER_PUB_KEY):
            raise unittest.SkipTest("ML-KEM not available")

        self.assertIn('All the users have a hybrid key', self.hybrid_status())

        # A user with a legacy key is to log in
        _, legacy_pub_key = helpers.GCE_orig_generate_keypair(pq=False)

        @transact
        def set_legacy_key(session):
            with allow_key_change(session):
                session.query(models.User).filter(models.User.id == self.dummy_receiver_1['id']).one().crypto_pub_key = legacy_pub_key.decode()

        yield set_legacy_key()

        self.assertIn('Tenant 1, users still to log in: receiver1', self.hybrid_status())
        self.assertIn('All the users have a hybrid key', self.hybrid_status(tid=2))

        # A disabled user cannot log in: it is marked as such
        @transact
        def disable(session):
            session.query(models.User).filter(models.User.id == self.dummy_receiver_1['id']).one().enabled = False

        yield disable()

        self.assertIn('Tenant 1, users still to log in: receiver1 (disabled)', self.hybrid_status())

        # A legacy escrow key of the root tenant holds back the keys of the
        # users of every tenant
        @transact
        def set_legacy_escrow_key(session):
            with allow_key_change(session):
                session.query(models.Config).filter(models.Config.tid == 1,
                                                    models.Config.var_name == 'crypto_escrow_pub_key').one().value = legacy_pub_key.decode()

        yield set_legacy_escrow_key()

        self.assertIn('Tenant 1, escrow key still legacy', self.hybrid_status(tid=2))

        # A tenant without escrow key has none to upgrade
        @transact
        def disable_escrow_key(session, tid):
            with allow_key_change(session):
                session.query(models.Config).filter(models.Config.tid == tid,
                                                    models.Config.var_name == 'crypto_escrow_pub_key').one().value = ''

        yield disable_escrow_key(1)

        self.assertNotIn('escrow key still legacy', self.hybrid_status(tid=2))
