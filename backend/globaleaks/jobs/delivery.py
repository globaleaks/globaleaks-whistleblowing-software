import contextlib
import os
import time

from twisted.internet import abstract
from twisted.internet.defer import inlineCallbacks
from twisted.internet.threads import deferToThread

from globaleaks import models
from globaleaks.jobs.job import LoopingJob
from globaleaks.orm import transact
from globaleaks.settings import Settings
from globaleaks.utils.crypto import GCE
from globaleaks.utils.log import log


__all__ = ['Delivery']


# The attempts of writing a file before giving it up, and the seconds waited
# after the first one that fails, doubled at each of the following ones up to
# the longest wait: a file that cannot be written (e.g. a disk that is full
# or read only) would otherwise be written again, whole, at every run and
# without an end, keeping its upload from expiring.
MAX_ATTEMPTS = 10
RETRY_DELAY = 10
MAX_RETRY_DELAY = 3600


@transact
def get_files_to_deliver(session):
    """
    This function roll over the InternalFile uploaded and extract the key and
    the paths needed to write each of them
    """
    files_map = {}

    # Fetch the InternalFiles and their related InternalTips
    ifile_tip_pairs = session.query(models.InternalFile, models.InternalTip) \
                             .filter(models.InternalFile.new.is_(True),
                                     models.InternalTip.id == models.InternalFile.internaltip_id) \
                             .order_by(models.InternalFile.creation_date) \
                             .all()

    for ifile, itip in ifile_tip_pairs:
        files_map[ifile.id] = {
            'key': itip.crypto_tip_pub_key,
            'src': ifile.id,
            'dst': os.path.abspath(os.path.join(Settings.attachments_path, ifile.id)),
        }

    return files_map


@transact
def file_delivery(session, ifile_id):
    """
    This function marks an InternalFile as delivered and creates one
    WhistleblowerFile for each of the receivers associated.

    It is called only once the file is written: marked before, a file whose
    writing failed was never written again.
    """
    ifile_tip_pair = session.query(models.InternalFile, models.InternalTip) \
                            .filter(models.InternalFile.id == ifile_id,
                                    models.InternalFile.new.is_(True),
                                    models.InternalTip.id == models.InternalFile.internaltip_id) \
                            .one_or_none()

    if ifile_tip_pair is None:
        return

    ifile, itip = ifile_tip_pair

    ifile.new = False  # Mark as processed

    for (rtip_id,) in session.query(models.ReceiverTip.id) \
                             .filter(models.ReceiverTip.internaltip_id == ifile.internaltip_id):
        whistleblowerfile = models.WhistleblowerFile()
        whistleblowerfile.internalfile_id = ifile.id
        whistleblowerfile.receivertip_id = rtip_id

        # https://github.com/globaleaks/globaleaks-whistleblowing-software/issues/444
        # avoid to mark the receiverfile as new if it is part of a submission
        # this way we avoid to send unuseful messages
        whistleblowerfile.new = not ifile.creation_date == itip.creation_date

        session.add(whistleblowerfile)


def write_plaintext_file(sf, dest_path):
    with sf.open('r') as encrypted_file, open(dest_path, "wb") as plaintext_file:
        encrypted_file.seek(0)

        chunk = encrypted_file.read(abstract.FileDescriptor.bufferSize)
        while chunk:
            plaintext_file.write(chunk)
            chunk = encrypted_file.read(abstract.FileDescriptor.bufferSize)


def write_encrypted_file(key, sf, dest_path):
    with sf.open('r') as encrypted_file, \
         GCE.streaming_encryption_open('ENCRYPT', key, dest_path) as seo:
        encrypted_file.seek(0)

        chunk = encrypted_file.read(abstract.FileDescriptor.bufferSize)
        while chunk:
            seo.encrypt_chunk(chunk, 0)
            chunk = encrypted_file.read(abstract.FileDescriptor.bufferSize)

        seo.encrypt_chunk(b'', 1)


