
from twisted.internet.defer import inlineCallbacks

from globaleaks import models
from globaleaks.handlers.admin import tenant
from globaleaks.handlers.admin.user_profile import db_create_user_profile
from globaleaks.handlers.base import BaseHandler
from globaleaks.models import config
from globaleaks.models.config import ConfigFactory, DEFAULT_PROFILE_ID, db_get_config_variable, \
    db_set_config_variable
from globaleaks.orm import transact, tw
from globaleaks.rest import errors
from globaleaks.tests import helpers


def get_dummy_tenant_desc(subdomain='subdomain'):
    return {
        'label': 'tenant-xxx',
        'active': True,
        'name': 'GlobaLeaks',
        'subdomain': subdomain,
        'profile': 'default'
    }


class TestTenantCollection(helpers.TestHandlerWithPopulatedDB):
    _handler = tenant.TenantCollection

    @inlineCallbacks
    def test_get(self):
        n = 3

        for i in range(n):
            yield tenant.create(get_dummy_tenant_desc('subdomain-%d' % i))

        handler = self.request(role='admin')
        response = yield handler.get()

        self.assertEqual(len(response), self.population_of_tenants + n)

    @inlineCallbacks
    def test_get_names_the_profile_of_each_site(self):
        profile = yield tenant.create({'name': 'A profile',
                                       'active': True,
                                       'subdomain': '',
                                       'profile': 'default'}, is_profile=True)

        uuid = yield tw(config.db_get_config_variable, profile['id'], 'uuid')

        desc = get_dummy_tenant_desc('subdomain-profiled')
        desc['profile'] = uuid
        site = yield tenant.create(desc)

        handler = self.request(role='admin')
        response = yield handler.get()

        by_id = {t['id']: t for t in response}
        self.assertEqual(by_id[site['id']]['profile'], uuid)
        self.assertEqual(by_id[profile['id']]['uuid'], uuid)
        self.assertEqual(by_id[1]['profile'], 'default')

    @inlineCallbacks
    def test_post(self):
        r = {}
        for i in range(0, 3):
            handler = self.request(get_dummy_tenant_desc('subdomain-%d' % i), role='admin')
            t = yield handler.post()
            r[i] = yield tw(config.db_get_config_variable, t['id'], 'receipt_salt')

        # Checks that the salt is actually modified from create to another
        self.assertNotEqual(r[0], r[1])
        self.assertNotEqual(r[1], r[2])
        self.assertNotEqual(r[2], r[0])

    @inlineCallbacks
    def test_post_refreshes_only_the_new_tenant(self):
        handler = self.request(get_dummy_tenant_desc('subdomain-new'), role='admin')
        t = yield handler.post()

        self.assertNotEqual(t['id'], 1)
        self.assertEqual(handler.invalidate_cache_tid, t['id'])

    @inlineCallbacks
    def test_post_gives_the_site_the_language_of_the_platform(self):
        yield tw(config.db_set_config_variable, 1, 'default_language', 'it')

        handler = self.request(get_dummy_tenant_desc('subdomain-it'), role='admin')
        t = yield handler.post()

        language = yield tw(config.db_get_config_variable, t['id'], 'default_language')
        self.assertEqual(language, 'it')

    @inlineCallbacks
    def test_post_rejects_duplicate_subdomain(self):
        # Tenant 2 already owns the subdomain 'tenant-2'
        handler = self.request(get_dummy_tenant_desc('tenant-2'), role='admin')
        yield self.assertFailure(handler.post(), errors.ForbiddenOperation)

    @inlineCallbacks
    def test_post_rejects_subdomain_colliding_with_hostname(self):
        # A hostname starting with the requested label blocks the subdomain
        yield tw(config.db_set_config_variable, 2, 'hostname', 'pippo.example.org')

        handler = self.request(get_dummy_tenant_desc('pippo'), role='admin')
        yield self.assertFailure(handler.post(), errors.ForbiddenOperation)


