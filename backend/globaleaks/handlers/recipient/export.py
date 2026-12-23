# API handling export of submissions
import os
import unicodedata
from io import BytesIO
from nacl.encoding import Base64Encoder
from twisted.internet.defer import inlineCallbacks
from twisted.internet.threads import deferToThread

from globaleaks import models
from globaleaks.handlers.admin.context import admin_serialize_context
from globaleaks.handlers.admin.node import db_admin_serialize_node
from globaleaks.handlers.admin.notification import db_get_notification
from globaleaks.handlers.base import BaseHandler, content_disposition_attachment
from globaleaks.handlers.public import db_get_submission_statuses
from globaleaks.handlers.recipient.rtip import db_update_submission_status, redact_report
from globaleaks.handlers.whistleblower.submission import decrypt_tip
from globaleaks.handlers.user import user_serialize_user
from globaleaks.models import serializers
from globaleaks.orm import db_get, db_log, db_write_lock, transact
from globaleaks.rekeying import release_tip_files, use_tip_files
from globaleaks.rest import errors
from globaleaks.settings import Settings
from globaleaks.utils.antivirus import get_av_result, serialize_files_metadata_csv
from globaleaks.utils.crypto import GCE
from globaleaks.utils.fs import directory_traversal_check
from globaleaks.utils.templating import Templating
from globaleaks.utils.utility import datetime_now, datetime_null, msdos_encode
from globaleaks.utils.zipstream import ZipInfo, ZipStream, ZipStreamProducer
from globaleaks.handlers.exchange import db_get_presented_context_id


try:

    import fpdf
    from fpdf.bidi import BidiParagraph
    from fpdf.enums import MethodReturnValue

    class REPORTPDF(fpdf.FPDF):
        report_default_font = "GoNotoKurrent-Regular.ttf"
        report_line_height = 5
        report_margin = 10

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)

            fontspath = os.path.join(Settings.client_path, "fonts")
            self.add_font(family="GoNotoKurrent-Regular.ttf", style='', fname=os.path.join(fontspath, "GoNotoKurrent-Regular.ttf"))

            self.set_font(self.report_default_font, "", 11)

            self.set_auto_page_break(auto=True, margin=15)

            self.set_author("GLOBALEAKS")
            self.set_creator("GLOBALEAKS")
            self.set_lang("EN")

            self.set_right_margin(self.report_margin)
            self.set_left_margin(self.report_margin)

        def header(self):
            self.cell(80)
            self.set_font("courier", "", 9)
            self.cell(30, 10, self.title, align="C")
            self.set_font(self.report_default_font, "", 11)
            self.ln(20)

        def footer(self):
            self.set_y(-15)
            self.set_font("courier", "", 9)
            self.cell(0, 10, f"{self.page_no()}/{{nb}}", align="C")
            self.set_font(self.report_default_font, "", 11)

except ImportError:
    REPORTPDF = None


try:
    import arabic_reshaper

    # The marks of the vowels are kept: the text is written as it was sent
    ARABIC_RESHAPER = arabic_reshaper.ArabicReshaper(configuration={'delete_harakat': False})
except ImportError:
    ARABIC_RESHAPER = None


def serialize_rtip_export(session, user, itip, rtip, context, language):
    rtip_dict = serializers.serialize_rtip(session, itip, rtip, language)

    return {
        'type': 'export_template',
        'node': db_admin_serialize_node(session, user.tid, language),
        'notification': db_get_notification(session, user.tid, language),
        'tip': rtip_dict,
        'crypto_tip_prv_key': rtip.crypto_tip_prv_key,
        'deprecated_crypto_files_prv_key': Base64Encoder.decode(rtip.deprecated_crypto_files_prv_key),
        'user': user_serialize_user(session, user, language),
        'context': admin_serialize_context(session, context, language),
        'submission_statuses': db_get_submission_statuses(session, user.tid, language)
    }


@transact
def get_tip_export(session, tid, user_id, itip_id, language):
    # Under the write lock the key of the report and its content are read
    # consistently, and never in the middle of an upgrade of the key
    db_write_lock(session)

    row = session.query(models.User, models.Context, models.InternalTip, models.ReceiverTip) \
                 .filter(models.User.id == user_id,
                         models.User.tid == tid,
                         models.ReceiverTip.receiver_id == models.User.id,
                         models.InternalTip.id == models.ReceiverTip.internaltip_id,
                         models.InternalTip.id == itip_id,
                         models.Context.id == models.InternalTip.context_id).one_or_none()

    if row is None:
        raise errors.ResourceNotFound

    user, context, itip, rtip = row

    # The export carries the channel the reader's site knows the report by

    context = db_get(session,
                     models.Context,
                     models.Context.id == db_get_presented_context_id(session, tid, itip))

    rtip.last_access = datetime_now()
    if rtip.access_date == datetime_null():
        rtip.access_date = rtip.last_access

    if itip.status == 'new' and itip.is_owned_by(tid):
        db_update_submission_status(session, tid, user_id, itip, 'opened', None)

    db_log(session, tid=tid, type='export_report', user_id=user_id, object_id=itip.id)

    return serialize_rtip_export(session, user, itip, rtip, context, language)


