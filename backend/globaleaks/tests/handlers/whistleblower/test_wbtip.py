import sqlite3

from sqlalchemy.exc import OperationalError
from twisted.internet import reactor
from twisted.internet.defer import DeferredList, inlineCallbacks
from twisted.internet.task import deferLater

from globaleaks import models, orm, rekeying
from globaleaks.handlers import auth
from globaleaks.handlers.whistleblower import wbtip
from globaleaks.jobs.delivery import Delivery
from globaleaks.orm import transact
from globaleaks.rest import errors
from globaleaks.settings import Settings
from globaleaks.tests import helpers
from globaleaks.tests.helpers import VALID_SALT
from globaleaks.utils import crypto
from globaleaks.utils.crypto import GCE
from globaleaks.tests.handlers.recipient.test_rtip import count_content_comments


class TestWBTipInstance(helpers.TestHandlerWithPopulatedDB):
    _handler = wbtip.WBTipInstance

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()

    @inlineCallbacks
    def test_get(self):
        wbtips_desc = yield self.get_wbtips()
        for wbtip_desc in wbtips_desc:
            handler = self.request(role='whistleblower', user_id=wbtip_desc['id'])

            yield handler.get()

    @inlineCallbacks
    def test_questionnaire_hashes(self):
        # The hashes are sealed to the report as the answers they attest are,
        # so they are read on the report as it is delivered to its holder
        wbtips_desc = yield self.get_wbtips()
        for wbtip_desc in wbtips_desc:
            handler = self.request(role='whistleblower', user_id=wbtip_desc['id'])

            self.verify_questionnaire_hashes((yield handler.get()))


class TestWBTipCommentCollection(helpers.TestHandlerWithPopulatedDB):
    _handler = wbtip.WBTipCommentCollection

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()

    @inlineCallbacks
    def test_post(self):
        body = {
            'content': "can you provide an evidence of what you are telling?",
            'visibility': "internal"
        }

        content = yield count_content_comments()

        wbtips_desc = yield self.get_wbtips()
        for wbtip_desc in wbtips_desc:
            handler = self.request(body, role='whistleblower', user_id=wbtip_desc['id'])

            yield handler.post()

        # The comments are encrypted with the content key of the report
        if crypto.PQ_ENABLED:
            self.assertEqual((yield count_content_comments()), content + len(wbtips_desc))


class TestWhistleblowerFileDownload(helpers.TestHandlerWithPopulatedDB):
    _handler = wbtip.WhistleblowerFileDownload

    @inlineCallbacks
    def test_get(self):
        yield self.perform_minimal_submission_actions()
        yield Delivery().run()

        wbtip_descs = yield self.get_wbtips()
        for wbtip_desc in wbtip_descs:
            wbfile_ids = yield self.get_ifiles_by_wbtip_id(wbtip_desc['id'])
            for wbfile_id in wbfile_ids:
                handler = self.request(role='whistleblower', user_id=wbtip_desc['id'])
                yield handler.get(wbfile_id)
                self.assertNotEqual(handler.request.getResponseBody(), '')

    @inlineCallbacks
    def test_the_keys_of_the_files_are_not_upgraded_while_they_are_read(self):
        # A key of the files upgraded while a download has read the old one
        # would leave the download unable to decrypt the file
        yield self.perform_minimal_submission_actions()
        yield Delivery().run()

        wbtip_desc = (yield self.get_wbtips())[0]
        wbfile_id = (yield self.get_ifiles_by_wbtip_id(wbtip_desc['id']))[0]

        in_use = []
        open_tip_file = wbtip.open_tip_file
        self.patch(wbtip, 'open_tip_file', lambda *args: (in_use.append(rekeying._tip_files_in_use(wbtip_desc['id'])),
                                                           open_tip_file(*args))[1])

        yield self.request(role='whistleblower', user_id=wbtip_desc['id']).get(wbfile_id)

        self.assertEqual(in_use, [True])
        self.assertFalse(rekeying.files_in_use)


