import hashlib
import josepy
import re
import requests

from datetime import datetime, timedelta, timezone
from acme import challenges, client, crypto_util, errors, fields, messages
from cryptography import x509
from cryptography.hazmat.backends import default_backend

from globaleaks.utils.log import log

USER_AGENT = "GlobaLeaks Let's Encrypt Client"


class NewOrder(messages.NewOrder):
    """
    An order carrying the certificate that the one ordered replaces: the
    library, in the versions of the distributions supported, does not know it.
    """
    replaces = josepy.Field('replaces', omitempty=True)


class ChallTok:
    def __init__(self, tok):
        self.tok = tok


def select_http01_chall(orderr):
    """
    Extract the challenge to answer from within order resource.

    :return: the HTTP-01 challenge of the first authorization still to be
             obtained, or None when the CA holds them all as already valid
    """
    # Authorization Resource: authz.
    # This object holds the offered challenges by the server and their status.
    for authz in orderr.authorizations:
        # The CA reuses for a time the authorizations it has granted: there
        # is no challenge to answer for them, and answering one is an error
        if authz.body.status == messages.STATUS_VALID:
            continue

        # Choosing challenge.
        # authz.body.challenges is a set of ChallengeBody objects.
        for i in authz.body.challenges:
            # Find the supported challenge.
            if isinstance(i.chall, challenges.HTTP01):
                return i

        raise RuntimeError('HTTP-01 challenge was not offered by the CA server.')

    return None


def split_certificate_chain(full_chain_pem):
    """
    Parse and split a certificate chain

    :param full_chain_pem: the PEM chain of certificates
    :return: the list of certificates contained in the PEM chain
    """
    certificates = re.findall('-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----', full_chain_pem, re.DOTALL)
    return certificates[0], ''.join(certificates[1:])


def convert_asn1_date(asn1_bytes):
    """
    Print a date in asn1 format

    :param asn1_bytes: the daate to be printed
    :return:
    """
    return datetime.strptime(asn1_bytes.decode(), '%Y%m%d%H%M%SZ')


def create_v2_client(directory_url, accnt_key):
    """Creates an ACME v2 Client for making requests to Let's Encrypt with"""

    accnt_key = josepy.JWKRSA(key=accnt_key)
    net = client.ClientNetwork(accnt_key, user_agent=USER_AGENT)
    directory = messages.Directory.from_json(net.get(directory_url).json())

    return client.ClientV2(directory, net)


def get_boulder_tos(directory_url, accnt_key):
    """Returns the TOS for Let's Encrypt from Boulder"""
    return create_v2_client(directory_url, accnt_key).directory.meta.terms_of_service


def get_directory(directory_url):
    """Returns the directory of the CA as the CA publishes it"""
    response = requests.get(directory_url, headers={'User-Agent': USER_AGENT}, timeout=30)
    response.raise_for_status()
    return response.json()