def create_pdf_report(input_text, data):
    pdf = REPORTPDF(orientation='P', unit='mm', format='A4')

    pdf.set_title("REPORT " + str(data['tip']['progressive']) + " (" + str(data['tip']['id']) + ") [CONFIDENTIAL]")

    pdf.add_page()

    # Process each line
    for line in input_text.split('\n'):
        # The nesting of the questions, of the answers and of the comments is
        # written in the text by two spaces for each level: it is kept as an
        # indentation, from the right for the lines written from right to left
        line = line.rstrip()
        content = line.lstrip(' ')
        indentation = min(pdf.get_string_width(line[:len(line) - len(content)]), pdf.epw / 2)

        # Without the shaping engine of fpdf2 (uharfbuzz, not packaged) the
        # characters are written in the order they are stored, the one they
        # are read in: a line with characters written from right to left is
        # wrapped, and each of its rows is put in the order it is displayed
        # in (Unicode bidirectional algorithm)
        if any(unicodedata.bidirectional(char) in ('R', 'AL') for char in content):
            # The letters of the Arabic script take the form joining them to
            # the ones nearby, as the shaping engine would give them
            if ARABIC_RESHAPER is not None:
                content = ARABIC_RESHAPER.reshape(content)

            paragraph = BidiParagraph(content)
            rtl = paragraph.base_embedding_level == 1
            width = pdf.epw - indentation

            for row in pdf.multi_cell(width, pdf.report_line_height, content,
                                      dry_run=True, output=MethodReturnValue.LINES):
                pdf.set_x(pdf.l_margin if rtl else pdf.l_margin + indentation)
                pdf.cell(width, pdf.report_line_height,
                         BidiParagraph(row, paragraph.base_direction).get_reordered_string(),
                         align='R' if rtl else 'L',
                         new_x=fpdf.XPos.LMARGIN, new_y=fpdf.YPos.NEXT)
        else:
            pdf.set_x(pdf.l_margin + indentation)
            pdf.multi_cell(0, pdf.report_line_height, content, align='L',
                           new_x=fpdf.XPos.LMARGIN, new_y=fpdf.YPos.NEXT)

    return BytesIO(pdf.output())


def unique_name(names, name):
    """
    Return the name of a file of the archive, numbered if already taken:
    the files of the same name would replace each other at the extraction

    :param names: The names taken, compared regardless of the case
    """
    root, ext = os.path.splitext(name)
    count = 1
    while name.lower() in names:
        count += 1
        name = "%s (%d)%s" % (root, count, ext)

    names.add(name.lower())

    return name


def archive_name(names, directory, name):
    """
    Return the name of a file of the archive in a directory, made unique as
    the archive writes it (see utils.zipstream.ZipInfo): a name holding a
    NUL, separators or dots would be written as the one of another file
    """
    name = ZipInfo(directory + '/' + name).filename
    if name == directory:
        name = directory + '/file'

    return unique_name(names, name)


def _attach_file_keys(user_session, tip_export, tip_prv_key):
    """
    Attach to every file of the report the keys and the path it is exported from

    :param user_session: The session of the recipient performing the export
    :param tip_export: The report being exported
    :param tip_prv_key: The key of the report, decrypted once for all the files (a hybrid
                        decapsulation), None for a report without a key
    """
    # The files of the reports of the previous encryption models are
    # encrypted for the key of their files, the ones delivered afterwards
    # for the key of the report: both are tried, as at their download
    fallback_keys = []
    if tip_prv_key and tip_export['deprecated_crypto_files_prv_key'] and tip_export['tip']['wbfiles']:
        fallback_keys.append(GCE.asymmetric_decrypt(user_session.cc, tip_export['deprecated_crypto_files_prv_key']))

    # The files of a report without a key are stored in clear and read
    # without one, that would otherwise be left out of the archive
    for file_dict in tip_export['tip']['wbfiles']:
        filelocation = os.path.join(Settings.attachments_path, file_dict['id'])
        if not os.path.exists(filelocation):
            filelocation = os.path.join(Settings.attachments_path, file_dict['ifile_id'])

        directory_traversal_check(Settings.attachments_path, filelocation)
        if tip_prv_key:
            file_dict['key'] = tip_prv_key
            file_dict['fallback_keys'] = fallback_keys
        file_dict['path'] = filelocation

    for file_dict in tip_export['tip']['rfiles']:
        filelocation = os.path.join(Settings.attachments_path, file_dict['id'])
        directory_traversal_check(Settings.attachments_path, filelocation)
        if tip_prv_key:
            file_dict['key'] = tip_prv_key
        file_dict['path'] = filelocation


