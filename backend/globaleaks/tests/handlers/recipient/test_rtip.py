import time
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4
from sqlalchemy.orm.exc import NoResultFound
from twisted.internet.defer import inlineCallbacks, succeed
from nacl.encoding import Base64Encoder
from twisted.trial import unittest

from globaleaks import models
from globaleaks.handlers import base, custodian
from globaleaks.handlers.recipient import rtip
from globaleaks.handlers.whistleblower import wbtip
from globaleaks.jobs.delivery import Delivery
from globaleaks.models.config import db_set_config_variable
from globaleaks.orm import allow_key_change, transact
from globaleaks.rest import errors
from globaleaks.state import State
from globaleaks.tests import helpers
from globaleaks.utils import crypto
from globaleaks.utils.crypto import GCE
from globaleaks.utils.utility import datetime_never, datetime_now


def redactor(user_id):
    """
    The session of a recipient allowed to mask and to redact the content of the reports
    """
    return SimpleNamespace(user_id=user_id, cc=helpers.USER_PRV_KEY,
                           permissions=SimpleNamespace(can_mask_information=True, can_redact_information=True))


@transact
def count_content_comments(session):
    """
    Count the comments encrypted with the content key of the report
    """
    return sum(1 for x in session.query(models.Comment.content)
               if GCE.is_content_ciphertext(Base64Encoder.decode(x[0].encode())))


@transact
def set_contexts_timetolive(session, ttl):
    session.query(models.Context).update({'tip_timetolive': ttl})


@transact
def create_substatus(session, submissionstatus_id):
    substatus = models.SubmissionSubStatus()
    substatus.tid = 1
    substatus.submissionstatus_id = submissionstatus_id
    substatus.label = {'en': 'Test'}
    substatus.order = 0
    session.add(substatus)
    session.flush()
    return substatus.id


@transact
def set_context_additional_questionnaires(session, context_id, questionnaire_ids):
    session.query(models.ContextAdditionalQuestionnaire) \
           .filter(models.ContextAdditionalQuestionnaire.context_id == context_id).delete()

    for questionnaire_id in questionnaire_ids:
        session.add(models.ContextAdditionalQuestionnaire({'context_id': context_id,
                                                           'questionnaire_id': questionnaire_id}))


@transact
def close_reports(session):
    session.query(models.InternalTip).update({'status': 'closed'})


@transact
def record_answers(session, itip_id, questionnaire_id):
    """
    Record on a report the answers it gave to a questionnaire
    """
    answers = models.InternalTipAnswers()
    answers.internaltip_id = itip_id
    answers.questionnaire_id = questionnaire_id
    answers.questionnaire_hash = questionnaire_id * 8

    session.add(answers)


@transact
def remove_receivertip(session, itip_id, receiver_id):
    session.query(models.ReceiverTip) \
           .filter(models.ReceiverTip.internaltip_id == itip_id,
                   models.ReceiverTip.receiver_id == receiver_id).delete()


