import os
import sqlite3

from types import SimpleNamespace

from twisted.internet import reactor
from twisted.internet.defer import DeferredLock, gatherResults, inlineCallbacks
from twisted.internet.task import deferLater

from globaleaks import models, sessions
from globaleaks.handlers import recipient
from globaleaks.handlers.admin.user import create_user
from globaleaks.handlers.recipient import rtip
from globaleaks.orm import transact
from globaleaks.sessions import Sessions
from globaleaks.settings import Settings
from globaleaks.utils.crypto import GCE, sha256
from globaleaks.rest import errors
from globaleaks.tests import helpers
from globaleaks.utils import websocket


def granter(user_id):
    """
    The session of a recipient allowed to grant and revoke the access to the reports
    """
    return SimpleNamespace(user_id=user_id, permissions=SimpleNamespace(can_grant_access_to_reports=True))


class TestTipsCollection(helpers.TestHandlerWithPopulatedDB):
    _handler = recipient.TipsCollection

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()

    @inlineCallbacks
    def test_get(self):
        handler = self.request(user_id=self.dummy_receiver_1['id'], role='receiver')
        rtips = yield handler.get()
        for idx in range(len(rtips)):
            self.assertEqual(rtips[idx]['receiver_count'], 2)

    @inlineCallbacks
    def test_get_with_time_interval(self):
        handler = self.request(user_id=self.dummy_receiver_1['id'], role='receiver',
                               args={b'updated_after': [b'0'], b'updated_before': [b'32503680000']})
        rtips = yield handler.get()
        self.assertEqual(len(rtips), self.population_of_submissions)

        handler = self.request(user_id=self.dummy_receiver_1['id'], role='receiver',
                               args={b'updated_before': [b'1']})
        rtips = yield handler.get()
        self.assertEqual(len(rtips), 0)

    @inlineCallbacks
    def test_get_refuses_an_invalid_time_interval(self):
        for arg in (b'updated_after', b'updated_before'):
            for value in (b'abc', b'', b'1.5', b'99999999999999999999', b'-99999999999999999999'):
                handler = self.request(user_id=self.dummy_receiver_1['id'], role='receiver', args={arg: [value]})
                yield self.assertFailure(handler.get(), errors.InputValidationError)

    @inlineCallbacks
    def list_tips(self, handler):
        rtips = yield handler.get()
        return {tip['id']: tip for tip in rtips}

    @inlineCallbacks
    def test_get_lists_the_label_and_not_the_answers(self):
        receiver_id = self.dummy_receiver_1['id']

        tips = yield self.list_tips(self.request(user_id=receiver_id, role='receiver'))
        itip_id = list(tips)[0]
        yield rtip.set_internaltip_variable(1, receiver_id, itip_id, 'label', 'a label', helpers.USER_PRV_KEY)

        tips = yield self.list_tips(self.request(user_id=receiver_id, role='receiver'))
        self.assertEqual(tips[itip_id]['label'], 'a label')
        for tip in tips.values():
            self.assertNotIn('answers', tip)

    @transact
    def allow_to_grant_access(self, session, user_id):
        session.query(models.User).filter(models.User.id == user_id).one().can_grant_access_to_reports = True

    @inlineCallbacks
    def test_get_lists_the_reports_of_the_channel_not_accessible_without_their_label(self):
        # On a channel whose recipients are not selected by the whistleblower
        # a recipient whose access has been revoked still sees the report
        # listed, without its label and without opening its key
        receiver_id, other_id = self.dummy_receiver_1['id'], self.dummy_receiver_2['id']
        yield self.allow_to_grant_access(receiver_id)

        tips = yield self.list_tips(self.request(user_id=receiver_id, role='receiver'))
        itip_id = list(tips)[0]
        yield rtip.set_internaltip_variable(1, receiver_id, itip_id, 'label', 'a label', helpers.USER_PRV_KEY)
        yield rtip.revoke_tip_access(1, granter(receiver_id), itip_id, other_id)

        opened = []
        open_tip_keys = recipient.open_tip_keys

        def spy(user_key, cache, rows, *args):
            opened.extend(x[0] for x in rows)
            return open_tip_keys(user_key, cache, rows, *args)

        self.patch(recipient, 'open_tip_keys', spy)
        tips = yield self.list_tips(self.request(user_id=other_id, role='receiver'))

        self.assertFalse(tips[itip_id]['accessible'])
        self.assertEqual(tips[itip_id]['label'], '')
        self.assertNotIn(itip_id, opened)
        self.assertTrue(opened)
        self.assertTrue(all(tip['accessible'] for x, tip in tips.items() if x != itip_id))

        # Nor it is found by its search, that would tell its content
        for user_id, found in [(other_id, []), (receiver_id, [itip_id])]:
            handler = self.request({'term': 'a label'}, user_id=user_id, role='receiver', handler_cls=recipient.TipsSearch)
            self.assertEqual((yield handler.post()), found)

    @inlineCallbacks
    def test_get_keeps_the_keys_of_the_reports_for_the_session(self):
        receiver_id = self.dummy_receiver_1['id']

        handler = self.request(user_id=receiver_id, role='receiver')
        tips = yield self.list_tips(handler)
        itip_id = list(tips)[0]
        yield rtip.set_internaltip_variable(1, receiver_id, itip_id, 'label', 'a label', helpers.USER_PRV_KEY)

        # The keys opened by the first list are kept in a file encrypted with
        # a key derived from the id of the session, that is not in the file,
        # on the ramdisk: never written to the disk
        session_id = handler.session_id_cleartext
        path = sessions._tip_keys_path(sha256(session_id))
        self.assertEqual(os.path.dirname(path), self.state.settings.ramdisk_path)
        with open(path, 'rb') as f:
            data = f.read()
        self.assertNotIn(session_id.encode(), data)
        self.assertNotIn(receiver_id, path)

        kept = Sessions.load_tip_keys(session_id)
        for report_id in kept:
            self.assertNotIn(report_id.encode(), data)
        self.assertEqual(len(kept), len(tips))
        self.assertEqual(Sessions.load_tip_keys('01' * 32), {})

        # and used by the following lists, that open none with the user key
        opened = []
        decryptor = GCE.asymmetric_decryptor_b64
        self.patch(GCE, 'asymmetric_decryptor_b64', lambda key: opened.append(key) or decryptor(key))

        tips = yield self.list_tips(handler)
        self.assertEqual(tips[itip_id]['label'], 'a label')
        self.assertEqual(opened, [])

        # A key not opened from the current copy is not used: it is opened again
        report_ids = list(kept)
        Sessions.store_tip_keys(session_id, {**kept, report_ids[1]: ('another copy', b'another key')})
        yield self.list_tips(handler)
        self.assertEqual(len(opened), 1)
        self.assertEqual(Sessions.load_tip_keys(session_id), kept)

        # The keys of the reports not anymore accessible are not kept
        Sessions.store_tip_keys(session_id, {**kept, 'removed': ('a copy', b'a key')})
        yield self.list_tips(handler)
        self.assertEqual(Sessions.load_tip_keys(session_id), kept)

        # The file ends with the session
        del Sessions[sha256(session_id)]
        self.assertFalse(os.path.exists(path))

    @inlineCallbacks
    def test_revocation_removes_the_keys_kept_by_the_user(self):
        receiver_id = self.dummy_receiver_2['id']

        handler = self.request(user_id=receiver_id, role='receiver')
        tips = yield self.list_tips(handler)
        path = sessions._tip_keys_path(sha256(handler.session_id_cleartext))
        self.assertTrue(os.path.exists(path))

        # They are removed once the revocation is committed: a listing reading
        # the database before would keep them again
        accesses = []
        remove_tip_keys = Sessions.remove_tip_keys

        def check_committed(user_id):
            connection = sqlite3.connect(Settings.db_file_path)
            accesses.append(connection.execute("SELECT COUNT(*) FROM receivertip WHERE receiver_id = ?", (user_id,)).fetchone()[0])
            connection.close()
            remove_tip_keys(user_id)

        self.patch(Sessions, 'remove_tip_keys', check_committed)

        yield rtip.revoke_tip_access(1, granter(self.dummy_receiver_1['id']), list(tips)[0], receiver_id)
        self.assertEqual(accesses, [len(tips) - 1])
        self.assertFalse(os.path.exists(path))

    @inlineCallbacks
    def test_keys_opened_before_a_revocation_or_the_end_of_the_session_are_not_kept(self):
        # A listing reads the database, the access is revoked, then the listing
        # stores the keys it opened: they are not to be written back
        receiver_id = self.dummy_receiver_2['id']

        handler = self.request(user_id=receiver_id, role='receiver')
        tips = yield self.list_tips(handler)
        path = sessions._tip_keys_path(sha256(handler.session_id_cleartext))
        entries = Sessions.load_tip_keys(handler.session_id_cleartext)
        self.assertTrue(entries)

        yield handler.load_tip_keys()
        yield rtip.revoke_tip_access(1, granter(self.dummy_receiver_1['id']), list(tips)[0], receiver_id)
        yield handler.store_tip_keys(entries)
        self.assertFalse(os.path.exists(path))

        # Later listings keep them again
        yield self.list_tips(handler)
        self.assertTrue(os.path.exists(path))

        # The same for a session ended meanwhile
        yield handler.load_tip_keys()
        del Sessions[handler.session.id]
        yield handler.store_tip_keys(entries)
        self.assertFalse(os.path.exists(path))


