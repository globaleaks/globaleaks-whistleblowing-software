import secrets

from datetime import timedelta

from twisted.internet.defer import inlineCallbacks
from twisted.internet.threads import deferToThread

from OpenSSL.crypto import load_certificate, FILETYPE_PEM

from globaleaks.handlers.admin.https import acme_cert_request
from globaleaks.handlers.admin.node import db_admin_serialize_node
from globaleaks.handlers.admin.notification import db_get_notification
from globaleaks.handlers.admin.user import db_get_users
from globaleaks.jobs.job import DailyJob
from globaleaks.orm import transact
from globaleaks.settings import Settings
from globaleaks.utils import letsencrypt
from globaleaks.utils.log import log
from globaleaks.utils.utility import datetime_now


class CertificateCheck(DailyJob):
    interval = 24 * 3600

    # A certificate uploaded by an admin is notified as expiring a week
    # before its expiration.
    #
    # A certificate issued by the ACME CA is renewed when the CA asks for it
    # or, at the latest, when a third of its lifetime is left; the failure of
    # the renewal is notified when half of that time has gone: this limits the
    # number of emails sent, enabling days of failing retries in silence.
    notify_expr_within = 7

    @transact
    def certificate_mail_creation(self, session, mail_type, tid, expiration_date):
        notif = self.state.tenants[tid].cache.notification
        if notif and not notif.enable_admin_notification_emails:
            return

        for user_desc in db_get_users(session, tid, 'admin'):
            if not user_desc['notification']:
                continue

            lang = user_desc['language']

            template_vars = {
                'type': mail_type,
                'node': db_admin_serialize_node(session, tid, lang),
                'notification': db_get_notification(session, tid, lang),
                'expiration_date': expiration_date,
                'user': user_desc,
            }

            self.state.format_and_send_mail(session, tid, user_desc['mail_address'], template_vars)

    @inlineCallbacks
    def renewal_window(self, tid, cert):
        try:
            window = yield deferToThread(letsencrypt.get_renewal_window, Settings.acme_directory_url, cert)
        except Exception as e:
            log.info('Unable to ask the CA when to renew the HTTPS certificate (%s)', e, tid=tid)
            window = None

        return window

    def reload_tls_files(self):
        # Who provides the files renews them: they are read again every day, and a
        # read that fails keeps serving the certificate in use
        try:
            cert = self.state.snimap.load_files(self.state.settings.tls_cert_file,
                                                self.state.settings.tls_key_file)
        except Exception as e:
            log.err('Unable to reload the TLS certificate (%s)', e)
            return

        if cert is not None:
            log.info('The TLS certificate was renewed, valid until %s',
                     letsencrypt.convert_asn1_date(cert.get_notAfter()))

    @inlineCallbacks
    def renew_certificate(self, tid):
        try:
            tls_config = yield acme_cert_request(tid)
        except Exception as e:
            log.err('Automatic HTTPS renewal failed (%s)', e, tid=tid)
            return False

        return tls_config

    @inlineCallbacks
    def check_certificate(self, tid):
        https_cert = self.state.tenants[tid].cache['https_cert']
        cert = load_certificate(FILETYPE_PEM, https_cert)
        not_before = letsencrypt.convert_asn1_date(cert.get_notBefore())
        expiration_date = letsencrypt.convert_asn1_date(cert.get_notAfter())

        if self.state.tenants[tid].cache['acme']:
            window = yield self.renewal_window(tid, https_cert)

            if letsencrypt.renewal_due(datetime_now(), not_before, expiration_date, window,
                                       https_cert, timedelta(seconds=self.interval)):
                tls_config = yield self.renew_certificate(tid)

                if tls_config:
                    self.state.snimap.unload(tid)
                    self.state.snimap.load(tid, tls_config)
                else:
                    # Send an email to the admin cause this requires user intervention
                    backstop = letsencrypt.renewal_backstop(not_before, expiration_date)
                    if datetime_now() > expiration_date - (expiration_date - backstop) / 2:
                        yield self.certificate_mail_creation('https_certificate_renewal_failure', tid, expiration_date)

        # Regular certificates expiration checks
        elif datetime_now() > expiration_date - timedelta(self.notify_expr_within):
            log.info('The HTTPS Certificate is expiring on %s', expiration_date, tid=tid)
            yield self.certificate_mail_creation('https_certificate_expiration', tid, expiration_date)

    @inlineCallbacks
    def operation(self):
        # Randomize the execution of certificates checks and renewals
        # https://letsencrypt.org/docs/faq/#why-should-my-let-s-encrypt-acme-client-run-at-a-random-time
        yield self.sleep((1 + secrets.randbelow(3)) * 3600 + 900 + secrets.randbelow(1801))

        if self.state.settings.tls_cert_file:
            self.reload_tls_files()

        for tid in list(self.state.tenants.keys()):
            if tid not in self.state.tenants or not self.state.tenants[tid].cache['https_enabled']:
                continue

            # A tenant whose check fails, as one with a certificate that
            # cannot be loaded or one deleted while it is checked, is skipped:
            # the failure would otherwise end the check of all the others.
            try:
                yield self.check_certificate(tid)
            except Exception as e:
                log.err('Unable to check the HTTPS certificate (%s)', e, tid=tid)

            yield self.sleep(15)
