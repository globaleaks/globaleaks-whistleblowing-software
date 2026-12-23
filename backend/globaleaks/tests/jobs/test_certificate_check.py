import copy

from datetime import timedelta
from unittest.mock import patch

from OpenSSL.crypto import FILETYPE_PEM, load_certificate
from twisted.internet.defer import inlineCallbacks, succeed

from globaleaks import models
from globaleaks.db import refresh_tenant_cache
from globaleaks.handlers.admin import https
from globaleaks.jobs import certificate_check
from globaleaks.jobs.certificate_check import CertificateCheck
from globaleaks.models.config import ConfigFactory
from globaleaks.orm import transact
from globaleaks.tests import helpers
from globaleaks.utils import letsencrypt

EXPIRATION = letsencrypt.convert_asn1_date(
    load_certificate(FILETYPE_PEM, helpers.HTTPS_DATA['cert']).get_notAfter())


# The certificate of the tests lasts ten years: it is due for renewal when a
# third of them is left, and its renewal is reported as failing from the half
# of that time
FAR, DUE, LATE = 2000, 1000, 300


class TestCertificateCheck(helpers.TestGLWithPopulatedDB):
    """
    The certificate of a site is watched: one issued by the ACME CA is renewed
    on its own when the CA asks for it or a third of its lifetime is left, and
    one that cannot be renewed has the administrators of the site warned.
    """
    @inlineCallbacks
    def setUp(self):
        yield super().setUp()

        yield self.configure_https(acme=False)

        # the map of the served configurations is global to the process: what a
        # test before has left in it would answer for this one
        self.state.snimap.configs_by_tid.clear()

        self.job = CertificateCheck()

        # what the CA says about the renewal of the certificate
        self.window = {'return_value': None}

    @transact
    def db_configure_https(self, session, acme):
        config = ConfigFactory(session, 1)
        config.set_val('https_enabled', True)
        config.set_val('https_key', helpers.HTTPS_DATA['key'])
        config.set_val('https_cert', helpers.HTTPS_DATA['cert'])
        config.set_val('https_chain', helpers.HTTPS_DATA['chain'])
        config.set_val('acme', acme)

    @inlineCallbacks
    def configure_https(self, acme):
        yield self.db_configure_https(acme)
        yield refresh_tenant_cache()

    @inlineCallbacks
    def check(self, days):
        with patch.object(CertificateCheck, 'sleep', lambda *_: succeed(None)), \
             patch.object(certificate_check, 'datetime_now', lambda: EXPIRATION - timedelta(days=days)), \
             patch.object(letsencrypt, 'get_renewal_window', **self.window) as self.asked:
            yield self.job.operation()

    @inlineCallbacks
    def renewal(self, days, outcome):
        with patch.object(https.letsencrypt, 'request_new_certificate', **outcome) as request:
            yield self.check(days)

        return request

    @inlineCallbacks
    def test_a_certificate_far_from_its_expiration_raises_no_alarm(self):
        yield self.check(30)

        yield self.test_model_count(models.Mail, 0)

    @inlineCallbacks
    def test_the_admins_are_warned_in_the_last_week_of_validity(self):
        yield self.check(3)

        yield self.test_model_count(models.Mail, 1)

    @transact
    def admins_opt_out_of_notifications(self, session):
        session.query(models.User).filter(models.User.tid == 1, models.User.role == 'admin') \
                                  .update({'notification': False})

    @inlineCallbacks
    def test_only_the_admins_who_asked_for_notifications_are_warned(self):
        yield self.admins_opt_out_of_notifications()

        yield self.check(3)

        yield self.test_model_count(models.Mail, 0)

    @inlineCallbacks
    def test_the_warning_is_withheld_when_admin_notifications_are_off(self):
        self.state.tenants[1].cache.notification.enable_admin_notification_emails = False

        yield self.check(3)

        yield self.test_model_count(models.Mail, 0)

    @inlineCallbacks
    def test_a_site_without_https_is_not_checked(self):
        self.state.tenants[1].cache.https_enabled = False
        # were it looked at, this would not even parse
        self.state.tenants[1].cache.https_cert = 'not a certificate'

        yield self.check(3)

        yield self.test_model_count(models.Mail, 0)

    @inlineCallbacks
    def test_a_site_whose_check_fails_does_not_prevent_the_check_of_the_others(self):
        broken = copy.deepcopy(self.state.tenants[1])
        broken.cache.https_cert = 'not a certificate'

        # the broken site comes first
        self.patch(self.state, 'tenants', {2: broken, 1: self.state.tenants[1]})

        yield self.check(3)

        yield self.test_model_count(models.Mail, 1)

    @inlineCallbacks
    def test_an_acme_certificate_is_renewed_when_a_third_of_its_lifetime_is_left(self):
        yield self.configure_https(acme=True)

        request = yield self.renewal(DUE, {'return_value': (helpers.HTTPS_DATA['cert'],
                                                            helpers.HTTPS_DATA['chain'])})

        request.assert_called_once()
        self.assertEqual(request.call_args[0][0], self.state.tenants[1].cache.hostname)
        # the CA is told which certificate the one requested replaces
        self.assertEqual(request.call_args[0][5], letsencrypt.certificate_id(helpers.HTTPS_DATA['cert']))
        # the site is served with what the CA issued, without a restart
        self.assertEqual(self.state.snimap.configs_by_tid[1]['ssl_cert'],
                         helpers.HTTPS_DATA['cert'])
        yield self.test_model_count(models.Mail, 0)

    @inlineCallbacks
    def test_an_acme_certificate_not_yet_due_is_left_as_it_is(self):
        yield self.configure_https(acme=True)

        request = yield self.renewal(FAR, {'return_value': None})

        self.asked.assert_called_once()
        request.assert_not_called()
        yield self.test_model_count(models.Mail, 0)

    @inlineCallbacks
    def test_an_acme_certificate_is_renewed_as_soon_as_the_ca_asks_for_it(self):
        yield self.configure_https(acme=True)

        now = EXPIRATION - timedelta(days=FAR)
        self.window = {'return_value': (now - timedelta(days=2), now - timedelta(days=1))}

        request = yield self.renewal(FAR, {'return_value': (helpers.HTTPS_DATA['cert'],
                                                            helpers.HTTPS_DATA['chain'])})

        request.assert_called_once()

    @inlineCallbacks
    def test_a_ca_not_telling_when_to_renew_does_not_prevent_the_renewal(self):
        yield self.configure_https(acme=True)

        self.window = {'side_effect': Exception('the CA is unreachable')}

        request = yield self.renewal(DUE, {'return_value': (helpers.HTTPS_DATA['cert'],
                                                            helpers.HTTPS_DATA['chain'])})

        request.assert_called_once()

    @inlineCallbacks
    def test_the_ca_is_not_asked_about_a_certificate_it_has_not_issued(self):
        yield self.check(FAR)

        self.asked.assert_not_called()

    @inlineCallbacks
    def test_a_failed_renewal_is_retried_in_silence_until_half_of_the_time_left(self):
        yield self.configure_https(acme=True)

        request = yield self.renewal(DUE, {'side_effect': Exception('the CA is unreachable')})

        request.assert_called_once()
        self.assertNotIn(1, self.state.snimap.configs_by_tid)
        yield self.test_model_count(models.Mail, 0)

    @inlineCallbacks
    def test_a_renewal_still_failing_past_half_of_the_time_left_is_reported_to_the_admins(self):
        yield self.configure_https(acme=True)

        yield self.renewal(LATE, {'side_effect': Exception('the CA is unreachable')})

        yield self.test_model_count(models.Mail, 1)

    @inlineCallbacks
    def test_a_renewal_that_fails_yields_no_configuration(self):
        yield self.configure_https(acme=True)

        with patch.object(https.letsencrypt, 'request_new_certificate',
                          side_effect=Exception('the CA is unreachable')):
            tls_config = yield self.job.renew_certificate(1)

        self.assertFalse(tls_config)

    @inlineCallbacks
    def test_the_certificate_given_in_files_is_read_again_every_day(self):
        with patch.object(self.state.settings, 'tls_cert_file', 'tls.crt'), \
             patch.object(self.state.settings, 'tls_key_file', 'tls.key'), \
             patch.object(self.state.snimap, 'load_files', return_value=None) as load_files, \
             patch.object(certificate_check.log, 'info') as info:
            yield self.check(30)

        load_files.assert_called_once_with('tls.crt', 'tls.key')
        # files equal to the ones in use are no news
        info.assert_not_called()

    @inlineCallbacks
    def test_a_renewed_certificate_in_files_is_logged(self):
        cert = load_certificate(FILETYPE_PEM, helpers.HTTPS_DATA['cert'])

        with patch.object(self.state.settings, 'tls_cert_file', 'tls.crt'), \
             patch.object(self.state.settings, 'tls_key_file', 'tls.key'), \
             patch.object(self.state.snimap, 'load_files', return_value=cert), \
             patch.object(certificate_check.log, 'info') as info:
            yield self.check(30)

        info.assert_called_once()
        self.assertEqual(info.call_args[0][1], EXPIRATION)

    @inlineCallbacks
    def test_a_certificate_in_files_that_cannot_be_read_again_is_logged(self):
        with patch.object(self.state.settings, 'tls_cert_file', 'tls.crt'), \
             patch.object(self.state.settings, 'tls_key_file', 'tls.key'), \
             patch.object(self.state.snimap, 'load_files', side_effect=OSError('missing')), \
             patch.object(certificate_check.log, 'err') as err:
            yield self.check(30)

        err.assert_called_once()

    @inlineCallbacks
    def test_without_a_certificate_in_files_nothing_is_read(self):
        with patch.object(self.state.snimap, 'load_files') as load_files:
            yield self.check(30)

        load_files.assert_not_called()