class TestTipsSearch(helpers.TestHandlerWithPopulatedDB):
    _handler = recipient.TipsSearch

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()

    @inlineCallbacks
    def search(self, receiver_id, term):
        handler = self.request({'term': term}, user_id=receiver_id, role='receiver')
        ret = yield handler.post()
        return ret

    @inlineCallbacks
    def read_answers(self, receiver_id, itip_id):
        tip, tip_prv_key = yield rtip.get_rtip(1, receiver_id, itip_id, 'en')
        tip = rtip.decrypt_tip(helpers.USER_PRV_KEY, tip_prv_key, tip)
        return tip['questionnaires'][0]['answers']

    @staticmethod
    def find_answer(answers):
        for field_id, entries in answers.items():
            for entry in entries:
                value = entry.get('value')
                if isinstance(value, str) and len(value) > 8:
                    return field_id, entry['index'], value
        return None, None, None

    @inlineCallbacks
    def test_search_finds_the_label_and_the_answers(self):
        receiver_id = self.dummy_receiver_1['id']
        itip_id = (yield self.get_rtips())[0]['id']

        yield rtip.set_internaltip_variable(1, receiver_id, itip_id, 'label', 'Searched Label', helpers.USER_PRV_KEY)
        self.assertEqual((yield self.search(receiver_id, ' searched label ')), [itip_id])

        _, _, value = self.find_answer((yield self.read_answers(receiver_id, itip_id)))
        self.assertIn(itip_id, (yield self.search(receiver_id, value.upper())))

        self.assertEqual((yield self.search(receiver_id, 'not present anywhere')), [])

    @inlineCallbacks
    def test_search_does_not_find_masked_contents(self):
        # A content masked to a recipient is not found by its search: the
        # search would otherwise tell what the mask hides
        receiver_id = self.dummy_receiver_1['id']
        itip_id = (yield self.get_rtips())[0]['id']

        answers = yield self.read_answers(receiver_id, itip_id)
        _, _, value = self.find_answer(answers)

        # Every answer containing the value is masked
        def entries(answers):
            for field_id, items in answers.items():
                if not isinstance(items, list):
                    continue
                for item in items:
                    if isinstance(item.get('value'), str) and value in item['value']:
                        yield field_id, item['index'], len(item['value'])
                    elif 'value' not in item:
                        yield from entries(item)

        for field_id, index, length in list(entries(answers)):
            yield self.add_redaction(itip_id, field_id, [{'start': 0, 'end': length}], index)

        # A recipient bypassing the masks finds it
        self.assertIn(itip_id, (yield self.search(receiver_id, value)))

        yield self.set_redaction_privileges(receiver_id, False)
        self.assertNotIn(itip_id, (yield self.search(receiver_id, value)))

    @inlineCallbacks
    def test_search_refuses_invalid_terms(self):
        for term in ('', '   ', 'x' * (recipient.MAX_SEARCH_TERM_LENGTH + 1)):
            yield self.assertFailure(self.search(self.dummy_receiver_1['id'], term), errors.InputValidationError)

    @inlineCallbacks
    def test_searches_of_a_user_are_run_one_at_a_time(self):
        receiver_id = self.dummy_receiver_1['id']

        # A search in progress
        lock = recipient.TipsSearch.locks.setdefault(receiver_id, DeferredLock())
        yield lock.acquire()

        # The following ones wait for it, up to MAX_WAITING_SEARCHES
        waiting = [self.search(receiver_id, 'term') for _ in range(recipient.MAX_WAITING_SEARCHES)]
        self.assertTrue(all(not d.called for d in waiting))
        yield self.assertFailure(self.search(receiver_id, 'term'), errors.ForbiddenOperation)

        # and are run once it is over, one after the other
        lock.release()
        for found in (yield gatherResults(waiting)):
            self.assertEqual(found, [])

        self.assertNotIn(receiver_id, recipient.TipsSearch.locks)