class WBTipIdentityHandler(helpers.TestHandlerWithPopulatedDB):
    _handler = wbtip.WBTipIdentityHandler

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()

    @transact
    def get_whistleblower_identity_field_id(self, session, context_id):
        context = session.query(models.Context) \
                         .filter(models.Context.id == context_id).one()

        field = session.query(models.Field) \
                       .filter(models.Field.template_id == 'whistleblower_identity',
                               models.Field.step_id == models.Step.id,
                               models.Step.questionnaire_id == context.questionnaire_id).one()

        return field.id

    @inlineCallbacks
    def test_post(self):
        identity_field_id = yield self.get_whistleblower_identity_field_id(self.dummyContext['id'])

        body = {
          'identity_field_id': identity_field_id,
          'identity_field_answers': {}
        }

        wbtips_desc = yield self.get_wbtips()
        for wbtip_desc in wbtips_desc:
            handler = self.request(body, role='whistleblower', user_id=wbtip_desc['id'])

            yield handler.post()

    @inlineCallbacks
    def test_post_with_deeply_nested_answers_is_pruned(self):
        # A modified client cannot persist identity answers nested beyond the
        # questionnaire schema: such a report would later exhaust the recursion
        # limit when an assigned recipient opens, exports or redacts it. The
        # schema-driven traversal drops the nested payload (the identity field is
        # not a child of itself) so the operation succeeds carrying no such data,
        # without ever recursing to the attacker-controlled depth.
        identity_field_id = yield self.get_whistleblower_identity_field_id(self.dummyContext['id'])

        body = {
          'identity_field_id': identity_field_id,
          'identity_field_answers': helpers.forge_nested_answers(identity_field_id)
        }

        wbtips_desc = yield self.get_wbtips()
        for wbtip_desc in wbtips_desc:
            handler = self.request(body, role='whistleblower', user_id=wbtip_desc['id'])
            yield handler.post()


class TestWBTipAdditionalQuestionnaire(helpers.TestHandlerWithPopulatedDB):
    _handler = wbtip.WBTipAdditionalQuestionnaire

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()
        # Enable an additional questionnaire on the context reusing the main
        # questionnaire schema so that the fill-form endpoint stores answers.
        yield self.set_additional_questionnaire(self.dummyContext['id'],
                                                self.dummyContext['questionnaire_id'])

    @transact
    def set_additional_questionnaire(self, session, context_id, questionnaire_id):
        session.query(models.Context) \
               .filter(models.Context.id == context_id) \
               .update({'additional_questionnaire_id': questionnaire_id})

    @inlineCallbacks
    def test_post(self):
        answers = yield self.fill_random_answers(self.dummyContext['questionnaire_id'])

        body = {
          'cmd': 'fill',
          'answers': answers
        }

        wbtips_desc = yield self.get_wbtips()
        for wbtip_desc in wbtips_desc:
            handler = self.request(body, role='whistleblower', user_id=wbtip_desc['id'])
            yield handler.post()

    @inlineCallbacks
    def test_post_with_deeply_nested_answers_is_pruned(self):
        # A modified client cannot persist answers nested beyond the
        # questionnaire schema: such a report would later exhaust the recursion
        # limit when an assigned recipient opens, exports or redacts it. The
        # schema-driven traversal drops the nested payload at the first level
        # (the forged field is not defined there) so the operation succeeds
        # carrying no such data, without recursing to the attacker depth.
        body = {
          'cmd': 'fill',
          'answers': helpers.forge_nested_answers('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')
        }

        wbtips_desc = yield self.get_wbtips()
        for wbtip_desc in wbtips_desc:
            handler = self.request(body, role='whistleblower', user_id=wbtip_desc['id'])
            yield handler.post()


class TestOperationChangeReceipt(helpers.TestHandlerWithPopulatedDB):
    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()
        self.wbtip_desc = (yield self.get_wbtips())[0]

        # Reports created in server-hashed mode use the client-derived format:
        # keep the tenant in server-hashed mode with a legacy report
        if self.wb_legacy_receipt_seed:
            yield self.mock_whistleblower_legacy_receipt_mode()

    @inlineCallbacks
    def test_put(self):
        old_receipt = self.dummySubmission['receipt']
        new_receipt = '1234123412341234'

        if self.clientside_hashing:
            new_receipt_for_server = GCE.derive_key(new_receipt, VALID_SALT)
        else:
            new_receipt_for_server = new_receipt

        # 1. Verify the old receipt works
        self._handler = auth.ReceiptAuthHandler

        handler = self.request({
            'receipt': old_receipt
        })

        response = yield handler.post()
        self.assertTrue('id' in response)

        # 2. Change the receipt
        self._handler = wbtip.Operations

        body = {
          'operation': 'change_receipt',
          'args': {
              'receipt': new_receipt_for_server
          }
        }

        handler = self.request(body, role='whistleblower', user_id=self.wbtip_desc['id'])
        yield handler.put()

        # 3. Verify the new receipt works
        self._handler = auth.ReceiptAuthHandler
        handler = self.request({
            'receipt': new_receipt_for_server
        })

        response = yield handler.post()
        self.assertTrue('id' in response)