class TestTenantInstance(helpers.TestHandlerWithPopulatedDB):
    _handler = tenant.TenantInstance

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)
        t = yield tenant.create(get_dummy_tenant_desc())
        t['profile'] = 'default'
        self.handler = self.request(t, role='admin')

    def test_get(self):
        return self.handler.get(4)

    def test_put(self):
        return self.handler.put(4)

    @inlineCallbacks
    def test_put_and_delete_refresh_only_the_tenant_changed(self):
        yield self.handler.put(4)
        self.assertEqual(self.handler.invalidate_cache_tid, 4)

        handler = self.request(role='admin')
        yield handler.delete(4)
        self.assertEqual(handler.invalidate_cache_tid, 4)

    @inlineCallbacks
    def test_the_refresh_of_the_root_tenant_alone_leaves_the_others(self):
        self.state.tenants[2].cache['languages_enabled'] = ['as before']
        self.state.tenants[1].cache['languages_enabled'] = ['as before']

        yield tw(db_refresh_tenant_cache, 1, True)

        self.assertEqual(self.state.tenants[2].cache['languages_enabled'], ['as before'])
        self.assertNotEqual(self.state.tenants[1].cache['languages_enabled'], ['as before'])

    @inlineCallbacks
    def test_put_rejects_duplicate_subdomain(self):
        # Tenant 4 must not be able to take the subdomain owned by tenant 2
        handler = self.request(get_dummy_tenant_desc('tenant-2'), role='admin')
        yield self.assertFailure(handler.put(4), errors.ForbiddenOperation)

    def test_delete(self):
        return self.request(None, role='admin').delete(4)

    def test_delete_requires_confirmation(self):
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        return self.assertFailure(self.request(None, role='admin').delete(4), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_delete_with_confirmation(self):
        self.patch(BaseHandler, 'check_confirmation', BaseHandler.real_check_confirmation)

        confirmation = helpers.VALID_CONFIRMATION

        handler = self.request(None, role='admin', headers={'x-confirmation': confirmation})

        yield handler.delete(4)

@transact
def db_compose_profile(session, tid):
    """
    Compose a profile as an administrator would: a channel, a questionnaire of
    its own and a user profile carrying its users to the channel
    """
    questionnaire = models.Questionnaire()
    questionnaire.tid = tid
    questionnaire.name = 'intake'
    session.add(questionnaire)
    session.flush()

    step = models.Step()
    step.questionnaire_id = questionnaire.id
    step.label = {'en': 'step'}
    step.order = 0
    session.add(step)

    context = models.Context()
    context.tid = tid
    context.name = {'en': 'Channel of the profile'}
    context.questionnaire_id = questionnaire.id
    context.tip_timetolive = 30
    session.add(context)
    session.flush()

    profile = db_create_user_profile(session, tid, {
        'name': 'Recipients of the profile',
        'role': 'receiver',
        'roles': ['receiver'],
        'contexts': [context.id],
        'permissions': {'can_send_communications': True}
    }, sync_users=False)

    return {'questionnaire_id': questionnaire.id,
            'context_id': context.id,
            'profile_id': profile['id']}


@transact
def db_declare_exchange_channel(session, tid):
    """
    Declare on an object a channel the exchanges run through
    """
    channel = models.Context()
    channel.tid = tid
    channel.exchange = True
    channel.name = {'en': 'Channel of the exchanges'}
    session.add(channel)
    session.flush()

    return channel.id


@transact
def db_read_profile(session, tid):
    contexts = session.query(models.Context) \
                      .filter(models.Context.tid == tid).all()

    profiles = session.query(models.UserProfile) \
                      .filter(models.UserProfile.tid == tid).all()

    return {
        'contexts': [{'id': c.id,
                      'name': c.name,
                      'exchange': c.exchange,
                      'questionnaire_id': c.questionnaire_id,
                      'tip_timetolive': c.tip_timetolive} for c in contexts],
        'questionnaires': [q.id for q in session.query(models.Questionnaire)
                                                .filter(models.Questionnaire.tid == tid)],
        'profiles': [{'id': p.id,
                      'name': p.name,
                      'contexts': sorted(p.contexts_list),
                      'permissions': sorted(p.permissions_list)} for p in profiles]
    }


class TestProfileExportAndImport(helpers.TestHandlerWithPopulatedDB):
    """
    A profile composed on a platform is carried into another one whole: its
    variables, its questionnaires, its channels and the user profiles that
    name them.
    """
    _handler = tenant.TenantCollection

    @inlineCallbacks
    def setUp(self):
        yield helpers.TestHandlerWithPopulatedDB.setUp(self)

        profile = yield tenant.create(get_dummy_tenant_desc('exported'), is_profile=True)
        self.source_tid = profile['id']
        self.composed = yield db_compose_profile(self.source_tid)

    @inlineCallbacks
    def export(self):
        handler = self.request(role='admin')
        exported = yield tenant.get(handler, self.source_tid)
        return exported

    @inlineCallbacks
    def import_of(self, exported, subdomain='imported'):
        content = dict(exported)
        content['tenant'] = dict(exported['tenant'])
        content['tenant'].update(get_dummy_tenant_desc(subdomain))

        handler = self.request(content, role='admin')
        imported = yield handler.post()

        return imported

    @inlineCallbacks
    def test_the_default_user_profile_is_the_one_carried(self):
        # The default user profile is a configuration variable naming a user
        # profile by id. Carried as it is, it would name a profile of the object
        # it was composed on, and the users created by default on the imported
        # object would get no profile at all
        yield tw(db_set_config_variable, self.source_tid, 'default_user_profile',
                 self.composed['profile_id'])

        exported = yield self.export()
        imported = yield self.import_of(exported)

        carried = yield db_read_profile(imported['id'])
        default = yield tw(db_get_config_variable, imported['id'], 'default_user_profile')

        self.assertNotEqual(default, self.composed['profile_id'])
        self.assertIn(default, [p['id'] for p in carried['profiles']])

    @inlineCallbacks
    def test_the_profile_is_carried_whole(self):
        exported = yield self.export()

        self.assertEqual([c['id'] for c in exported['contexts']],
                         [self.composed['context_id']])

        imported = yield self.import_of(exported)
        content = yield db_read_profile(imported['id'])

        # the channel is carried with what composes its reports and how long
        # they last, and the questionnaire it names is the one imported
        self.assertEqual(len(content['contexts']), 1)
        channel = content['contexts'][0]
        self.assertEqual(channel['name']['en'], 'Channel of the profile')
        self.assertEqual(channel['tip_timetolive'], 30)
        self.assertIn(channel['questionnaire_id'], content['questionnaires'])
        self.assertNotEqual(channel['questionnaire_id'],
                            self.composed['questionnaire_id'])

        # the user profile is carried with the roles it holds, the permissions
        # it grants and the channels its users are the recipients of
        self.assertEqual(len(content['profiles']), 1)
        profile = content['profiles'][0]
        self.assertEqual(profile['contexts'], [channel['id']])
        self.assertIn('can_send_communications', profile['permissions'])

    @inlineCallbacks
    def test_a_channel_of_the_exchanges_is_carried_for_what_it_is(self):
        yield db_declare_exchange_channel(self.source_tid)

        imported = yield self.import_of((yield self.export()), 'exchanging')
        content = yield db_read_profile(imported['id'])

        # what makes a channel one of the exchanges travels with it: the
        # exchanges themselves are established again where it is carried
        channels = {c['name']['en']: c for c in content['contexts']}
        self.assertTrue(channels['Channel of the exchanges']['exchange'])
        self.assertFalse(channels['Channel of the profile']['exchange'])


@transact
def db_compose_channel_on_a_questionnaire_of(session, tid, questionnaire_tid):
    """
    Compose on a site a channel of its own asking a questionnaire of somebody else
    """
    questionnaire = models.Questionnaire()
    questionnaire.tid = questionnaire_tid
    questionnaire.name = 'intake'
    session.add(questionnaire)
    session.flush()

    context = models.Context()
    context.tid = tid
    context.name = {'en': 'Channel of the site'}
    context.questionnaire_id = questionnaire.id
    session.add(context)

    return questionnaire.id


class TestSiteExportAndImport(helpers.TestHandlerWithPopulatedDB):
    """
    A site carried elsewhere keeps asking the questionnaires it reads from the profile it derives from
    """
    _handler = tenant.TenantCollection

    @inlineCallbacks
    def test_a_channel_keeps_the_questionnaire_of_the_profile(self):
        site = yield tenant.create(get_dummy_tenant_desc('exported'))
        questionnaire = yield db_compose_channel_on_a_questionnaire_of(site['id'], DEFAULT_PROFILE_ID)

        exported = yield tenant.get(self.request(role='admin'), site['id'])

        content = dict(exported)
        content['tenant'] = dict(exported['tenant'])
        content['tenant'].update(get_dummy_tenant_desc('imported'))
        imported = yield self.request(content, role='admin').post()

        carried = yield db_read_profile(imported['id'])
        self.assertEqual([c['questionnaire_id'] for c in carried['contexts']], [questionnaire])


@transact
def db_establish_exchange(session, source_tid, target_tid):
    """
    Establish an exchange between two objects, as the platform would
    """
    exchange = models.Exchange()
    exchange.type = 'transmission'
    exchange.source = ConfigFactory(session, source_tid).get_val('uuid')
    exchange.target = ConfigFactory(session, target_tid).get_val('uuid')
    session.add(exchange)
    session.flush()

    return exchange.id


@transact
def db_exchanges(session):
    return [exchange.id for exchange in session.query(models.Exchange)]


class TestTenantDeparture(helpers.TestHandlerWithPopulatedDB):
    """
    An exchange relates two objects of the platform and stands on both: the
    departure of either leaves it relating nothing, and it departs with it.
    """
    _handler = tenant.TenantInstance

    @inlineCallbacks
    def test_the_exchanges_of_a_site_depart_with_it(self):
        site = yield tenant.create(get_dummy_tenant_desc('departing'))

        incoming = yield db_establish_exchange(1, site['id'])
        outgoing = yield db_establish_exchange(site['id'], 1)
        untouched = yield db_establish_exchange(1, 2)

        yield tw(tenant.db_delete_tenant, 1, self.request(role='admin').session,
                 site['id'], None)

        self.assertEqual((yield db_exchanges()), [untouched])
        self.assertNotIn(incoming, (yield db_exchanges()))
        self.assertNotIn(outgoing, (yield db_exchanges()))

    @inlineCallbacks
    def test_the_exchanges_of_a_profile_depart_with_it(self):
        profile = yield tenant.create(get_dummy_tenant_desc('departing-profile'),
                                      is_profile=True)

        established = yield db_establish_exchange(1, profile['id'])
        untouched = yield db_establish_exchange(1, 2)

        yield tw(tenant.db_delete_tenant, 1, self.request(role='admin').session,
                 profile['id'], None)

        self.assertEqual((yield db_exchanges()), [untouched])
        self.assertNotIn(established, (yield db_exchanges()))
