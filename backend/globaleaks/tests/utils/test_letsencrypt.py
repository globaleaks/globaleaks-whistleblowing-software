import copy
import json
import os
import re

from unittest.mock import MagicMock, patch

from datetime import datetime, timedelta

import josepy
from acme import challenges, errors, messages
from cryptography.hazmat.primitives import serialization
from OpenSSL import crypto
from twisted.trial.unittest import TestCase

from globaleaks.tests import helpers
from globaleaks.utils import letsencrypt, tls

DIRECTORY_URL = 'https://acme.invalid/directory'

DIRECTORY = {
    'newAccount': 'https://acme.invalid/new-account',
    'newOrder': 'https://acme.invalid/new-order',
    'renewalInfo': 'https://acme.invalid/renewal-info',
    'meta': {
        'termsOfService': 'https://acme.invalid/terms'
    }
}

# the test certificate, as the CA identifies it
CERT_ID = 'f8ERs3TQeTOXLZNtvIdWEzoZb7Q.AJzpQ80f5Jms'

NOT_BEFORE = datetime(2026, 1, 1)

TOKEN = b'a token the CA hands out for the challenge'


def certificates_in(pem):
    return re.findall('-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----', pem, re.DOTALL)


class TestRunAcmeReg(TestCase):
    def test_format_asn1_date(self):
        s = b'20170827153000Z'

        d = letsencrypt.convert_asn1_date(s)

        self.assertEqual(d.year, 2017)
        self.assertEqual(d.month, 8)
        self.assertEqual(d.day, 27)

    def test_format_as1_date_from_certs(self):
        test_cases = [
            {'path': 'valid/cert.pem',
             'year': 2027,
             'month': 2,
             'day': 25,
             },
            {'path': 'invalid/expired_cert.pem',
             'year': 2017,
             'month': 2,
             'day': 4,
             },
            {'path': 'invalid/glbc_le_stage_cert.pem',
             'year': 2017,
             'month': 8,
             'day': 22,
             },
        ]

        for tc in test_cases:
            path = os.path.join(helpers.DATA_DIR, 'https', tc['path'])
            with open(path) as f:
                cert = crypto.load_certificate(crypto.FILETYPE_PEM, f.read())

            s = cert.get_notAfter()
            date = letsencrypt.convert_asn1_date(s)
            self.assertEqual(date.year, tc['year'])
            self.assertEqual(date.month, tc['month'])
            self.assertEqual(date.day, tc['day'])


class TestCertificateChain(TestCase):
    """
    What the CA hands back is one PEM: the certificate of the site first, its
    issuers after it. The two are told apart because the site is served its own
    certificate and the chain of its issuers separately.
    """
    def test_the_chain_is_split_into_the_certificate_and_its_issuers(self):
        cert, chain = letsencrypt.split_certificate_chain(helpers.HTTPS_DATA['cert'] +
                                                          helpers.HTTPS_DATA['chain'])

        self.assertEqual(cert, certificates_in(helpers.HTTPS_DATA['cert'])[0])
        self.assertEqual(chain, ''.join(certificates_in(helpers.HTTPS_DATA['chain'])))

    def test_a_lone_certificate_has_no_issuers(self):
        cert, chain = letsencrypt.split_certificate_chain(helpers.HTTPS_DATA['cert'])

        self.assertEqual(cert, certificates_in(helpers.HTTPS_DATA['cert'])[0])
        self.assertEqual(chain, '')


class TestChallengeSelection(TestCase):
    """
    The site can only prove its name over HTTP: among the challenges the CA
    offers, the HTTP-01 one is the only one that can be answered, and an order
    that does not offer it cannot be fulfilled at all.
    """
    def order_offering(self, *challs):
        offered = []
        for chall in challs:
            challb = MagicMock()
            challb.chall = chall
            offered.append(challb)

        authz = MagicMock()
        authz.body.challenges = offered

        order = MagicMock()
        order.authorizations = [authz]

        return order, offered

    def test_the_http01_challenge_is_picked_among_the_offered_ones(self):
        order, offered = self.order_offering(challenges.DNS01(token=TOKEN),
                                             challenges.HTTP01(token=TOKEN))

        self.assertIs(letsencrypt.select_http01_chall(order), offered[1])

    def test_an_order_offering_no_http01_challenge_cannot_be_fulfilled(self):
        order, _ = self.order_offering(challenges.DNS01(token=TOKEN))

        with self.assertRaisesRegex(Exception, 'HTTP-01'):
            letsencrypt.select_http01_chall(order)

    def test_the_answer_to_a_challenge_is_kept_as_given(self):
        self.assertEqual(letsencrypt.ChallTok('the answer').tok, 'the answer')


