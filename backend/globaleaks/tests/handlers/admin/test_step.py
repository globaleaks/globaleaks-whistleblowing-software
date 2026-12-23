from twisted.internet.defer import inlineCallbacks

from globaleaks import models
from globaleaks.handlers import admin
from globaleaks.handlers.admin.step import db_create_step
from globaleaks.orm import transact, tw
from globaleaks.rest import errors
from globaleaks.tests import helpers


class TestStepCollection(helpers.TestHandlerWithPopulatedDB):
    _handler = admin.step.StepCollection

    @inlineCallbacks
    def test_post(self):
        """
        Attempt to create a new step via a post request.
        """
        step = helpers.get_dummy_step()
        step['questionnaire_id'] = 'default'
        handler = self.request(step, role='admin')
        response = yield handler.post()
        self.assertIn('id', response)
        self.assertNotEqual(response.get('questionnaire_id'), None)

    @inlineCallbacks
    def test_put_order_elements(self):
        steps = []
        for _ in range(2):
            step = helpers.get_dummy_step()
            step['questionnaire_id'] = self.dummy_questionnaire['id']
            step = yield tw(db_create_step, 1, step, 'en')
            steps.append(step['id'])

        @transact
        def get_steps(session):
            return [x[0] for x in session.query(models.Step.id)
                                         .filter(models.Step.questionnaire_id == self.dummy_questionnaire['id'])
                                         .order_by(models.Step.order)]

        ids = (yield get_steps())[::-1]
        self.assertTrue(set(steps).issubset(ids))

        args = {'questionnaire_id': self.dummy_questionnaire['id'], 'ids': ids}
        handler = self.request({'operation': 'order_elements', 'args': args}, role='admin')
        yield handler.put()

        self.assertEqual((yield get_steps()), ids)

        # Each step is to be given an order, once
        for invalid in (ids[1:], ids[:1] * len(ids), ['unknown'] * len(ids), [{}] * len(ids), 'unknown', None):
            args = {'questionnaire_id': self.dummy_questionnaire['id'], 'ids': invalid}
            handler = self.request({'operation': 'order_elements', 'args': args}, role='admin')
            yield self.assertFailure(handler.put(), errors.InputValidationError)

        for args in ({}, {'ids': ids}, {'questionnaire_id': {}, 'ids': ids}):
            handler = self.request({'operation': 'order_elements', 'args': args}, role='admin')
            yield self.assertFailure(handler.put(), errors.InputValidationError)


class TestStepInstance(helpers.TestHandler):
    _handler = admin.step.StepInstance

    @inlineCallbacks
    def test_put(self):
        """
        Attempt to update a step, changing it presentation order
        """
        step = helpers.get_dummy_step()
        step['questionnaire_id'] = 'default'
        step = yield tw(db_create_step, 1, step, 'en')

        step['order'] = 666

        handler = self.request(step, role='admin')
        response = yield handler.put(step['id'])
        self.assertEqual(step['id'], response['id'])
        self.assertEqual(response['order'], 666)

    @inlineCallbacks
    def test_delete(self):
        """
        Create a new step, then attempt to delete it.
        """
        step = helpers.get_dummy_step()
        step['questionnaire_id'] = 'default'
        step = yield tw(db_create_step, 1, step, 'en')

        handler = self.request(role='admin')
        yield handler.delete(step['id'])