def fsync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_file(key, sf, dest_path):
    """
    Write a file under a temporary name, renamed only once the file is
    complete: a writing that fails or that is interrupted leaves nothing under
    the name of the file, and writing it again replaces it.
    """
    tmp_path = dest_path + '.tmp'

    try:
        if key:
            write_encrypted_file(key, sf, tmp_path)
        else:
            write_plaintext_file(sf, tmp_path)

        # On the disk, with its name, before the file is marked as delivered
        # and its upload dropped: a power loss would otherwise leave it empty
        # or missing, with nothing left to write it again
        fsync(tmp_path)
        os.rename(tmp_path, dest_path)
        fsync(os.path.dirname(dest_path))
    except Exception:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)

        raise


class Delivery(LoopingJob):
    interval = 5
    # The encryption of the files uploaded lasts minutes for the largest ones
    monitor_interval = 3600

    def __init__(self):
        LoopingJob.__init__(self)

        # The files whose writing, or whose marking as delivered, has failed:
        # {id: (failed attempts, time before which the delivery is not
        # attempted again)}
        self.failures = {}

    def get_tmp_file(self, filename):
        """
        Return an uploaded file leaving it available, and renewing its
        expiration, until it is delivered
        """
        for v in self.state.TempUploadFiles.values():
            if os.path.basename(v.filepath) == filename:
                self.state.TempUploadFiles.reset_timeout(v)
                return v

    @inlineCallbacks
    def operation(self):
        """
        This function creates receiver files
        """
        files_map = yield get_files_to_deliver()

        # The failures of the files that are no longer to be delivered (e.g.
        # deleted with their report while waiting) would otherwise be kept
        # for good
        for ifile_id in [x for x in self.failures if x not in files_map]:
            del self.failures[ifile_id]

        for _, file in files_map.items():
            failures, retry_time = self.failures.get(file['src'], (0, 0))
            if retry_time > time.monotonic():
                continue

            try:
                sf = self.get_tmp_file(file['src'])

                if sf is not None and not os.path.exists(sf.filepath):
                    # The uploaded file has been removed from the disk
                    # (see Cleaning): it is missing as the one expired
                    sf = None

                if sf is not None:
                    yield deferToThread(write_file, file['key'], sf, file['dst'])
                elif not os.path.exists(file['dst']):
                    # The uploaded file has expired or has not survived a
                    # restart: there is nothing left to write at a later run
                    log.err("Unable to deliver a receiver file: the uploaded file %s is missing", file['src'])
            except Exception as e:
                failures += 1

                if failures < MAX_ATTEMPTS:
                    log.err("Unable to deliver a receiver file (attempt %d of %d): %s", failures, MAX_ATTEMPTS, e)

                    self.failures[file['src']] = (failures, time.monotonic() + min(MAX_RETRY_DELAY, RETRY_DELAY * 2 ** (failures - 1)))
                    continue

                # The file is given up as the one whose upload is missing,
                # and its upload is no longer kept from expiring
                log.err("Unable to deliver a receiver file: the writing of the file %s is given up after %d attempts: %s",
                        file['src'], failures, e)

            try:
                yield file_delivery(file['src'])

                self.state.get_tmp_file_by_name(file['src'])

                self.failures.pop(file['src'], None)
            except Exception as e:
                # A file that is written but that cannot be marked as
                # delivered would otherwise be written again, whole, at every
                # run: it waits as the one whose writing fails and, given up,
                # its upload is no longer kept from expiring. The file is
                # still to be marked, with the longest wait, as it is
                # fetched for as long as it is not.
                failures += 1

                log.err("Unable to deliver a receiver file (attempt %d of %d): %s", failures, MAX_ATTEMPTS, e)

                if failures >= MAX_ATTEMPTS:
                    self.state.get_tmp_file_by_name(file['src'])

                self.failures[file['src']] = (failures, time.monotonic() + min(MAX_RETRY_DELAY, RETRY_DELAY * 2 ** min(failures - 1, 16)))