class TestAcmeClient(TestCase):
    """
    The client speaks to the CA it is pointed at, on behalf of the account
    whose key it holds: the directory of the CA says where the orders are to be
    placed and what terms are being agreed to.
    """
    def setUp(self):
        self.account_key = serialization.load_pem_private_key(helpers.HTTPS_DATA['key'].encode(), None)

        self.net = MagicMock()
        self.net.get.return_value.json.return_value = copy.deepcopy(DIRECTORY)

    def test_the_client_is_built_on_the_directory_of_the_ca(self):
        with patch.object(letsencrypt.client, 'ClientNetwork', return_value=self.net) as network:
            acme_client = letsencrypt.create_v2_client(DIRECTORY_URL, self.account_key)

        self.net.get.assert_called_once_with(DIRECTORY_URL)
        self.assertIs(acme_client.net, self.net)
        self.assertEqual(acme_client.directory['newOrder'], DIRECTORY['newOrder'])
        # the account is identified by its key, presented in the JOSE form
        self.assertIsInstance(network.call_args[0][0], josepy.JWKRSA)

    def test_the_terms_of_service_are_read_from_the_directory(self):
        with patch.object(letsencrypt.client, 'ClientNetwork', return_value=self.net):
            terms = letsencrypt.get_boulder_tos(DIRECTORY_URL, self.account_key)

        self.assertEqual(terms, DIRECTORY['meta']['termsOfService'])