class TestOperationChangeReceiptServersideHashing(TestOperationChangeReceipt):
    clientside_hashing = False
    wb_legacy_receipt_seed = True

    @inlineCallbacks
    def test_report_deleted_during_the_derivation_of_the_key_of_the_receipt(self):
        def db_write_lock(session):
            connection = sqlite3.connect(Settings.db_file_path)
            connection.execute("DELETE FROM internaltip WHERE id = ?", (self.wbtip_desc['id'],))
            connection.commit()
            connection.close()

            orm.db_write_lock(session)

        self.patch(wbtip, 'db_write_lock', db_write_lock)

        self.assertIsNone((yield wbtip.change_receipt(self.wbtip_desc['id'], '', '1234123412341234')))

    @inlineCallbacks
    def test_receipt_key_is_derived_before_the_lock_and_once_for_the_attempts_of_a_transaction(self):
        """
        The derivation of the key of a receipt, taking seconds, is performed
        before taking the write lock and is not repeated by the attempts
        following the first one of a transaction
        """
        calls = []
        derive_key = GCE.derive_key

        def counted_derive_key(*args):
            calls.append('derive')
            return derive_key(*args)

        def db_write_lock(session):
            calls.append('lock')
            if calls.count('lock') == 1:
                raise OperationalError('', [], Exception('database is locked'))

            orm.db_write_lock(session)

        self.patch(GCE, 'derive_key', counted_derive_key)
        self.patch(wbtip, 'db_write_lock', db_write_lock)

        self._handler = wbtip.Operations
        body = {'operation': 'change_receipt', 'args': {'receipt': '1234123412341234'}}
        yield self.request(body, role='whistleblower', user_id=self.wbtip_desc['id']).put()

        self.assertEqual(calls, ['derive', 'lock', 'lock'])

    @inlineCallbacks
    def test_the_change_of_a_receipt_is_derived_only_for_a_report_and_one_at_a_time(self):
        """
        The derivation of the key of a new receipt, on the thread shared with
        the logins of every tenant, is refused to a session without a report
        and to a session with one change already pending, and as a login
        beyond the pending derivations
        """
        calls = []
        self.patch(GCE, 'derive_key', lambda *args: calls.append(args))

        self._handler = wbtip.Operations
        body = {'operation': 'change_receipt', 'args': {'receipt': '1234123412341234'}}

        # A session of a report still to be submitted
        handler = self.request(body, role='whistleblower', user_id='5b1c8b0e-7c39-4d4c-a4a3-2b4c0e6a5f01')
        yield self.assertFailure(handler.put(), errors.ForbiddenOperation)

        # A session with a change pending
        handler = self.request(body, role='whistleblower', user_id=self.wbtip_desc['id'])
        handler.session.properties['receipt_change_pending'] = True
        yield self.assertFailure(handler.put(), errors.ForbiddenOperation)

        # The derivations pending as many as refuse a login
        self.patch(auth, 'legacy_kdf_pending', auth.LEGACY_KDF_MAX_PENDING)
        handler = self.request(body, role='whistleblower', user_id=self.wbtip_desc['id'])
        yield self.assertFailure(handler.put(), errors.ForbiddenOperation)
        self.assertNotIn('receipt_change_pending', handler.session.properties)

        self.assertEqual(calls, [])

    @inlineCallbacks
    def test_the_changes_of_a_receipt_sent_together_are_derived_once(self):
        derivations = []

        def legacy_derive_receipt_keys(tid, receipt, refusable=False):
            derivations.append(receipt)
            return deferLater(reactor, 0.1, lambda: {})

        self.patch(wbtip, 'legacy_derive_receipt_keys', legacy_derive_receipt_keys)

        self._handler = wbtip.Operations
        body = {'operation': 'change_receipt', 'args': {'receipt': '1234123412341234'}}

        # Two requests of the same session
        first = self.request(body, role='whistleblower', user_id=self.wbtip_desc['id'])
        second = self.request(body, role='whistleblower', user_id=self.wbtip_desc['id'])
        second.session.properties = first.session.properties

        results = yield DeferredList([first.put(), second.put()], consumeErrors=True)

        self.assertEqual(len(derivations), 1)
        self.assertTrue(any(not ok and r.check(errors.ForbiddenOperation) for ok, r in results))
        self.assertNotIn('receipt_change_pending', first.session.properties)
