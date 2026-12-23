# GlobaLeaks Utility used to handle Mail, format, exception, etc
from io import BytesIO

from email import utils  # pylint: disable=no-name-in-module
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from twisted.internet import reactor, defer
from twisted.internet.endpoints import TCP4ClientEndpoint, UNIXClientEndpoint
from twisted.mail.smtp import messageid, ESMTPSenderFactory, SMTPClientError, SMTPDeliveryError
from twisted.protocols import tls

from globaleaks.utils.socks import SOCKS5ClientEndpoint
from globaleaks.utils.tls import client_tls_options, new_tls_client_context
from globaleaks.utils.log import log


def is_mail_refused(error):
    """
    Tell the answer of a server refusing a mail for its recipient from the
    failure of the server, that is the one of every other mail.

    A mail is refused by a permanent answer (5xx) given for its recipient,
    as an address that does not exist. A sender refused (e.g. not allowed,
    authentication required) is reported with no recipient answered; a
    temporary answer (4xx, e.g. a limit of the rate or of the quota) and an
    answer of policy (5.7.x, e.g. relay access denied) are given to every
    mail: refused one by one, the mails of a server failing for all of them
    would be tried at every run, holding the pool of the mails of every tenant.
    """
    if not isinstance(error, SMTPDeliveryError) or not error.addresses:
        return False

    for _, code, resp in error.addresses:
        if not 500 <= code < 600 or resp.lstrip().startswith(b'5.7.'):
            return False

    return True


def mime_mail_build(src_name, src_mail, dest_name, dest_mail, mail_subject, mail_body):
    """
    Prepare the mail headers

    :param src_name: A source name
    :param src_mail: A source email adddress
    :param dest_name: A destination name
    :param dest_mail: A destination email address
    :param mail_subject: A mail subject
    :param mail_body: A mail body
    :return: A mail headers
    """
    multipart = MIMEMultipart('alternative')
    multipart['Message-Id'] = Header(messageid())
    multipart['Subject'] = Header(mail_subject.encode(), 'UTF-8').encode()
    multipart['Date'] = utils.formatdate()
    multipart['To'] = Header(dest_name.encode(), 'UTF-8').encode() + " <" + dest_mail + ">"
    multipart['From'] = Header(src_name.encode(), 'UTF-8').encode() + " <" + src_mail + ">"
    multipart['X-Mailer'] = "fnord"
    multipart.attach(MIMEText(mail_body.encode(), 'plain', 'UTF-8'))
    return BytesIO(multipart.as_bytes())  # pylint: disable=no-member


def smtp_prefix(notification, use_smtp2):
    """
    Return the prefix of the variables of the server a mail is sent through, or None

    A mail chosen for the secondary server goes through it while it is on, and through the main
    one otherwise; with the main server off, what it would carry is not sent at all.

    :param notification: The notification configuration, either the tenant cache or its
                         serialization
    :param use_smtp2: Whether the mail is one of those chosen for the secondary server
    """
    if use_smtp2 and notification.get('smtp2_enabled', False):
        return 'smtp2_'

    if notification.get('smtp_enabled', True):
        return 'smtp_'

    return None


def describe_smtp_error(error):
    """
    Describe an error raised while sending an email without the SMTP transcript

    The string of a Twisted SMTPClientError carries the log of the session,
    AUTH exchange included, and thus the credentials of the mail account.

    :param error: An exception
    :return: A description made only of the SMTP reply code and message
    """
    if isinstance(error, SMTPClientError):
        resp = error.resp.decode('utf-8', 'replace') if isinstance(error.resp, bytes) else str(error.resp)
        return '%03d %s' % (error.code, resp) if error.code > 0 else resp

    return str(error)


def sendmail(tid, smtp_host, smtp_port, security, authentication, username, password, from_name, from_address, to_address, subject, body, anonymize=True, socks_socket=None, ehlo_name=None):
    """
    Send an email using SMTPS/SMTP+TLS and maybe torify the connection.

    :param tid: A tenant id
    :param smtp_host: A SMTP host
    :param smtp_port: A SMTP port
    :param security: A type of security to be applied (SMTPS/SMTP+TLS)
    :param authentication: A boolean to enable authentication
    :param username: A mail account username
    :param password: A mail account password
    :param from_name: A from name
    :param from_address: A from address
    :param to_address:  The to address
    :param subject: A mail subject
    :param body: A mail body
    :param anonymize: A boolean to enable anonymous mail connection
    :param socks_socket: The path of the tor SOCKS unix-domain socket
    :param ehlo_name: The name to greet the server with, in place of the name of the machine
    :return: A deferred resource resolving at the end of the connection to
             True if the mail is sent, to False if the server has failed
             (connection, TLS, authentication, timeout) and to None if the
             server works and has refused the mail (e.g. for its recipient)
    """
    try:
        timeout = 30
        message = mime_mail_build(from_name,
                                  from_address,
                                  to_address,
                                  to_address,
                                  subject,
                                  body)

        log.debug('Sending email to %s using SMTP server [%s:%d] [%s]',
                  to_address, smtp_host, smtp_port, security, tid=tid)

        context_factory = client_tls_options(smtp_host, new_tls_client_context())
        smtp_deferred = defer.Deferred()

        factory = ESMTPSenderFactory(
            username.encode() if authentication else None,
            password.encode() if authentication else None,
            from_address,
            to_address,
            message,
            smtp_deferred,
            contextFactory=context_factory,
            requireAuthentication=authentication,
            requireTransportSecurity=(security == 'TLS'),
            retries=0,
            timeout=timeout)

        # Twisted greets with the name of the machine, that an anonymized
        # connection must not disclose and the server may refuse as invalid
        if ehlo_name:
            factory.domain = ehlo_name
        elif anonymize:
            factory.domain = 'localhost'

        if security == "SSL":
            factory = tls.TLSMemoryBIOFactory(context_factory, True, factory)

        if anonymize:
            socks_proxy = UNIXClientEndpoint(reactor, socks_socket, timeout=timeout)
            endpoint = SOCKS5ClientEndpoint(smtp_host.encode('utf-8'), smtp_port, socks_proxy)
        else:
            endpoint = TCP4ClientEndpoint(reactor, smtp_host, smtp_port, timeout=timeout)

        conn_deferred = endpoint.connect(factory)

        # Ensure smtp_deferred always fires if connection fails
        conn_deferred.addErrback(lambda f: smtp_deferred.errback(f) if not smtp_deferred.called else None)

        final = defer.DeferredList([conn_deferred, smtp_deferred], fireOnOneErrback=True, consumeErrors=True)

        # --- Timeout safeguard ---
        def timeout_cb():
            if not smtp_deferred.called:
                log.err("SMTP deferred timeout reached, forcing errback for %s", to_address, tid=tid)
                smtp_deferred.errback(TimeoutError("SMTP deferred timeout"))
        reactor.callLater(timeout + 30, timeout_cb)  # 30s extra buffer

        def failure_cb(failure):
            """
            :param failure {Failure {twisted.internet.FirstError {Failure}}}
            """
            error = failure.value.subFailure.value

            log.err("SMTP connection failed (Exception: %s)",
                    describe_smtp_error(error), tid=tid)

            return None if is_mail_refused(error) else False

        def success_cb(results):
            """
            :param results {list of (success, return_val) tuples}
            """
            return True

        return final.addCallbacks(success_cb, failure_cb)

    except Exception as e:
        # avoids raising an exception inside email logic to avoid chained errors
        log.err("Unexpected exception in sendmail: %s", describe_smtp_error(e), tid=tid)
        return defer.succeed(False)