class TestCertificateRequest(TestCase):
    """
    Getting a certificate is a sequence with the CA: an account, an order, a
    challenge answered over HTTP and, at the end of it, the certificate issued
    against a request signed by the key of the site.
    """
    def setUp(self):
        self.acme_client = MagicMock()

        self.challb = MagicMock()
        self.challb.chall = challenges.HTTP01(token=TOKEN)
        self.challb.response_and_validation.return_value = (MagicMock(), 'the validation of the challenge')

        authz = MagicMock()
        authz.body.challenges = [self.challb]

        self.order = MagicMock()
        self.order.authorizations = [authz]
        self.order.fullchain_pem = helpers.HTTPS_DATA['cert'] + helpers.HTTPS_DATA['chain']

        self.acme_client.new_order.return_value = self.order
        self.acme_client.poll_and_finalize.return_value = self.order

        self.exposed = {}

    def request(self, key=helpers.HTTPS_DATA['key'], **kwargs):
        with patch.object(letsencrypt, 'create_v2_client', return_value=self.acme_client) as create, \
             patch.object(letsencrypt, 'get_directory', return_value=copy.deepcopy(DIRECTORY)):
            result = letsencrypt.request_new_certificate('www.globaleaks.org', 'the account key',
                                                         key, self.exposed, DIRECTORY_URL, **kwargs)

        create.assert_called_once_with(DIRECTORY_URL, 'the account key')

        return result

    def test_the_certificate_issued_is_returned_with_its_chain(self):
        cert, chain = self.request()

        self.assertEqual(cert, certificates_in(helpers.HTTPS_DATA['cert'])[0])
        self.assertEqual(chain, ''.join(certificates_in(helpers.HTTPS_DATA['chain'])))

        self.acme_client.new_account.assert_called_once()
        self.acme_client.poll_and_finalize.assert_called_once_with(self.order)

    def test_the_order_is_placed_with_a_request_signed_by_the_key_of_the_site(self):
        cases = [("a key given as text", helpers.HTTPS_DATA['key']),
                 ("a key given as bytes", helpers.HTTPS_DATA['key'].encode())]

        for reason, key in cases:
            self.acme_client.new_order.reset_mock()

            self.request(key)

            csr = self.acme_client.new_order.call_args[0][0]
            self.assertIn(b'-----BEGIN CERTIFICATE REQUEST-----', csr,
                          f"{reason} does not produce a signing request")

    def test_the_challenge_is_exposed_under_its_token_and_answered(self):
        self.request()

        token = self.challb.chall.encode('token')
        self.assertIsInstance(self.exposed[token], letsencrypt.ChallTok)
        self.assertEqual(self.exposed[token].tok, 'the validation of the challenge')

        self.acme_client.answer_challenge.assert_called_once_with(self.challb,
                                                                  self.challb.response.return_value)

    def test_no_challenge_is_answered_for_a_name_the_ca_holds_as_validated(self):
        self.order.authorizations[0].body.status = messages.STATUS_VALID

        cert, _ = self.request()

        self.assertEqual(self.exposed, {})
        self.acme_client.answer_challenge.assert_not_called()
        self.acme_client.poll_and_finalize.assert_called_once_with(self.order)
        self.assertEqual(cert, certificates_in(helpers.HTTPS_DATA['cert'])[0])

    def test_an_account_already_registered_with_the_ca_is_reused(self):
        self.acme_client.new_account.side_effect = errors.ConflictError('https://acme.invalid/account/1')

        self.request()

        existing = self.acme_client.query_registration.call_args[0][0]
        self.assertEqual(existing.uri, 'https://acme.invalid/account/1')
        self.acme_client.update_registration.assert_called_once_with(
            self.acme_client.query_registration.return_value)

    def order_placed(self):
        """
        The order sent to the CA, as it goes on the wire
        """
        self.acme_client.new_order.assert_not_called()

        url, order = self.acme_client._post.call_args[0]
        self.assertEqual(url, self.acme_client.directory['newOrder'])

        return json.loads(order.json_dumps())

    def answer_orders(self):
        self.acme_client._post.return_value.json.return_value = {
            'status': 'pending',
            'identifiers': [{'type': 'dns', 'value': 'www.globaleaks.org'}],
            'authorizations': ['https://acme.invalid/authz/1'],
            'finalize': 'https://acme.invalid/finalize/1'
        }
        self.acme_client._post.return_value.headers = {'Location': 'https://acme.invalid/order/1'}
        self.acme_client._authzr_from_response.return_value = self.order.authorizations[0]

    def test_a_renewal_tells_the_ca_the_certificate_it_replaces(self):
        self.answer_orders()

        self.request(replaces=CERT_ID)

        order = self.order_placed()
        self.assertEqual(order['replaces'], CERT_ID)
        self.assertEqual(order['identifiers'], [{'type': 'dns', 'value': 'www.globaleaks.org'}])

        # the challenge answered is the one of the authorization of the order placed
        self.acme_client._post_as_get.assert_called_once_with('https://acme.invalid/authz/1')
        self.acme_client.answer_challenge.assert_called_once()
        finalized = self.acme_client.poll_and_finalize.call_args[0][0]
        self.assertEqual(finalized.uri, 'https://acme.invalid/order/1')
        self.assertIn(b'-----BEGIN CERTIFICATE REQUEST-----', finalized.csr_pem)

    def test_an_order_the_ca_refuses_for_what_it_asks_is_placed_plain(self):
        # a certificate already replaced is refused as a conflict, one of
        # another account with an error of the protocol
        refusals = [errors.ConflictError('https://acme.invalid/order/0'),
                    messages.Error(typ='urn:ietf:params:acme:error:unauthorized')]

        for refusal in refusals:
            self.acme_client.new_order.reset_mock()
            self.acme_client._post.side_effect = refusal

            cert, _ = self.request(replaces=CERT_ID)

            self.acme_client.new_order.assert_called_once()
            self.assertEqual(cert, certificates_in(helpers.HTTPS_DATA['cert'])[0])


class TestCertificateId(TestCase):
    """
    The CA is asked about a certificate, and told of its replacement, by the
    identifier of RFC 9773: the key identifier of the issuer and the serial
    number, each in base64url, the serial being a DER integer and so preceded
    by a zero byte when its first bit is set.
    """
    def test_the_identifier_is_made_of_the_issuer_and_of_the_serial(self):
        for cert in (helpers.HTTPS_DATA['cert'], helpers.HTTPS_DATA['cert'].encode()):
            self.assertEqual(letsencrypt.certificate_id(cert), CERT_ID)

    def test_a_certificate_naming_no_issuer_has_no_identifier(self):
        _, selfsigned = tls.gen_selfsigned_certificate()

        self.assertIsNone(letsencrypt.certificate_id(selfsigned))

    def test_what_is_not_a_certificate_has_no_identifier(self):
        self.assertIsNone(letsencrypt.certificate_id('not a certificate'))