class TestRTipInstance(helpers.TestHandlerWithPopulatedDB):
    _handler = rtip.RTipInstance

    @inlineCallbacks
    def setUp(self):
        now = int(time.time())

        self.one_year_from_now_timestamp = now + 365 * 86400
        self.one_year_from_now_datetime = datetime.fromtimestamp(self.one_year_from_now_timestamp)

        self.two_year_from_now_timestamp = now + 2 * 365 * 86400
        self.two_year_from_now_datetime = datetime.fromtimestamp(self.two_year_from_now_timestamp)

        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()
        yield Delivery().run()

    @inlineCallbacks
    def test_get(self):
        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.get(rtip_desc['id'])

    @inlineCallbacks
    def test_get_tells_once_of_an_update_since_the_last_visit(self):
        rtip_desc = (yield self.get_rtips())[0]
        get = lambda: self.request(role='receiver', user_id=rtip_desc['receiver_id']).get(rtip_desc['id'])

        self.assertFalse((yield get())['updated'])
        self.assertFalse((yield get())['updated'])

        yield self.set_update_date(rtip_desc['id'])

        self.assertTrue((yield get())['updated'])
        self.assertFalse((yield get())['updated'])

    @inlineCallbacks
    def test_get_does_not_tell_of_the_own_updates(self):
        rtip_desc = (yield self.get_rtips())[0]
        get = lambda user_id: self.request(role='receiver', user_id=user_id).get(rtip_desc['id'])

        yield get(self.dummy_receiver_1['id'])
        yield get(self.dummy_receiver_2['id'])

        operation = {'operation': 'postpone', 'args': {'value': self.one_year_from_now_timestamp * 1000}}
        yield self.request(operation, role='receiver', user_id=self.dummy_receiver_1['id']).put(rtip_desc['id'])

        self.assertFalse((yield get(self.dummy_receiver_1['id']))['updated'])
        self.assertTrue((yield get(self.dummy_receiver_2['id']))['updated'])

    @transact
    def set_update_date(self, session, itip_id):
        session.get(models.InternalTip, itip_id).update_date = datetime_now()

    @inlineCallbacks
    def test_get_completes_the_copies_of_the_key_of_a_report(self):
        yield helpers.drop_report_key_copies()

        rtip_desc = (yield self.get_rtips())[0]
        yield self.request(role='receiver', user_id=rtip_desc['receiver_id']).get(rtip_desc['id'])

        copies = yield helpers.get_report_key_copies()
        pub_key, escrowed, stat = copies[rtip_desc['id']]
        self.assertEqual(escrowed, pub_key)
        self.assertEqual(stat, pub_key)


    @inlineCallbacks
    def test_postpone(self):
        expiration = datetime_now()

        yield self.set_itips_expiration(expiration)

        rtip_descs = yield self.get_rtips()

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'postpone',
              'args': {
                'value': self.one_year_from_now_timestamp * 1000
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertTrue(rtip_desc['expiration_date'] == self.one_year_from_now_datetime)

    @inlineCallbacks
    def test_operations_refuse_invalid_values(self):
        rtip_desc = (yield self.get_rtips())[0]

        operations = [('postpone', {'value': value}) for value in ('x', 1e30, -1e30, float('nan'), None, [1], {}, True)]
        operations += [('postpone', {})]
        operations += [('set_reminder', {'value': value}) for value in ('x', -1e30, float('nan'), None, [1], {}, True)]
        operations += [('set', {'key': key, 'value': value}) for key in ('important', 'enable_notifications') for value in ({}, [1], 'x', 1, None)]
        operations += [('set', {'key': 'label', 'value': value}) for value in ({}, [1], 1, True, None)]
        operations += [('set', {'key': 'label'}), ('set', {'key': []})]

        for operation, args in operations:
            handler = self.request({'operation': operation, 'args': args}, role='receiver', user_id=rtip_desc['receiver_id'])
            yield self.assertFailure(handler.put(rtip_desc['id']), errors.InputValidationError)

    @inlineCallbacks
    def test_postpone_of_reports_with_no_expiration(self):
        yield self.set_itips_expiration(datetime_never())

        rtip_descs = yield self.get_rtips()

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'postpone',
              'args': {
                'value': self.one_year_from_now_timestamp * 1000
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertTrue(rtip_desc['expiration_date'] == self.one_year_from_now_datetime)

    @inlineCallbacks
    def test_postpone_of_reports_with_date_below_minimum_threshold(self):
        expiration = datetime_now()

        yield self.set_itips_expiration(expiration)

        rtip_descs = yield self.get_rtips()

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'postpone',
              'args': {
                'value': self.one_year_from_now_timestamp * 1000
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertTrue(rtip_desc['expiration_date'] > expiration)
            self.assertTrue(rtip_desc['expiration_date'] < self.two_year_from_now_datetime)

    @inlineCallbacks
    def test_postpone_of_reports_with_date_over_maximum_threshold(self):
        expiration = datetime_now()

        yield self.set_itips_expiration(expiration)

        rtip_descs = yield self.get_rtips()

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'postpone',
              'args': {
                'value': 0
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertTrue(rtip_desc['expiration_date'] == expiration)

    @inlineCallbacks
    def test_reset_expiration_of_reports_of_channels_without_retention(self):
        yield set_contexts_timetolive(0)
        yield self.set_itips_expiration(datetime_now())

        rtip_descs = yield self.get_rtips()

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'reset_expiration',
              'args': {}
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertEqual(rtip_desc['expiration_date'], datetime_never())

    @inlineCallbacks
    def test_reset_expiration_of_reports_of_channels_with_retention(self):
        expiration = datetime_now()

        yield self.set_itips_expiration(expiration)

        rtip_descs = yield self.get_rtips()

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'reset_expiration',
              'args': {}
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield self.assertFailure(handler.put(rtip_desc['id']), errors.ForbiddenOperation)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertEqual(rtip_desc['expiration_date'], expiration)

    @inlineCallbacks
    def test_grant_and_revoke_access(self):
        count = yield self.get_model_count(models.ReceiverTip)

        # Perform two cycles of revoke ensuring the second cycle results in a nop
        for cycle in range(1):
            rtip_descs = yield self.get_rtips()
            for rtip_desc in rtip_descs:
                # Decrement should happen only during the first cycle
                if cycle == 0:
                    count -= 1

                operation = {
                    'operation': 'revoke',
                    'args': {
                        'receiver':  self.dummy_receiver_2['id']
                    }
                }

                handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'],
                                       permissions={'can_grant_access_to_reports': True})
                yield handler.put(rtip_desc['id'])
                self.assertEqual(handler.request.code, 200)
                yield self.test_model_count(models.ReceiverTip, count)

        # Perform two cycles of grant ensuring the second cycle results in a nop
        for cycle in range(1):
            for rtip_desc in rtip_descs:
                # Increment should happen only during the first cycle
                if cycle == 0:
                    count += 1

                operation = {
                    'operation': 'grant',
                    'args': {
                        'receiver':  self.dummy_receiver_2['id']
                    }
                }

                handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'],
                                       permissions={'can_grant_access_to_reports': True})
                yield handler.put(rtip_desc['id'])
                self.assertEqual(handler.request.code, 200)
                yield self.test_model_count(models.ReceiverTip, count)

    @inlineCallbacks
    def test_transfer(self):
        rtip_descs = yield self.get_rtips()

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'revoke',
              'args': {
                'receiver':  self.dummy_receiver_2['id']
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'],
                                   permissions={'can_grant_access_to_reports': True})
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        count = len(rtip_descs)

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'transfer',
              'args': {
                'receiver':  self.dummy_receiver_2['id']
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'],
                                   permissions={'can_transfer_access_to_reports': True})
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)
            yield self.test_model_count(models.ReceiverTip, count)

    @inlineCallbacks
    def switch_enabler(self, key):
        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            operation = {
                'operation': 'set',
                'args': {
                  'key': key,
                  'value': True
                }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

            response = yield handler.get(rtip_desc['id'])
            self.assertEqual(response[key], True)

            operation = {
                'operation': 'set',
                'args': {
                  'key': key,
                  'value': False
                }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

            response = yield handler.get(rtip_desc['id'])
            self.assertEqual(response[key], False)

            operation = {
                'operation': 'set',
                'args': {
                  'key': key,
                  'value': True
                }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

            response = yield handler.get(rtip_desc['id'])
            self.assertEqual(response[key], True)

    @inlineCallbacks
    def test_update_status(self):
        rtip_descs = yield self.get_rtips()

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'update_status',
              'args': {
                'status': 'closed',
                'substatus': '',
                'motivation': ''
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertEqual(rtip_desc['status'], 'closed')

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'update_status',
              'args': {
                'status': 'new',
                'substatus': '',
                'motivation': ''
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertEqual(rtip_desc['status'], 'closed')

        yield self.test_postpone()

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'update_status',
              'args': {
                'status': 'opened',
                'substatus': '',
                'motivation': ''
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertEqual(rtip_desc['status'], 'opened')

    @inlineCallbacks
    def test_update_status_with_invalid_values(self):
        opened_substatus_id = yield create_substatus('opened')
        closed_substatus_id = yield create_substatus('closed')

        rtip_descs = yield self.get_rtips()

        for rtip_desc in rtip_descs:
            for args in [{'status': 'unexistent_status', 'substatus': ''},
                         {'status': 'closed', 'substatus': 'unexistent_substatus'},
                         {'status': 'closed', 'substatus': opened_substatus_id}]:
                args['motivation'] = ''
                operation = {
                  'operation': 'update_status',
                  'args': args
                }

                handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
                yield self.assertFailure(handler.put(rtip_desc['id']), NoResultFound)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertNotEqual(rtip_desc['status'], 'closed')

        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'update_status',
              'args': {
                'status': 'closed',
                'substatus': closed_substatus_id,
                'motivation': ''
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertEqual(rtip_desc['status'], 'closed')
            self.assertEqual(rtip_desc['substatus'], closed_substatus_id)

    def test_mark_important(self):
        return self.switch_enabler('important')

    @inlineCallbacks
    def test_update_label(self):
        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'set',
              'args': {
                'key': 'label',
                'value': 'PASSANTEDIPROFESSIONE'
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

            response = yield handler.get(rtip_desc['id'])
            self.assertEqual(response['label'], operation['args']['value'])

    @inlineCallbacks
    def test_set_status_forbidden(self):
        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'set',
              'args': {
                'key': 'status',
                'value': 'closed'
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])

            with self.assertRaises(errors.ForbiddenOperation):
                yield handler.put(rtip_desc['id'])

    @inlineCallbacks
    def test_silence_notify(self):
        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            operation = {
              'operation': 'set',
              'args': {
                'key': 'enable_notifications',
                'value': False
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

            response = yield handler.get(rtip_desc['id'])
            self.assertEqual(response['enable_notifications'], operation['args']['value'])

    @inlineCallbacks
    def test_delete(self):
        rtip_descs = yield self.get_rtips()
        self.assertEqual(len(rtip_descs) * 2, self.population_of_submissions * self.population_of_recipients)

        # we delete the first and then we verify that the second does not exist anymore
        handler = self.request(role='receiver', user_id=rtip_descs[0]['receiver_id'],
                               permissions={'can_delete_submission': True})
        yield handler.delete(rtip_descs[0]['id'])

        rtip_descs = yield self.get_rtips()

        self.assertEqual(len(rtip_descs) * 2, self.population_of_submissions * self.population_of_recipients - self.population_of_recipients)

    @inlineCallbacks
    def test_delete_unexistent_tip_by_existent_and_logged_receiver(self):
        rtip_descs = yield self.get_rtips()

        for rtip_desc in rtip_descs:
            handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
            yield self.assertFailure(handler.delete("unexistent_tip"), NoResultFound)

    @inlineCallbacks
    def test_delete_existent_tip_by_existent_and_logged_but_wrong_receiver(self):
        rtip_descs = yield self.get_rtips()

        # Drop receiver2's access to the report so it becomes a report the
        # receiver is logged in but not entitled to.
        itip_id = rtip_descs[0]['id']
        yield remove_receivertip(itip_id, self.dummy_receiver_2['id'])

        handler = self.request(role='receiver', user_id=self.dummy_receiver_2['id'])
        yield self.assertFailure(handler.delete(itip_id), NoResultFound)

    @inlineCallbacks
    def test_get_existent_tip_by_existent_and_logged_but_wrong_receiver(self):
        rtip_descs = yield self.get_rtips()

        # A receiver without a ReceiverTip on the report cannot read it.
        itip_id = rtip_descs[0]['id']
        yield remove_receivertip(itip_id, self.dummy_receiver_2['id'])

        handler = self.request(role='receiver', user_id=self.dummy_receiver_2['id'])
        yield self.assertFailure(handler.get(itip_id), NoResultFound)

    @inlineCallbacks
    def test_set_reminder_and_reset_upon_close(self):
        rtip_descs = yield self.get_rtips()

        for rtip_desc in rtip_descs:
            self.assertEqual(rtip_desc['reminder_date'], datetime_never())

            operation = {
              'operation': 'set_reminder',
              'args': {
                'value': datetime_now().timestamp() + 7 * 22 * 3600 * 1000,
                'substatus': '',
                'motivation': ''
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertNotEqual(rtip_desc['reminder_date'], datetime_never())

            operation = {
              'operation': 'update_status',
              'args': {
                'status': 'closed',
                'substatus': '',
                'motivation': ''
              }
            }

            handler = self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertEqual(rtip_desc['reminder_date'], datetime_never())


class TestRTipAdditionalQuestionnaireRequest(helpers.TestHandlerWithPopulatedDB):
    """
    The recipients ask an additional questionnaire of a single report.
    """
    _handler = rtip.RTipInstance

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()
        yield Delivery().run()

        # The questionnaire composing the reports is answered by them from the
        # moment they are filed and is never among what they can be asked: the
        # channel names two others
        self.second = yield self.copy_questionnaire(self.dummy_context['questionnaire_id'], 'second')

        yield set_context_additional_questionnaires(self.dummy_context['id'],
                                                    ['default', self.second['id']])

    def request_operation(self, rtip_desc, questionnaire_id):
        operation = {
          'operation': 'request_additional_questionnaire',
          'args': {
            'questionnaire': questionnaire_id
          }
        }

        return self.request(operation, role='receiver', user_id=rtip_desc['receiver_id'])

    @inlineCallbacks
    def test_request(self):
        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertTrue(rtip_desc['additional_questionnaire_requestable'])
            self.assertEqual(rtip_desc['additional_questionnaire_id'], '')

            handler = self.request_operation(rtip_desc, 'default')
            yield handler.put(rtip_desc['id'])
            self.assertEqual(handler.request.code, 200)

            response = yield handler.get(rtip_desc['id'])
            self.assertEqual(response['additional_questionnaire_id'], 'default')
            # The request stands and is still open to be withdrawn or replaced
            self.assertTrue(response['additional_questionnaire_requestable'])

    @inlineCallbacks
    def test_the_request_is_replaced_while_it_stands(self):
        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            handler = self.request_operation(rtip_desc, 'default')
            yield handler.put(rtip_desc['id'])

            handler = self.request_operation(rtip_desc, self.second['id'])
            yield handler.put(rtip_desc['id'])

            response = yield handler.get(rtip_desc['id'])
            self.assertEqual(response['additional_questionnaire_id'], self.second['id'])

    @inlineCallbacks
    def test_the_request_is_withdrawn_by_asking_nothing(self):
        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            handler = self.request_operation(rtip_desc, 'default')
            yield handler.put(rtip_desc['id'])

            handler = self.request_operation(rtip_desc, '')
            yield handler.put(rtip_desc['id'])

            response = yield handler.get(rtip_desc['id'])
            self.assertEqual(response['additional_questionnaire_id'], '')

    @inlineCallbacks
    def test_a_questionnaire_the_channel_does_not_name_is_rejected(self):
        yield set_context_additional_questionnaires(self.dummy_context['id'], ['default'])

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            handler = self.request_operation(rtip_desc, self.second['id'])
            with self.assertRaises(errors.InputValidationError):
                yield handler.put(rtip_desc['id'])

            response = yield handler.get(rtip_desc['id'])
            self.assertEqual(response['additional_questionnaire_id'], '')

    @inlineCallbacks
    def test_a_questionnaire_of_another_site_is_rejected(self):
        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            handler = self.request_operation(rtip_desc, str(uuid4()))
            with self.assertRaises(errors.InputValidationError):
                yield handler.put(rtip_desc['id'])

            response = yield handler.get(rtip_desc['id'])
            self.assertEqual(response['additional_questionnaire_id'], '')

    @inlineCallbacks
    def test_a_channel_naming_nothing_leaves_nothing_to_decide(self):
        yield set_context_additional_questionnaires(self.dummy_context['id'], [])

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertFalse(rtip_desc['additional_questionnaire_requestable'])

            handler = self.request_operation(rtip_desc, 'default')
            with self.assertRaises(errors.InputValidationError):
                yield handler.put(rtip_desc['id'])

    @inlineCallbacks
    def test_a_closed_report_is_asked_nothing_more(self):
        yield close_reports()

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            self.assertFalse(rtip_desc['additional_questionnaire_requestable'])

            handler = self.request_operation(rtip_desc, 'default')
            with self.assertRaises(errors.ForbiddenOperation):
                yield handler.put(rtip_desc['id'])


class TestRTipQuestionnairesCollection(helpers.TestHandlerWithPopulatedDB):
    _handler = rtip.RTipQuestionnairesCollection

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()
        yield Delivery().run()

    @inlineCallbacks
    def test_the_channel_decides_what_can_be_asked(self):
        yield set_context_additional_questionnaires(self.dummy_context['id'], ['default'])

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
            response = yield handler.get(rtip_desc['id'])

            self.assertEqual([questionnaire['id'] for questionnaire in response], ['default'])

    @inlineCallbacks
    def test_a_channel_naming_nothing_offers_nothing(self):
        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
            response = yield handler.get(rtip_desc['id'])

            self.assertEqual(response, [])

    @inlineCallbacks
    def test_an_answered_questionnaire_is_not_offered_again(self):
        second = yield self.copy_questionnaire(self.dummy_context['questionnaire_id'], 'second')

        yield set_context_additional_questionnaires(self.dummy_context['id'], ['default', second['id']])

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            yield record_answers(rtip_desc['id'], 'default')

            handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
            response = yield handler.get(rtip_desc['id'])

            self.assertEqual([questionnaire['id'] for questionnaire in response], [second['id']])

    @inlineCallbacks
    def test_the_questionnaire_composing_the_report_is_not_offered(self):
        """
        The report answers it from the moment it is filed: a questionnaire is
        """
        yield set_context_additional_questionnaires(self.dummy_context['id'],
                                                    ['default', self.dummy_context['questionnaire_id']])

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
            response = yield handler.get(rtip_desc['id'])

            self.assertEqual([questionnaire['id'] for questionnaire in response], ['default'])


class TestRTipCommentCollection(helpers.TestHandlerWithPopulatedDB):
    _handler = rtip.RTipCommentCollection

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()

    @inlineCallbacks
    def test_post(self):
        body = {
            'content': "can you provide an evidence of what you are telling?",
            'visibility': "public"
        }

        content = yield count_content_comments()

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.post(rtip_desc['id'])

        # The comments are encrypted with the content key of the report
        if crypto.PQ_ENABLED:
            self.assertEqual((yield count_content_comments()), content + len(rtip_descs))

    @inlineCallbacks
    def test_post_decrypts_the_key_of_the_report_outside_of_the_write_lock(self):
        events = []
        lock, decrypt = rtip.db_write_lock, crypto._GCE.asymmetric_decrypt

        self.patch(rtip, 'db_write_lock', lambda session: (events.append('lock'), lock(session)))
        self.addCleanup(setattr, crypto._GCE, 'asymmetric_decrypt', crypto._GCE.__dict__['asymmetric_decrypt'])
        crypto._GCE.asymmetric_decrypt = staticmethod(lambda *args: (events.append('decrypt'), decrypt(*args))[1])

        rtip_desc = (yield self.get_rtips())[0]
        comments = yield count_content_comments()

        handler = self.request({'content': 'comment', 'visibility': 'public'}, role='receiver', user_id=rtip_desc['receiver_id'])
        yield handler.post(rtip_desc['id'])
        self.assertEqual(events, ['decrypt', 'lock'])

        # A copy replaced meanwhile (e.g. upgraded) aborts the transaction,
        # performed again with the copy read and decrypted again
        del events[:]
        get_tip_key = base.get_tip_key
        self.patch(base, 'get_tip_key', lambda *args: succeed(('another copy', b'key')) if events.count('lock') == 0 else get_tip_key(*args))

        handler = self.request({'content': 'comment', 'visibility': 'public'}, role='receiver', user_id=rtip_desc['receiver_id'])
        yield handler.post(rtip_desc['id'])
        self.assertEqual(events, ['lock', 'decrypt', 'lock'])
        if crypto.PQ_ENABLED:
            self.assertEqual((yield count_content_comments()), comments + 2)


class TestRedactContent(unittest.TestCase):
    def test_inclusive_range(self):
        self.assertEqual(rtip.redact_content('hello', [{'start': 1, 'end': 3}], '0x2591'), 'h░░░o')

    def test_oversized_range_is_bounded_to_content_length(self):
        # A type-valid but oversized range must not allocate more than the content length
        out = rtip.redact_content('x', [{'start': 0, 'end': 1000000000}], '0x2591')
        self.assertEqual(out, '░')

    def test_non_integer_ranges_are_ignored(self):
        for ranges in ([{'start': 1.5, 'end': 3.5}],
                       [{'start': None, 'end': None}],
                       [{'start': '-inf', 'end': 'inf'}],
                       [{'start': True, 'end': False}]):
            self.assertEqual(rtip.redact_content('hello', ranges, '0x2591'), 'hello')

    def test_negative_start_is_clamped(self):
        self.assertEqual(rtip.redact_content('hello', [{'start': -5, 'end': 1}], '0x2591'), '░░llo')

    def test_non_mapping_ranges_are_ignored(self):
        # The stored temporary_redaction comes from an unvalidated JSON column;
        # a non-list container or non-dict element must not crash consumption.
        for ranges in (None, 'abc', 123, [1, 2, 3], [None], [[0, 1]], ['x']):
            self.assertEqual(rtip.redact_content('hello', ranges, '0x2591'), 'hello')

    def test_astral_chars_before_range_do_not_leak(self):
        # The client measures selection offsets in UTF-16 code units; an astral
        # character (U+10000+) before a redacted token must not shift the mask
        # and leak the leading character(s) of the redacted value. This is not an
        # emoji-only edge case: supplementary-plane CJK ideographs occur in
        # ordinary personal and place names (here U+20BB7 '𠮷', the variant of
        # '吉' used in the surname Yoshida), so the redacted PII can itself carry
        # the astral character that triggers the leak.

        # A redacted phone number after a name containing a supplementary-plane
        # ideograph: '𠮷' = 2 UTF-16 units, '田' = 1, ': ' = 2 -> phone at 5..11.
        content = '𠮷田: 5551234'
        out = rtip.redact_content(content, [{'start': 5, 'end': 11}], '0x2588')
        self.assertEqual(out, '𠮷田: ███████')

        # The redacted name itself, with the astral character at its start:
        # 'Source: ' = 8 units, then '𠮷田' spans units 8..10.
        content = 'Source: 𠮷田 called'
        out = rtip.redact_content(content, [{'start': 8, 'end': 10}], '0x2588')
        self.assertEqual(out, 'Source: ███ called')


class TestRedactionHelpers(unittest.TestCase):
    def test_validate_ranges(self):
        current = [{'start': 0, 'end': 10}]
        # A new range fully contained in the current mask is accepted
        self.assertTrue(rtip.validate_ranges(current, [{'start': 2, 'end': 5}]))
        # A new range exceeding the current mask is rejected
        self.assertFalse(rtip.validate_ranges(current, [{'start': 5, 'end': 15}]))

    def test_merge_and_sort_ranges(self):
        self.assertEqual(rtip.merge_and_sort_ranges([], []), [])
        # Adjacent ranges in list2 are coalesced, then disjoint ranges stay split
        self.assertEqual(rtip.merge_and_sort_ranges([{'start': 0, 'end': 2}],
                                                    [{'start': 4, 'end': 6}, {'start': 7, 'end': 9}]),
                         [{'start': 0, 'end': 2}, {'start': 4, 'end': 9}])
        # Overlapping ranges across the two lists are merged into one
        self.assertEqual(rtip.merge_and_sort_ranges([{'start': 0, 'end': 5}],
                                                    [{'start': 3, 'end': 8}]),
                         [{'start': 0, 'end': 8}])
        # The ranges of a request are merged in whatever order they are sent
        self.assertEqual(rtip.merge_and_sort_ranges([], [{'start': 10, 'end': 20}, {'start': 0, 'end': 2}]),
                         [{'start': 0, 'end': 2}, {'start': 10, 'end': 20}])

    def test_get_new_temporary_redaction(self):
        # Redacting the middle of a temporary range splits it in two
        self.assertEqual(rtip.get_new_temporary_redaction([{'start': 0, 'end': 10}],
                                                          [{'start': 3, 'end': 5}]),
                         [{'start': 0, 'end': 2}, {'start': 6, 'end': 10}])
        # A non-overlapping redaction leaves the temporary range untouched
        self.assertEqual(rtip.get_new_temporary_redaction([{'start': 0, 'end': 2}],
                                                          [{'start': 5, 'end': 7}]),
                         [{'start': 0, 'end': 2}])

    def test_db_redact_answers(self):
        key = str(uuid4())
        answers = {key: [{'index': '0', 'value': 'hello'}]}
        redaction = SimpleNamespace(reference_id=key, entry='0',
                                    permanent_redaction=[{'start': 1, 'end': 3}])
        rtip.db_redact_answers(answers, redaction)
        self.assertEqual(answers[key][0]['value'], 'h███o')

    def test_db_redact_answers_recurses_and_skips_non_uuid_keys(self):
        outer, inner = str(uuid4()), str(uuid4())
        answers = {
            'not-a-uuid': 'ignored',
            outer: [{'index': '0', inner: [{'index': '0-0', 'value': 'secret'}]}]
        }
        redaction = SimpleNamespace(reference_id=inner, entry='0-0',
                                    permanent_redaction=[{'start': 0, 'end': 5}])
        rtip.db_redact_answers(answers, redaction)
        self.assertEqual(answers[outer][0][inner][0]['value'], '██████')

    def test_db_redact_whistleblower_identities(self):
        key, group, leaf = str(uuid4()), str(uuid4()), str(uuid4())
        identities = {
            'enabled': True,  # boolean entries must be skipped
            key: [{'value': 'secret'}],
            group: [{leaf: [{'value': 'nested'}]}]
        }
        rtip.db_redact_whistleblower_identities(identities,
            SimpleNamespace(reference_id=key, permanent_redaction=[{'start': 0, 'end': 5}]))
        self.assertEqual(identities[key][0]['value'], '██████')
        # The recursion reaches values nested under a group field
        rtip.db_redact_whistleblower_identities(identities,
            SimpleNamespace(reference_id=leaf, permanent_redaction=[{'start': 0, 'end': 5}]))
        self.assertEqual(identities[group][0][leaf][0]['value'], '██████')


class TestRTipRedactionCollection(helpers.TestHandlerWithPopulatedDB):
    _handler = rtip.RTipRedactionCollection

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()

    @inlineCallbacks
    def test_post_on_the_identity_of_the_whistleblower(self):
        # The questions of the identity have an id that is not a UUID
        field_id = 'question_whistleblower_identity_alternative_contact_method'
        rtip_desc = (yield self.get_rtips())[0]
        body = {
            'internaltip_id': rtip_desc['id'],
            'reference_id': field_id,
            'entry': '0',
            'temporary_redaction': [{'start': 0, 'end': 1}]
        }

        yield self.request(body, role='receiver', user_id=rtip_desc['receiver_id']).post()

        rtip_desc = (yield self.get_rtips())[0]
        self.assertEqual([r['reference_id'] for r in rtip_desc['redactions']], [field_id])

    @inlineCallbacks
    def test_post_and_put(self):
        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            body = {
                'internaltip_id': rtip_desc['id'],
                'reference_id': rtip_desc['questionnaires'][0]['steps'][0]['id'],
                'entry': '0',
                'permanent_redaction': [],
                'temporary_redaction': [{"start": 0, "end": 0}]
            }

            handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.post()

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            body = {
                'id': rtip_desc['redactions'][0]['id'],
                'operation': 'mask',
                'content_type': 'answer',
                'internaltip_id': rtip_desc['id'],
                'reference_id': '',
                'entry': '0',
                'permanent_redaction': [],
                'temporary_redaction': [{"start": 0, "end": 1}]
            }

            handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['redactions'][0]['id'])

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            body = {
                'id': rtip_desc['redactions'][0]['id'],
                'operation': 'redact',
                'content_type': 'answer',
                'internaltip_id': rtip_desc['id'],
                'reference_id': '',
                'entry': '0',
                'permanent_redaction': [{"start": 0, "end": 0}],
                'temporary_redaction': [{"start": 1, "end": 1}]
            }

            handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['redactions'][0]['id'])

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            body = {
                'id': rtip_desc['redactions'][0]['id'],
                'operation': 'full-unmask',
                'content_type': 'answer',
                'internaltip_id': rtip_desc['id'],
                'reference_id': '',
                'entry': '0',
                'permanent_redaction': [],
                'temporary_redaction': []
            }

            handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.put(rtip_desc['redactions'][0]['id'])

    @transact
    def get_answer_field_id(self, session):
        # The step-level inputbox is a top-level questionnaire answer entry
        # (index '0'), so it can be redacted via the 'answer' content type.
        field = session.query(models.Field) \
                       .filter(models.Field.type == 'inputbox',
                               models.Field.step_id != '').first()
        return field.id

    @inlineCallbacks
    def post_redaction(self, rtip_desc, reference_id, temporary_redaction):
        body = {
            'internaltip_id': rtip_desc['id'],
            'reference_id': reference_id,
            'entry': '0',
            'permanent_redaction': [],
            'temporary_redaction': temporary_redaction
        }

        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
        yield handler.post()

    @inlineCallbacks
    def put_redaction(self, rtip_desc, redaction_id, content_type, reference_id,
                      permanent_redaction, temporary_redaction):
        body = {
            'id': redaction_id,
            'operation': 'redact',
            'content_type': content_type,
            'internaltip_id': rtip_desc['id'],
            'reference_id': reference_id,
            'entry': '0',
            'permanent_redaction': permanent_redaction,
            'temporary_redaction': temporary_redaction
        }

        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'],
                               permissions={'can_redact_information': True, 'can_mask_information': True})
        yield handler.put(redaction_id)

    @inlineCallbacks
    def test_redact_answer(self):
        field_id = yield self.get_answer_field_id()

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            yield self.post_redaction(rtip_desc, field_id, [{'start': 0, 'end': 10}])

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            yield self.put_redaction(rtip_desc, rtip_desc['redactions'][0]['id'],
                                     'answer', field_id,
                                     [{'start': 0, 'end': 3}], [{'start': 0, 'end': 10}])

    @inlineCallbacks
    def test_redact_comment(self):
        rtip_descs = yield self.get_rtips()
        comment_ids = {}
        for rtip_desc in rtip_descs:
            comment = yield rtip.create_comment(1, rtip_desc['receiver_id'],
                                                rtip_desc['id'], 'sensitive comment',
                                                user_cc=helpers.USER_PRV_KEY)
            comment_ids[rtip_desc['id']] = comment['id']
            yield self.post_redaction(rtip_desc, comment['id'], [{'start': 0, 'end': 16}])

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            yield self.put_redaction(rtip_desc, rtip_desc['redactions'][0]['id'],
                                     'comment', comment_ids[rtip_desc['id']],
                                     [{'start': 0, 'end': 5}], [{'start': 0, 'end': 16}])

    @transact
    def add_receiver_files(self, session, itip_id, author_id):
        # Insert a personal and a public receiver file authored by author_id,
        # bypassing the upload machinery which is irrelevant to this guard.
        ids = {}
        for visibility in ('personal', 'public'):
            rfile = models.ReceiverFile()
            rfile.internaltip_id = itip_id
            rfile.author_id = author_id
            rfile.name = 'attachment.txt'
            rfile.size = 1
            rfile.content_type = 'text/plain'
            rfile.visibility = visibility
            session.add(rfile)
            session.flush()
            ids[visibility] = rfile.id

        return ids

    @inlineCallbacks
    def test_create_redaction_rejects_personal_object_of_other_recipient(self):
        # A personal (visibility == 2) comment or receiver file is visible only
        # to its author. A second recipient must not be able to reference either
        # one in a redaction -- mirroring db_access_rfile and serialize_rtip's
        # per-recipient visibility filter -- while a public object of the same
        # kind stays referenceable.
        itip_id = (yield self.get_rtips())[0]['id']
        other = self.dummy_receiver_2['id']

        references = {'personal': [], 'public': []}

        for visibility in ('personal', 'public'):
            comment = yield rtip.create_comment(1, other, itip_id, 'note', visibility, helpers.USER_PRV_KEY)
            references[visibility].append(comment['id'])

        file_ids = yield self.add_receiver_files(itip_id, other)
        for visibility in ('personal', 'public'):
            references[visibility].append(file_ids[visibility])

        body = {
            'internaltip_id': itip_id,
            'reference_id': None,
            'entry': '0',
            'permanent_redaction': [],
            'temporary_redaction': [{'start': 0, 'end': 5}]
        }

        # Personal objects owned by the other recipient are rejected.
        for reference_id in references['personal']:
            body['reference_id'] = reference_id
            handler = self.request(body, role='receiver', user_id=self.dummy_receiver_1['id'])
            yield self.assertFailure(handler.post(), errors.InputValidationError)

        # Public objects of the same kinds stay referenceable, the file with
        # the range of a file
        for reference_id, ranges in zip(references['public'], ([{'start': 0, 'end': 5}],
                                                               [{'start': '-inf', 'end': 'inf'}])):
            body['reference_id'] = reference_id
            body['temporary_redaction'] = ranges
            handler = self.request(body, role='receiver', user_id=self.dummy_receiver_1['id'])
            yield handler.post()

    @inlineCallbacks
    def test_personal_comment_redacted_only_by_its_author(self):
        # The redaction of a personal comment is listed to every recipient of
        # the report: another one, who cannot read the comment, cannot change it
        itip_id = (yield self.get_rtips())[0]['id']
        author, other = self.dummy_receiver_1['id'], self.dummy_receiver_2['id']

        comment = yield rtip.create_comment(1, author, itip_id, 'personal note', 'personal', helpers.USER_PRV_KEY)

        body = {'internaltip_id': itip_id, 'reference_id': comment['id'], 'entry': '0',
                'permanent_redaction': [], 'temporary_redaction': [{'start': 0, 'end': 7}]}
        yield self.request(body, role='receiver', user_id=author).post()

        # The redactions are listed with the report (here as the author reads it)
        rtip_desc = [r for r in (yield self.get_rtips()) if r['id'] == itip_id][0]
        redaction = [r for r in rtip_desc['redactions'] if r['reference_id'] == comment['id']][0]

        for operation in ('redact', 'full-unmask'):
            body = {'operation': operation, 'content_type': 'comment', 'internaltip_id': itip_id,
                    'permanent_redaction': [{'start': 0, 'end': 7}] if operation == 'redact' else [],
                    'temporary_redaction': [] if operation == 'redact' else [{'start': 0, 'end': 7}]}
            handler = self.request(body, role='receiver', user_id=other)
            yield self.assertFailure(handler.put(redaction['id']), errors.ForbiddenOperation)

    @inlineCallbacks
    def test_redact_file(self):
        yield Delivery().run()

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            ifile_ids = yield self.get_ifiles_by_wbtip_id(rtip_desc['id'])
            # The 'file' redaction path triggers deletion of the referenced file
            # and is keyed by the sentinel temporary range [-inf, inf].
            yield self.post_redaction(rtip_desc, ifile_ids[0],
                                      [{'start': '-inf', 'end': 'inf'}])

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            redaction = rtip_desc['redactions'][0]
            yield self.put_redaction(rtip_desc, redaction['id'], 'file',
                                     redaction['reference_id'], [], [{'start': '-inf', 'end': 'inf'}])

            # The file is removed
            self.assertNotIn(redaction['reference_id'], (yield self.get_ifiles_by_wbtip_id(rtip_desc['id'])))

    @inlineCallbacks
    def test_post_without_entry_and_with_ranges_of_another_kind(self):
        yield Delivery().run()

        rtip_desc = (yield self.get_rtips())[0]
        ifile_id = (yield self.get_ifiles_by_wbtip_id(rtip_desc['id']))[0]
        wbfile_id = (yield self.get_wbfiles(rtip_desc['rtip_id']))[0]
        answer_id = rtip_desc['questionnaires'][0]['steps'][0]['id']

        def post(reference_id, ranges, **extra):
            body = {'internaltip_id': rtip_desc['id'], 'reference_id': reference_id,
                    'temporary_redaction': ranges, **extra}
            return self.request(body, role='receiver', user_id=rtip_desc['receiver_id']).post()

        # A redaction stored with ranges of another kind than its content, or
        # mixed, could never be changed nor removed; a file has one range, and
        # is addressed by the id that masks it and removes it (not the one of
        # its copy for a recipient)
        for reference_id, ranges in [(ifile_id, [{'start': '-inf', 'end': 5}]),
                                     (ifile_id, [{'start': 0, 'end': 5}]),
                                     (ifile_id, [{'start': '-inf', 'end': 'inf'}] * 2),
                                     (wbfile_id, [{'start': '-inf', 'end': 'inf'}]),
                                     (answer_id, [{'start': 0, 'end': 5}, {'start': '-inf', 'end': 'inf'}])]:
            yield self.assertFailure(post(reference_id, ranges, entry='0'), errors.InputValidationError)

        # The entry is not sent for the answers of the identity of the
        # whistleblower, that are not indexed: taken as the first one
        yield post(answer_id, [{'start': 0, 'end': 5}])

        redactions = (yield self.get_rtips())[0]['redactions']
        self.assertEqual([(r['reference_id'], r['entry']) for r in redactions], [(answer_id, '0')])

    @inlineCallbacks
    def read_rtip(self, rtip_desc):
        tip, tip_prv_key = yield rtip.get_rtip(1, rtip_desc['receiver_id'], rtip_desc['id'], 'en')
        return rtip.decrypt_tip(helpers.USER_PRV_KEY, tip_prv_key, tip)

    @inlineCallbacks
    def test_redact_applies_only_to_the_content_of_the_redaction(self):
        # The redaction updated is the one of the URL: the id and the reference
        # sent in the body must not move the deletion onto content that has
        # not been masked (here, another comment of the same report).
        rtip_desc = (yield self.get_rtips())[0]

        masked = yield rtip.create_comment(1, rtip_desc['receiver_id'], rtip_desc['id'],
                                           'masked comment', user_cc=helpers.USER_PRV_KEY)
        other = yield rtip.create_comment(1, rtip_desc['receiver_id'], rtip_desc['id'],
                                          'other comment', user_cc=helpers.USER_PRV_KEY)

        yield self.post_redaction(rtip_desc, masked['id'], [{'start': 0, 'end': 5}])

        rtip_desc = (yield self.get_rtips())[0]
        redaction_id = rtip_desc['redactions'][0]['id']

        yield self.put_redaction(rtip_desc, redaction_id, 'comment', other['id'],
                                 [{'start': 0, 'end': 5}], [])

        tip = yield self.read_rtip(rtip_desc)
        contents = {c['id']: c['content'] for c in tip['comments']}
        self.assertEqual(contents[other['id']], 'other comment')
        self.assertEqual(contents[masked['id']], chr(0x2588) * 6 + ' comment')

        # The ranges validated are the ones of the redaction of the URL, not
        # the ones of the redaction named in the body
        yield self.post_redaction(rtip_desc, other['id'], [{'start': 0, 'end': 12}])
        rtip_desc = (yield self.get_rtips())[0]
        second_id = [r['id'] for r in rtip_desc['redactions'] if r['reference_id'] == other['id']][0]

        body = {
            'id': second_id,
            'operation': 'redact',
            'content_type': 'comment',
            'internaltip_id': rtip_desc['id'],
            'reference_id': masked['id'],
            'entry': '0',
            'permanent_redaction': [{'start': 7, 'end': 12}],
            'temporary_redaction': []
        }

        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
        yield handler.put(redaction_id)

        tip = yield self.read_rtip(rtip_desc)
        contents = {c['id']: c['content'] for c in tip['comments']}
        self.assertEqual(contents[other['id']], 'other comment')
        self.assertEqual(contents[masked['id']], chr(0x2588) * 6 + ' comment')

    @inlineCallbacks
    def test_redact_applies_to_the_content_as_stored(self):
        # Two redactions of the same content both starting from the report as
        # read before the first one: the second does not write back the text
        # that the first has deleted, on a comment as on an answer
        rtip_desc = (yield self.get_rtips())[0]
        field_id = yield self.get_answered_field_id(rtip_desc)

        comment = yield rtip.create_comment(1, rtip_desc['receiver_id'], rtip_desc['id'],
                                            'masked comment', user_cc=helpers.USER_PRV_KEY)

        tip = yield self.read_rtip(rtip_desc)
        answer = tip['questionnaires'][0]['answers'][field_id][0]['value']
        self.assertGreaterEqual(len(answer), 4)

        def read_comment(tip):
            return {c['id']: c['content'] for c in tip['comments']}[comment['id']]

        def read_answer(tip):
            return tip['questionnaires'][0]['answers'][field_id][0]['value']

        for content_type, reference_id, read, first, second in [
                ('comment', comment['id'], read_comment, {'start': 0, 'end': 5}, {'start': 7, 'end': 13}),
                ('answer', field_id, read_answer, {'start': 0, 'end': 0}, {'start': 2, 'end': 2})]:
            yield self.post_redaction(rtip_desc, reference_id, [first, second])

            rtip_desc = (yield self.get_rtips())[0]
            redaction_id = [r['id'] for r in rtip_desc['redactions'] if r['reference_id'] == reference_id][0]

            # The same copy of the report, read before any of the redactions
            stale_tip = yield self.read_rtip(rtip_desc)
            expected = list(read(stale_tip))

            for permanent_redaction in ([first], [second]):
                body = {
                    'id': redaction_id,
                    'operation': 'redact',
                    'content_type': content_type,
                    'internaltip_id': rtip_desc['id'],
                    'reference_id': reference_id,
                    'entry': '0',
                    'permanent_redaction': permanent_redaction,
                    'temporary_redaction': []
                }

                yield rtip.update_redaction(1, redactor(rtip_desc['receiver_id']), redaction_id, body, stale_tip)

                r = permanent_redaction[0]
                expected[r['start']:r['end'] + 1] = chr(0x2588) * (r['end'] - r['start'] + 1)

            self.assertEqual(read((yield self.read_rtip(rtip_desc))), ''.join(expected))

    @inlineCallbacks
    def get_answered_field_id(self, rtip_desc):
        # A field of the questionnaire that the report has an answer for
        tip = yield self.read_rtip(rtip_desc)
        for field_id, entries in tip['questionnaires'][0]['answers'].items():
            if isinstance(entries, list) and entries and isinstance(entries[0].get('value'), str) and entries[0]['value']:
                return field_id

    @inlineCallbacks
    def test_redact_of_another_type_of_content_is_refused(self):
        # The type of the content is the one of what the redaction refers to:
        # a deletion asked as of another type finds nothing to delete, and
        # must not turn the mask into a deletion that never happened.
        rtip_desc = (yield self.get_rtips())[0]
        field_id = yield self.get_answered_field_id(rtip_desc)

        comment = yield rtip.create_comment(1, rtip_desc['receiver_id'], rtip_desc['id'],
                                            'masked comment', user_cc=helpers.USER_PRV_KEY)

        yield self.post_redaction(rtip_desc, field_id, [{'start': 0, 'end': 5}])
        yield self.post_redaction(rtip_desc, comment['id'], [{'start': 0, 'end': 5}])

        rtip_desc = (yield self.get_rtips())[0]
        redactions = {r['reference_id']: r['id'] for r in rtip_desc['redactions']}

        before = yield self.read_rtip(rtip_desc)

        for reference_id, content_types in [(field_id, ['comment', 'whistleblower_identity', 'file']),
                                            (comment['id'], ['answer', 'whistleblower_identity', 'file'])]:
            for content_type in content_types:
                yield self.assertFailure(self.put_redaction(rtip_desc, redactions[reference_id], content_type,
                                                            reference_id, [{'start': 0, 'end': 5}], []),
                                         errors.InputValidationError)

        after = yield self.read_rtip(rtip_desc)
        self.assertEqual(after['questionnaires'], before['questionnaires'])
        self.assertEqual(after['comments'], before['comments'])

        rtip_desc = (yield self.get_rtips())[0]
        for redaction in rtip_desc['redactions']:
            self.assertEqual(redaction['temporary_redaction'], [{'start': 0, 'end': 5}])
            self.assertEqual(redaction['permanent_redaction'], [])

    @inlineCallbacks
    def test_redact_finding_no_content_keeps_the_mask(self):
        # A redaction of an entry that the answers do not have: nothing is
        # deleted and the mask stays
        rtip_desc = (yield self.get_rtips())[0]
        field_id = yield self.get_answered_field_id(rtip_desc)

        body = {
            'internaltip_id': rtip_desc['id'],
            'reference_id': field_id,
            'entry': '7',
            'permanent_redaction': [],
            'temporary_redaction': [{'start': 0, 'end': 5}]
        }

        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
        yield handler.post()

        rtip_desc = (yield self.get_rtips())[0]
        redaction_id = rtip_desc['redactions'][0]['id']

        yield self.put_redaction(rtip_desc, redaction_id, 'answer', field_id, [{'start': 0, 'end': 5}], [])

        rtip_desc = (yield self.get_rtips())[0]
        self.assertEqual(rtip_desc['redactions'][0]['temporary_redaction'], [{'start': 0, 'end': 5}])
        self.assertEqual(rtip_desc['redactions'][0]['permanent_redaction'], [])

    @inlineCallbacks
    def test_malformed_requests_are_rejected(self):
        rtip_desc = (yield self.get_rtips())[0]
        receiver_id = rtip_desc['receiver_id']
        field_id = yield self.get_answer_field_id()

        valid = {
            'internaltip_id': rtip_desc['id'],
            'reference_id': field_id,
            'entry': '0',
            'temporary_redaction': [{'start': 0, 'end': 3}]
        }

        for key, value in [('internaltip_id', None),
                           ('internaltip_id', 'invalid'),
                           ('reference_id', 1),
                           ('temporary_redaction', ''),
                           ('temporary_redaction', [1]),
                           ('temporary_redaction', [{'start': 0}]),
                           ('temporary_redaction', [{'start': 0.5, 'end': 1}])]:
            body = dict(valid)
            if value is None:
                del body[key]
            else:
                body[key] = value

            handler = self.request(body, role='receiver', user_id=receiver_id)
            self.assertRaises(errors.InputValidationError, handler.post)

        for body in ['not json', [], 'null']:
            handler = self.request(body, role='receiver', user_id=receiver_id)
            self.assertRaises(errors.InputValidationError, handler.post)

        # The id of a redaction is assigned by the backend
        body = dict(valid)
        body['id'] = rtip_desc['id']
        handler = self.request(body, role='receiver', user_id=receiver_id)
        redaction = yield handler.post()
        self.assertNotEqual(redaction['id'], rtip_desc['id'])

        valid = {
            'operation': 'mask',
            'content_type': 'answer',
            'internaltip_id': rtip_desc['id'],
            'permanent_redaction': [],
            'temporary_redaction': [{'start': 0, 'end': 1}]
        }

        for key in valid:
            body = dict(valid)
            del body[key]
            handler = self.request(body, role='receiver', user_id=receiver_id)
            yield self.assertFailure(handler.put(redaction['id']), errors.InputValidationError)

        # The ranges of a file are not accepted on a text
        for ranges in [[{'start': '-inf', 'end': 'inf'}], [{'start': 0, 'end': 'inf'}]]:
            for key in ['temporary_redaction', 'permanent_redaction']:
                body = dict(valid)
                body['content_type'] = 'answer'
                body[key] = ranges
                handler = self.request(body, role='receiver', user_id=receiver_id)
                yield self.assertFailure(handler.put(redaction['id']), errors.InputValidationError)


class TestReportTemporaryRedaction(helpers.TestHandlerWithPopulatedDB):
    """
    A temporary (display-time) redaction over a comment or an answer must be
    masked on every non-privileged read path -- a recipient lacking the
    masking/redaction permission and the whistleblower -- while a privileged
    recipient keeps reading the original content.
    """
    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_full_submission_actions()

    @inlineCallbacks
    def read_rtip(self, itip_id, receiver_id):
        self._handler = rtip.RTipInstance
        handler = self.request(role='receiver', user_id=receiver_id)
        ret = yield handler.get(itip_id)
        return ret

    @inlineCallbacks
    def read_wbtip(self, itip_id):
        self._handler = wbtip.WBTipInstance
        handler = self.request(role='whistleblower', user_id=itip_id)
        ret = yield handler.get()
        return ret

    def find_redactable_answer(self, tip):
        # A top-level questionnaire answer holding a non-empty string value,
        # suitable for a text redaction.
        for q in tip['questionnaires']:
            for field_id, entries in q['answers'].items():
                for entry in entries:
                    value = entry.get('value')
                    if isinstance(value, str) and value:
                        return field_id, entry['index'], value
        return None, None, None

    def answer_value(self, tip, field_id, entry):
        for q in tip['questionnaires']:
            for a in q['answers'].get(field_id, []):
                if a.get('index') == entry:
                    return a.get('value')
        return None

    def comment_content(self, tip, comment_id):
        for comment in tip['comments']:
            if comment['id'] == comment_id:
                return comment['content']
        return None

    @inlineCallbacks
    def test_temporary_redaction_enforced_on_recipient_and_whistleblower_reads(self):
        mask = chr(0x2591)

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            itip_id = rtip_desc['id']
            receiver_id = rtip_desc['receiver_id']

            comment = yield rtip.create_comment(1, receiver_id, itip_id, 'IRRELEVANT_PERSONAL_DATA comment', user_cc=helpers.USER_PRV_KEY)

            tip = yield self.read_rtip(itip_id, receiver_id)
            field_id, entry, original_answer = self.find_redactable_answer(tip)
            self.assertTrue(original_answer)

            yield self.add_redaction(itip_id, comment['id'], [{'start': 0, 'end': 100}])
            yield self.add_redaction(itip_id, field_id, [{'start': 0, 'end': 100}], entry)

            # A privileged recipient reads the original content.
            tip = yield self.read_rtip(itip_id, receiver_id)
            self.assertEqual(self.comment_content(tip, comment['id']), 'IRRELEVANT_PERSONAL_DATA comment')
            self.assertEqual(self.answer_value(tip, field_id, entry), original_answer)

            # A recipient without the permission reads the masked content.
            yield self.set_redaction_privileges(receiver_id, False)
            tip = yield self.read_rtip(itip_id, receiver_id)
            self.assertNotIn('IRRELEVANT_PERSONAL_DATA', self.comment_content(tip, comment['id']))
            self.assertIn(mask, self.comment_content(tip, comment['id']))
            self.assertIn(mask, self.answer_value(tip, field_id, entry))

            # The whistleblower (no User record, hence non-privileged) reads the
            # masked content too.
            tip = yield self.read_wbtip(itip_id)
            self.assertNotIn('IRRELEVANT_PERSONAL_DATA', self.comment_content(tip, comment['id']))
            self.assertIn(mask, self.comment_content(tip, comment['id']))
            self.assertIn(mask, self.answer_value(tip, field_id, entry))

            # Restore the permission for the next report iteration.
            yield self.set_redaction_privileges(receiver_id, True)

    @inlineCallbacks
    def test_temporary_redaction_masks_whistleblower_identity(self):
        # The whistleblower identity is masked on the consumption-time pass
        # (redact_report, shared by the rtip detail, wbtip and export paths): a
        # temporary mask over an identity field must hide it from a non-privileged
        # recipient while a privileged one keeps reading it. The identity is
        # extracted from the questionnaire answers and, unlike them, is not
        # indexed at read time, so it is matched by reference id only -- masking
        # it as a plain answer (which requires an 'index') would raise KeyError.
        mask = chr(0x2591)
        identity_field_id = 'question_whistleblower_identity_name'

        def build_report(itip_id):
            return {
                'id': itip_id,
                'questionnaires': [],
                'comments': [],
                'wbfiles': [],
                'rfiles': [],
                'data': {'whistleblower_identity': {
                    identity_field_id: [{'value': 'IRRELEVANT_PERSONAL_DATA identity'}]
                }}
            }

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            itip_id = rtip_desc['id']
            receiver_id = rtip_desc['receiver_id']

            yield self.add_redaction(itip_id, identity_field_id, [{'start': 0, 'end': 100}])

            # A privileged recipient reads the original identity.
            report = yield rtip.redact_report(SimpleNamespace(user_id=receiver_id), build_report(itip_id))
            self.assertEqual(report['data']['whistleblower_identity'][identity_field_id][0]['value'],
                             'IRRELEVANT_PERSONAL_DATA identity')

            # A recipient without the permission reads the masked identity.
            yield self.set_redaction_privileges(receiver_id, False)
            report = yield rtip.redact_report(SimpleNamespace(user_id=receiver_id), build_report(itip_id))
            value = report['data']['whistleblower_identity'][identity_field_id][0]['value']
            self.assertNotIn('IRRELEVANT_PERSONAL_DATA', value)
            self.assertIn(mask, value)

            yield self.set_redaction_privileges(receiver_id, True)

    @inlineCallbacks
    def test_an_export_masks_for_every_recipient(self):
        # A recipient with the permission to mask reads the original content in
        # the report, but an export carries it masked as for everybody else
        mask = chr(0x2591)
        identity_field_id = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        comment_id = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'

        def build_report(itip_id):
            return {
                'id': itip_id,
                'questionnaires': [],
                'comments': [{'id': comment_id, 'content': 'IRRELEVANT_PERSONAL_DATA comment'}],
                'wbfiles': [],
                'rfiles': [],
                'data': {'whistleblower_identity': {
                    identity_field_id: [{'value': 'IRRELEVANT_PERSONAL_DATA identity'}]
                }}
            }

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            itip_id = rtip_desc['id']
            receiver_id = rtip_desc['receiver_id']

            yield self.add_redaction(itip_id, identity_field_id, [{'start': 0, 'end': 100}])
            yield self.add_redaction(itip_id, comment_id, [{'start': 0, 'end': 100}])

            report = yield rtip.redact_report(SimpleNamespace(user_id=receiver_id), build_report(itip_id))
            self.assertEqual(report['comments'][0]['content'], 'IRRELEVANT_PERSONAL_DATA comment')

            report = yield rtip.redact_report(SimpleNamespace(user_id=receiver_id), build_report(itip_id), enforce=True)
            identity = report['data']['whistleblower_identity'][identity_field_id][0]['value']
            self.assertNotIn('IRRELEVANT_PERSONAL_DATA', identity)
            self.assertIn(mask, identity)
            self.assertNotIn('IRRELEVANT_PERSONAL_DATA', report['comments'][0]['content'])
            self.assertIn(mask, report['comments'][0]['content'])


class TestWhistleblowerFileDownload(helpers.TestHandlerWithPopulatedDB):
    _handler = rtip.WhistleblowerFileDownload

    @transact
    def set_antivirus_enabled(self, session, enabled):
        db_set_config_variable(session, 1, 'antivirus_enabled', enabled)

    @transact
    def set_wbfile_antivirus_state(self, session, file_id, state):
        db_set_config_variable(session, 1, 'antivirus_enabled', True)
        ifile = session.query(models.InternalFile) \
                       .join(models.WhistleblowerFile,
                             models.InternalFile.id == models.WhistleblowerFile.internalfile_id) \
                       .filter(models.WhistleblowerFile.id == file_id).one()
        ifile.state = state
        ifile.verification_date = datetime_now()


    @inlineCallbacks
    def test_get(self):
        yield self.perform_minimal_submission_actions()
        yield Delivery().run()

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            wbfile_ids = yield self.get_wbfiles(rtip_desc['rtip_id'])
            for wbfile_id in wbfile_ids:
                handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
                yield handler.get(wbfile_id)
                self.assertNotEqual(handler.request.getResponseBody(), '')

    @transact
    def bind_files_to_identity(self, session, itip_id):
        # Make the files of a report the ones of a field of the identity of
        # the whistleblower, as archived in the schema of its questionnaire
        field_id = str(uuid4())

        for ifile in session.query(models.InternalFile) \
                            .filter(models.InternalFile.internaltip_id == itip_id):
            ifile.reference_id = field_id

        # An archived schema is not updated: the answers are given a new one
        aqs = models.ArchivedSchema()
        aqs.hash = crypto.sha256(field_id.encode()).decode()
        aqs.schema = [{
            'id': str(uuid4()),
            'children': [{
                'id': str(uuid4()),
                'template_id': 'whistleblower_identity',
                'type': 'fieldgroup',
                'children': [{'id': field_id, 'type': 'fileupload'}]
            }]
        }]
        session.add(aqs)

        session.query(models.InternalTipAnswers) \
               .filter(models.InternalTipAnswers.internaltip_id == itip_id) \
               .update({'questionnaire_hash': aqs.hash})

    @transact
    def add_identityaccessrequest(self, session, itip_id, user_id, reply):
        iar = models.IdentityAccessRequest()
        iar.internaltip_id = itip_id
        iar.request_user_id = user_id
        iar.request_motivation = ''
        iar.reply = reply
        session.add(iar)

    @inlineCallbacks
    def test_identity_files_are_served_only_if_access_is_authorized(self):
        # The files of the identity of the whistleblower are not listed while
        # the access to the identity is not authorized (see serialize_rtip):
        # the download applies the same rule, not relying on their ids being
        # unknown to the recipient.
        yield self.perform_minimal_submission_actions()
        yield Delivery().run()

        rtip_desc = (yield self.get_rtips())[0]
        wbfile_ids = yield self.get_wbfiles(rtip_desc['rtip_id'])
        self.assertTrue(wbfile_ids)

        yield self.bind_files_to_identity(rtip_desc['id'])

        rtip_desc = (yield self.get_rtips())[0]
        self.assertEqual(rtip_desc['wbfiles'], [])

        # Nor they are masked or removed, by a redaction
        ifile_ids = yield self.get_ifiles_by_wbtip_id(rtip_desc['id'])
        handler = self.request({'internaltip_id': rtip_desc['id'], 'reference_id': ifile_ids[0],
                                'temporary_redaction': [{'start': '-inf', 'end': 'inf'}]},
                               role='receiver', user_id=rtip_desc['receiver_id'],
                               handler_cls=rtip.RTipRedactionCollection)
        yield self.assertFailure(handler.post(), errors.ResourceNotFound)

        for reply in ['pending', 'denied']:
            handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
            yield self.assertFailure(handler.get(wbfile_ids[0]), errors.ResourceNotFound)
            yield self.add_identityaccessrequest(rtip_desc['id'], rtip_desc['receiver_id'], reply)

        handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
        yield self.assertFailure(handler.get(wbfile_ids[0]), errors.ResourceNotFound)

        yield self.add_identityaccessrequest(rtip_desc['id'], rtip_desc['receiver_id'], 'authorized')

        # An authorization is definitive, also if followed by other requests
        yield self.add_identityaccessrequest(rtip_desc['id'], rtip_desc['receiver_id'], 'denied')

        rtip_desc = (yield self.get_rtips())[0]
        self.assertEqual(rtip_desc['iar']['reply'], 'authorized')
        self.assertEqual(len(rtip_desc['wbfiles']), len(wbfile_ids))

        handler = self.request(role='receiver', user_id=rtip_desc['receiver_id'])
        yield handler.get(wbfile_ids[0])
        self.assertNotEqual(handler.request.getResponseBody(), '')


class TestRedactionWithoutEncryption(helpers.TestHandlerWithPopulatedDB):
    _handler = rtip.RTipRedactionCollection

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        State.tenants[1].cache.encryption = False
        yield self.perform_minimal_submission_actions()

    @inlineCallbacks
    def test_redact_comment(self):
        # A report created with the encryption disabled has no key: the
        # comment redacted is stored in clear, as it was
        rtip_desc = (yield self.get_rtips())[0]

        comment = yield rtip.create_comment(1, rtip_desc['receiver_id'], rtip_desc['id'], 'masked comment')

        body = {
            'internaltip_id': rtip_desc['id'],
            'reference_id': comment['id'],
            'entry': '0',
            'permanent_redaction': [],
            'temporary_redaction': [{'start': 0, 'end': 5}]
        }

        yield self.request(body, role='receiver', user_id=rtip_desc['receiver_id']).post()

        redaction_id = (yield self.get_rtips())[0]['redactions'][0]['id']
        body.update({'id': redaction_id, 'operation': 'redact', 'content_type': 'comment',
                     'permanent_redaction': [{'start': 0, 'end': 5}], 'temporary_redaction': []})

        tip, _ = yield rtip.get_rtip(1, rtip_desc['receiver_id'], rtip_desc['id'], 'en')
        yield rtip.update_redaction(1, redactor(rtip_desc['receiver_id']), redaction_id, body, tip)

        tip, _ = yield rtip.get_rtip(1, rtip_desc['receiver_id'], rtip_desc['id'], 'en')
        contents = {c['id']: c['content'] for c in tip['comments']}
        self.assertEqual(contents[comment['id']], chr(0x2588) * 6 + ' comment')


    @inlineCallbacks
    def test_answer_masked_is_read_by_who_cannot_unmask_it(self):
        # The answers of a report without a key, masked, are read by the
        # recipients without the permission to unmask them and by the
        # whistleblower with the mask
        rtip_desc = (yield self.get_rtips())[0]

        tip, _ = yield rtip.get_rtip(1, rtip_desc['receiver_id'], rtip_desc['id'], 'en')
        answers = tip['questionnaires'][0]['answers']
        field_id = next(k for k, v in answers.items()
                        if isinstance(v, list) and v and isinstance(v[0].get('value'), str) and len(v[0]['value']) > 1)

        yield self.add_redaction(rtip_desc['id'], field_id, [{'start': 0, 'end': 0}])

        tip, _ = yield rtip.get_rtip(1, rtip_desc['receiver_id'], rtip_desc['id'], 'en')
        value = tip['questionnaires'][0]['answers'][field_id][0]['value']

        tip = yield rtip.redact_report(SimpleNamespace(user_id='not-a-user'), tip)
        self.assertEqual(tip['questionnaires'][0]['answers'][field_id][0]['value'], chr(0x2591) + value[1:])


class TestIdentityAccessRequestWithoutEncryption(helpers.TestHandlerWithPopulatedDB):
    _handler = rtip.IdentityAccessRequestsCollection

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        State.tenants[1].cache.encryption = False
        yield self.perform_minimal_submission_actions()

    @inlineCallbacks
    def test_post(self):
        # A report created with the encryption disabled has no key: the
        # motivation is kept in clear, as the custodians read it
        rtip_desc = (yield self.get_rtips())[0]

        handler = self.request({'request_motivation': 'motivation'}, role='receiver', user_id=rtip_desc['receiver_id'])
        yield handler.post(rtip_desc['id'])

        requests = yield custodian.get_identityaccessrequest_list(1, self.dummy_custodian['id'], helpers.USER_PRV_KEY)
        self.assertEqual([r['request_motivation'] for r in requests], ['motivation'])


class TestIdentityAccessRequestsCollection(helpers.TestHandlerWithPopulatedDB):
    _handler = rtip.IdentityAccessRequestsCollection

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        yield self.perform_minimal_submission_actions()

    @inlineCallbacks
    def test_post(self):
        body = {
            'request_motivation': ''
        }

        rtip_descs = yield self.get_rtips()
        for rtip_desc in rtip_descs:
            handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
            yield handler.post(rtip_desc['id'])

    @transact
    def remove_user_key(self, session, user_id):
        with allow_key_change(session):
            session.query(models.User).filter(models.User.id == user_id).update({'crypto_pub_key': ''}, synchronize_session=False)

    @inlineCallbacks
    def test_request_is_addressed_to_the_custodians_having_a_key(self):
        # A custodian still to perform the first login has no key: the
        # request is addressed to the others, and refused when there is no other
        body = {
            'request_motivation': ''
        }

        rtip_desc = (yield self.get_rtips())[0]

        custodian2 = yield helpers.create_user(1, None, self.get_dummy_user('custodian', 'custodian2'), 'en')
        yield self.remove_user_key(custodian2['id'])

        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
        iar = yield handler.post(rtip_desc['id'])
        self.assertEqual(iar['reply'], 'pending')

        # Only the custodians it is addressed to are told of it: the others
        # would not find it
        @transact
        def notified(session, user_id):
            address = session.query(models.User.mail_address).filter(models.User.id == user_id).one()[0]
            return session.query(models.Mail).filter(models.Mail.address == address).count()

        self.assertTrue((yield notified(self.dummy_custodian['id'])))
        self.assertFalse((yield notified(custodian2['id'])))

        yield custodian.update_identityaccessrequest(1, self.dummy_custodian['id'], iar['id'],
                                                     {'reply': 'denied', 'reply_motivation': ''})

        yield self.remove_user_key(self.dummy_custodian['id'])

        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
        yield self.assertFailure(handler.post(rtip_desc['id']), errors.ForbiddenOperation)

    @inlineCallbacks
    def test_request_is_refused_while_a_pending_one_can_still_be_replied(self):
        # A recipient could otherwise issue requests over and over on the
        # same report, each of them mailed to every custodian.
        body = {
            'request_motivation': ''
        }

        rtip_desc = (yield self.get_rtips())[0]

        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
        iar = yield handler.post(rtip_desc['id'])
        self.assertEqual(iar['reply'], 'pending')

        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
        yield self.assertFailure(handler.post(rtip_desc['id']), errors.ForbiddenOperation)

        handler = self.request(body, role='receiver', user_id=self.dummy_receiver_2['id'])
        yield self.assertFailure(handler.post(rtip_desc['id']), errors.ForbiddenOperation)

        # The custodian the request was addressed to is not there anymore to
        # reply: the report is not left without a way to ask for the identity
        yield self.set_user_enabled(self.dummy_custodian['id'], False)

        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
        yield handler.post(rtip_desc['id'])

    @inlineCallbacks
    def test_authorized_request_prevails_over_the_following_ones(self):
        # A request issued while another one is pending is accepted when the
        # custodians of the first one are not there anymore to reply but,
        # denied, does not hide the identity that the first one has disclosed.
        body = {
            'request_motivation': ''
        }

        custodian2 = yield helpers.create_user(1, None, self.get_dummy_user('custodian', 'custodian2'), 'en')
        yield self.mock_users_keys()
        yield self.set_user_enabled(custodian2['id'], False)

        rtip_desc = (yield self.get_rtips())[0]

        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
        iar1 = yield handler.post(rtip_desc['id'])
        self.assertEqual(iar1['reply'], 'pending')

        # The custodian of the first request leaves and another one arrives
        yield self.set_user_enabled(self.dummy_custodian['id'], False)
        yield self.set_user_enabled(custodian2['id'], True)

        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
        iar2 = yield handler.post(rtip_desc['id'])
        self.assertEqual(iar2['reply'], 'pending')

        # The custodian of the first request comes back and authorizes it
        yield self.set_user_enabled(self.dummy_custodian['id'], True)

        yield custodian.update_identityaccessrequest(1, self.dummy_custodian['id'], iar1['id'],
                                                     {'reply': 'authorized', 'reply_motivation': ''},
                                                     helpers.USER_PRV_KEY)

        yield custodian.update_identityaccessrequest(1, custodian2['id'], iar2['id'],
                                                     {'reply': 'denied', 'reply_motivation': ''},
                                                     helpers.USER_PRV_KEY)

        rtip_desc = (yield self.get_rtips())[0]
        self.assertEqual(rtip_desc['iar']['id'], iar1['id'])
        self.assertEqual(rtip_desc['iar']['reply'], 'authorized')

        # Once authorized no other request is accepted
        handler = self.request(body, role='receiver', user_id=rtip_desc['receiver_id'])
        yield self.assertFailure(handler.post(rtip_desc['id']), errors.ForbiddenOperation)