def certificate_id(cert_pem):
    """
    The identifier by which the CA knows a certificate it has issued (RFC 9773):
    the key identifier of the issuer and the serial number, as a DER integer.

    :param cert_pem: a certificate in PEM format
    :return: the identifier, or None for a certificate that does not name its issuer
    """
    if isinstance(cert_pem, str):
        cert_pem = cert_pem.encode()

    try:
        cert = x509.load_pem_x509_certificate(cert_pem, default_backend())
        issuer = cert.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value.key_identifier
        serial = cert.serial_number
    except Exception:
        return None

    if not issuer:
        return None

    serial = serial.to_bytes(serial.bit_length() // 8 + 1, 'big')

    return josepy.encode_b64jose(issuer) + '.' + josepy.encode_b64jose(serial)


def get_renewal_window(directory_url, cert_pem):
    """
    Ask the CA when it wants a certificate to be renewed (RFC 9773)

    :return: the start and the end of the window, in UTC, or None when the CA
             gives no indication for the certificate
    """
    cert_id = certificate_id(cert_pem)
    url = get_directory(directory_url).get('renewalInfo')
    if not cert_id or not url:
        return None

    response = requests.get(url.rstrip('/') + '/' + cert_id, headers={'User-Agent': USER_AGENT}, timeout=30)
    response.raise_for_status()

    window = response.json()['suggestedWindow']
    start, end = [fields.RFC3339Field.default_decoder(window[x]).astimezone(timezone.utc).replace(tzinfo=None)
                  for x in ('start', 'end')]

    if end <= start:
        raise ValueError('The CA suggests a renewal window that ends before it starts')

    return start, end


def renewal_backstop(not_before, not_after):
    """
    The time by which a certificate is renewed whatever the CA says: when a
    third of its lifetime is left, or half of it for the certificates lasting
    less than ten days.
    """
    lifetime = not_after - not_before

    return not_after - lifetime / (2 if lifetime < timedelta(days=10) else 3)


def renewal_due(now, not_before, not_after, window, cert_pem, interval):
    """
    Tell if the time has come to renew a certificate.

    Within the window suggested by the CA the time is picked uniformly, and it
    is derived from the certificate so to be the same at every check; checks
    being an interval apart, a time falling in the last stretch of the window
    is anticipated so that the window is not missed.
    """
    if now >= renewal_backstop(not_before, not_after):
        return True

    if window is None:
        return False

    start, end = window

    if isinstance(cert_pem, str):
        cert_pem = cert_pem.encode()

    fraction = int.from_bytes(hashlib.sha256(cert_pem).digest()[:8], 'big') / 2 ** 64

    return now >= max(start, min(start + (end - start) * fraction, end - interval))


def new_order(acme_client, csr, hostname, replaces):
    """
    Place the order for a certificate.

    The certificate replaced is an extension the CA may not accept, as it
    happens for a certificate issued to another account or already
    replaced: the order is then placed without it.
    """
    if replaces:
        order = NewOrder(identifiers=[messages.Identifier(typ=messages.IDENTIFIER_FQDN, value=hostname)],
                         replaces=replaces)

        try:
            response = acme_client._post(acme_client.directory['newOrder'], order)
        except (messages.Error, errors.ClientError) as e:
            log.info('The CA refused the order replacing %s (%s)', replaces, e)
        else:
            body = messages.Order.from_json(response.json())

            return messages.OrderResource(body=body,
                                          uri=response.headers.get('Location'),
                                          authorizations=[acme_client._authzr_from_response(acme_client._post_as_get(url), uri=url)
                                                          for url in body.authorizations],
                                          csr_pem=csr)

    return acme_client.new_order(csr)


def request_new_certificate(hostname, accnt_key, key, tmp_chall_dict, directory_url, replaces=None):
    """
    Runs the entire process of ACME registration and certificate request

    :param replaces: the identifier of the certificate that the one requested renews
    """

    client = create_v2_client(directory_url, accnt_key)

    new_reg = messages.NewRegistration.from_data(
      terms_of_service_agreed=True
    )

    try:
        client.net.account = client.new_account(new_reg)

    except errors.ConflictError as error:
        existing_reg = messages.RegistrationResource(body=new_reg, uri=error.location)
        existing_reg = client.query_registration(existing_reg)
        client.update_registration(existing_reg)

    # Handle compatibility with up to date python-acme/python-cryptography
    # included since debian trixie
    if isinstance(key, str):
        key = key.encode('utf-8')

    csr = crypto_util.make_csr(key, [hostname], False)
    order = new_order(client, csr, hostname, replaces)

    log.info('Created a new order for the issuance of a certificate for %s', hostname)

    challb = select_http01_chall(order)
    if challb is not None:
        _, chall_tok = challb.response_and_validation(client.net.key)
        v = challb.chall.encode("token")
        log.info('Exposing challenge on %s', v)
        tmp_chall_dict[v] = ChallTok(chall_tok)

        cr = client.answer_challenge(challb, challb.response(client.net.key))
        log.debug('Acme CA responded to challenge request with: %s', cr)

    order = client.poll_and_finalize(order)

    return split_certificate_chain(order.fullchain_pem)