class TestRenewalWindow(TestCase):
    """
    The CA is the one knowing when a certificate should be renewed, sooner
    than expected when it is going to revoke it: it is asked for a window.
    """
    def ask(self, window, directory=DIRECTORY):
        def get(url, **kwargs):
            response = MagicMock()
            response.json.return_value = copy.deepcopy(directory) if url == DIRECTORY_URL else {'suggestedWindow': window}
            return response

        with patch.object(letsencrypt.requests, 'get', side_effect=get) as self.get:
            return letsencrypt.get_renewal_window(DIRECTORY_URL, helpers.HTTPS_DATA['cert'])

    def test_the_window_is_asked_for_the_certificate_and_read_in_utc(self):
        window = self.ask({'start': '2026-03-02T04:00:00Z', 'end': '2026-03-04T06:30:00.5+02:00'})

        self.assertEqual(window, (datetime(2026, 3, 2, 4), datetime(2026, 3, 4, 4, 30, 0, 500000)))
        self.assertEqual(self.get.call_args[0][0], DIRECTORY['renewalInfo'] + '/' + CERT_ID)

    def test_a_ca_giving_no_renewal_information_is_not_asked(self):
        directory = {k: v for k, v in DIRECTORY.items() if k != 'renewalInfo'}

        self.assertIsNone(self.ask(None, directory))
        self.get.assert_called_once()

    def test_a_window_ending_before_it_starts_is_refused(self):
        with self.assertRaises(ValueError):
            self.ask({'start': '2026-03-04T04:00:00Z', 'end': '2026-03-02T04:00:00Z'})


class TestRenewalTime(TestCase):
    """
    A certificate is renewed when the CA asks for it and, whatever the CA
    says, when a third of its lifetime is left: half of it for the
    certificates lasting days, that would otherwise be left a day or two.
    """
    cert = helpers.HTTPS_DATA['cert']
    day = timedelta(days=1)

    def due(self, lifetime, age, window=None):
        return letsencrypt.renewal_due(NOT_BEFORE + timedelta(days=age), NOT_BEFORE,
                                       NOT_BEFORE + timedelta(days=lifetime), window, self.cert, self.day)

    def test_a_certificate_is_renewed_when_a_third_of_its_lifetime_is_left(self):
        for lifetime, age, due in [(90, 59, False), (90, 60, True), (45, 29, False), (45, 30, True)]:
            self.assertEqual(self.due(lifetime, age), due, f"{lifetime} days of lifetime, {age} of age")

    def test_a_certificate_lasting_days_is_renewed_at_half_of_its_lifetime(self):
        self.assertFalse(self.due(6, 2.9))
        self.assertTrue(self.due(6, 3))

    def test_a_window_set_by_the_ca_is_followed_unless_it_would_delay_the_renewal(self):
        def window(start, end):
            return (NOT_BEFORE + timedelta(days=start), NOT_BEFORE + timedelta(days=end))

        for name, w, age, due in [
                # already gone: an immediate renewal
                ('gone', window(-2, -1), 1, True),
                # still to come: waited for
                ('to come', window(40, 50), 39, False),
                ('to come', window(40, 50), 50, True),
                # shorter than the time between two checks: not missed
                ('short', window(40, 40.25), 40, True),
                # set too late: not followed beyond a third of the lifetime left
                ('too late', window(80, 85), 60, True)]:
            self.assertEqual(self.due(90, age, w), due, f"window {name}, {age} days of age")

    def test_the_time_within_the_window_is_the_same_at_every_check(self):
        window = (NOT_BEFORE + timedelta(days=40), NOT_BEFORE + timedelta(days=50))

        ages = [40 + x / 10 for x in range(100)]
        first = [self.due(90, age, window) for age in ages]

        self.assertEqual(first, [self.due(90, age, window) for age in ages])
        # not due and then due, once and for all
        self.assertEqual(first, sorted(first))
        self.assertIn(False, first)