@transact
def reports_held_by(session, receiver_id):
    return {rtip.internaltip_id for rtip in session.query(models.ReceiverTip)
                                                    .filter(models.ReceiverTip.receiver_id == receiver_id)}


@transact
def audit_entries(session, type):
    return session.query(models.AuditLog).filter(models.AuditLog.type == type).count()


@transact
def give_dummy_keys(session, user_id):
    user = session.get(models.User, user_id)
    user.salt = helpers.VALID_SALT
    user.hash = helpers.VALID_HASH
    user.crypto_prv_key = helpers.USER_PRV_KEY_ENC
    user.crypto_pub_key = helpers.USER_PUB_KEY
    user.crypto_bkp_key = helpers.USER_BKP_KEY
    user.crypto_rec_key = helpers.USER_REC_KEY


class TestOperations(helpers.TestHandlerWithPopulatedDB):
    """
    Access to many reports at once is granted and revoked from the list
    """
    _handler = recipient.Operations

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()

        self.newcomer = yield create_user(1, None, self.get_dummy_receiver('newcomer'), 'en')
        yield give_dummy_keys(self.newcomer['id'])

        self.report_ids = [rtip['id'] for rtip in (yield self.get_rtips())]

    def operate(self, operation, can_grant=True):
        return self.request({'operation': operation,
                             'args': {'rtips': self.report_ids, 'receiver': self.newcomer['id']}},
                            role='receiver', permissions={'can_grant_access_to_reports': can_grant}).put()

    @inlineCallbacks
    def test_access_is_granted_to_every_report_listed(self):
        yield self.operate('grant')

        self.assertEqual((yield reports_held_by(self.newcomer['id'])), set(self.report_ids))
        self.assertEqual((yield audit_entries('grant_access')), len(self.report_ids))

    @inlineCallbacks
    def test_access_is_revoked_from_every_report_listed(self):
        yield self.operate('grant')
        yield self.operate('revoke')

        self.assertEqual((yield reports_held_by(self.newcomer['id'])), set())
        self.assertEqual((yield audit_entries('revoke_access')), len(self.report_ids))

    @inlineCallbacks
    def test_operations_are_pushed_to_the_recipient(self):
        events = []
        self.patch(websocket, 'notify', lambda user_ids, event, _: events.append((self.newcomer['id'] in user_ids, event['id'])))

        for operation in ['grant', 'revoke']:
            events.clear()
            yield self.operate(operation)
            yield deferLater(reactor, 0, lambda: None)
            self.assertEqual(set(events), {(True, x) for x in self.report_ids})

    @inlineCallbacks
    def test_nothing_is_granted_without_the_permission(self):
        yield self.assertFailure(self.operate('grant', can_grant=False),
                                 errors.ForbiddenOperation)

        self.assertEqual((yield reports_held_by(self.newcomer['id'])), set())

    @inlineCallbacks
    def test_an_operation_that_is_not_offered_is_refused(self):
        yield self.assertFailure(self.operate('transfer'), errors.ForbiddenOperation)