@inlineCallbacks
def prepare_tip_export(user_session, tip_export):
    tip_export['tip']['rfiles'] = list(filter(lambda x: x['visibility'] != 'personal', tip_export['tip']['rfiles']))

    tip_prv_key = None
    if tip_export['crypto_tip_prv_key']:
        # Decrypted once for the content and for all the files (a hybrid decapsulation)
        tip_prv_key = yield deferToThread(GCE.asymmetric_decrypt_b64, user_session.cc, tip_export['crypto_tip_prv_key'])
        tip_export['tip'] = yield deferToThread(decrypt_tip, user_session.cc, tip_export['crypto_tip_prv_key'], tip_export['tip'], tip_prv_key)

    # Flag masked files and mask the masked text before assembling the archive,
    # for every recipient: the masked content is never exported, regardless of
    # encryption and of the permission to mask of who exports.
    tip_export['tip'] = yield redact_report(user_session, tip_export['tip'], enforce=True)

    _attach_file_keys(user_session, tip_export, tip_prv_key)

    # Masked files are listed in the report but their content is never exported.
    files = [f for f in tip_export['tip']['wbfiles'] + tip_export['tip']['rfiles']
             if not f.get('masked')]

    names = set()

    for file_dict in tip_export['tip'].pop('wbfiles'):
        if file_dict.get('masked'):
            continue
        file_dict['name'] = archive_name(names, 'files', file_dict['name'])

    for file_dict in tip_export['tip'].pop('rfiles'):
        if file_dict.get('masked'):
            continue
        file_dict['name'] = archive_name(names, 'files_attached_from_recipients', file_dict['name'])

    metadata_rows = [{'name': f.get('name', ''),
                      'type': f.get('type', ''),
                      'size': f.get('size', ''),
                      'av_result': get_av_result((f.get('status') or '').lower())}
                     for f in files]
    files.append({'fo': BytesIO(serialize_files_metadata_csv(metadata_rows)), 'name': unique_name(names, 'metadata.csv')})

    tip_export['comments'] = tip_export['tip']['comments']

    # The composition of the report takes a time growing with its content:
    # performed in a thread, as the decryption above
    export_template = yield deferToThread(Templating().format_template, tip_export['notification']['export_template'], tip_export)
    export_template = msdos_encode(export_template).encode()

    if REPORTPDF:
        fo = yield deferToThread(create_pdf_report, export_template.decode(), tip_export)
        files.append({'fo': fo, 'name': 'report.pdf'})
    else:
        files.append({'fo': BytesIO(export_template), 'name': 'report.txt'})

    return files


class ExportHandler(BaseHandler):
    check_roles = {'receiver', 'transmitter'}
    handler_exec_time_threshold = 3600

    def get(self, itip_id):
        # Serialize exports per user: at most one runs at a time, the rest
        # queue rather than being rejected.
        return self.serialize_download(self._export, itip_id)

    @inlineCallbacks
    def _export(self, itip_id):
        # The keys of the files are not upgraded until the export is
        # complete: the files are read with the key of the report read here
        use_tip_files(itip_id, self)
        try:
            tip_export = yield get_tip_export(self.request.tid,
                                              self.session.user_id,
                                              itip_id,
                                              self.request.language)

            yield self._write_export(tip_export)
        finally:
            release_tip_files(self)

    @inlineCallbacks
    def _write_export(self, tip_export):
        filename = "report-" + str(tip_export["tip"]["progressive"]) + ".zip"

        files = yield prepare_tip_export(self.session, tip_export)

        zipstream = ZipStream(files)

        # The archive is streamed straight to the client through a
        # back-pressure-aware producer that yields to the reactor between
        # chunks, so neither memory nor a single contiguous block of reactor
        # time grows with the archive size.
        self.request.setHeader(b'Content-Type', b'application/octet-stream')
        self.request.setHeader(b'Content-Disposition',
                               content_disposition_attachment(filename))
        yield ZipStreamProducer(self, zipstream).start()
