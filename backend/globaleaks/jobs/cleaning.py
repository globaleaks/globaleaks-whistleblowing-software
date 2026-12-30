# Implementation of the daily operations.
import os
from datetime import datetime, timedelta

from sqlalchemy import not_, or_

from twisted.internet.defer import inlineCallbacks
from twisted.internet.threads import deferToThread

from globaleaks import models
from globaleaks.db import compact_db, db_get_tracked_attachments, db_get_tracked_files, db_refresh_tenant_cache
from globaleaks.handlers.admin.invite import db_delete_expired_invites
from globaleaks.jobs.job import DailyJob
from globaleaks.models.config import DEFAULT_PROFILE_ID
from globaleaks.models.enums import EnumSubscriberStatus
from globaleaks.orm import allow_audit_log_deletion, db_del, db_log, transact, tw
from globaleaks.utils.fs import srm
from globaleaks.utils.utility import datetime_never, datetime_now, is_expired


__all__ = ['Cleaning']


# Lifetime, in days, of the platforms for which the demo mode is enabled
DEMO_PLATFORM_LIFETIME = 90


class Cleaning(DailyJob):
    # The cleaning overwrites the files expired and compacts the whole
    # database: on the database of many tenants it lasts minutes
    monitor_interval = 3600

    def db_clean_expired_itips(self, session):
        """
        This function, checks all the InternalTips and their expiration date.
        if expired InternalTips are found, it removes that along with
        all the related DB entries comment and tip related.
        """
        itips_ids = []

        results = session.query(models.InternalTip.id, models.InternalTip.tid).filter(models.InternalTip.expiration_date < datetime_now()).all()
        for result in results:
            itips_ids.append(result[0])

        db_del(session, models.InternalTip, models.InternalTip.id.in_(itips_ids))

        for result in results:
            db_log(session, tid=result[1], type='delete_report', user_id='system', object_id=result[0])

    @transact
    def clean(self, session):
        self.db_clean_expired_itips(session)

        # delete emails older than two weeks
        db_del(session, models.Mail, models.Mail.creation_date < datetime_now() - timedelta(14))

        # delete archived questionnaire schemas not used by any existing submission
        db_del(session, models.ArchivedSchema,
               not_(models.ArchivedSchema.hash.in_(session.query(models.InternalTipAnswers.questionnaire_hash))))

        # delete the tenants created via signup that has not been completed in 24h; an invitation
        # lasts longer, and expires on its own
        tids = [tid for (tid,) in session.query(models.Subscriber.tid).filter(
            models.Subscriber.activation_token != '',  # nosec B105
            models.Subscriber.state != EnumSubscriberStatus.invited.value,
            models.Subscriber.tid == models.Tenant.id,
            models.Subscriber.registration_date < datetime_now() - timedelta(days=1)
        ).all()]
        db_del(session, models.Tenant, models.Tenant.id.in_(tids))

        db_delete_expired_invites(session)

        # delete expired audit logs older than 5 years and not pertaining any report
        with allow_audit_log_deletion(session):
            db_del(session, models.AuditLog, (
                models.AuditLog.date <= datetime_now() - timedelta(days=5 * 365),
                # the logs pertaining no object (e.g. the logins) are compared
                # with no report: NULL NOT IN (...) is never true
                or_(models.AuditLog.object_id.is_(None), not_(models.AuditLog.object_id.in_(session.query(models.InternalTip.id))))
            ))

        # delete expired change email tokens
        session.query(models.User) \
               .filter(models.User.change_email_date <= datetime_now() - timedelta(hours=72)) \
               .update({models.User.change_email_date: datetime_never(),
                        models.User.change_email_token: None,
                        models.User.change_email_address: ''})

    def perform_secure_deletion_of_file(self, path, days):
        # Each file is deleted on its own: run in a thread the deletion finds
        # files removed after being listed (e.g. an upload that is delivered),
        # and failing on one of them would leave the following ones, and
        # the database, as they are
        try:
            timestamp = datetime.fromtimestamp(os.path.getmtime(path))
        except FileNotFoundError:
            return

        if is_expired(timestamp, days=days):
            srm(path)

    def perform_secure_deletion_of_files(self, path, valid_files):
        # Delete the customization files not associated to the database
        for f in os.listdir(path):
            if f in valid_files:
                continue

            self.perform_secure_deletion_of_file(os.path.join(path, f), 1)

    def perform_secure_deletion_of_temporary_files(self):
        # The sockets of Tor live in the temporary directory as long as it runs
        keep = (self.state.settings.tor_control, self.state.settings.socks_socket)

        # Delete the outdated temp files if older than 1 day
        for f in os.listdir(self.state.settings.tmp_path):
            path = os.path.join(self.state.settings.tmp_path, f)
            if not path.startswith(keep):
                self.perform_secure_deletion_of_file(path, 1)

        # Delete the outdated ramdisk tokens older than 1 week
        for f in os.listdir(self.state.settings.ramdisk_path):
            self.perform_secure_deletion_of_file(os.path.join(self.state.settings.ramdisk_path, f), 7)

    @transact
    def delete_expired_demo_platforms(self, session):
        """
        Transaction for deleting the demo platforms whose lifetime has expired.

        :param session: An ORM session
        """
        to_delete = set()

        for tid, creation_date in session.query(models.Tenant.id, models.Tenant.creation_date) \
                                         .filter(models.Tenant.id != 1,
                                                 models.Tenant.id < DEFAULT_PROFILE_ID):
            if tid not in self.state.tenants:
                continue

            if self.state.tenants[tid].cache.demo and is_expired(creation_date, days=DEMO_PLATFORM_LIFETIME):
                to_delete.add(tid)

        if not to_delete:
            return

        db_del(session, models.Tenant, models.Tenant.id.in_(to_delete))
        db_refresh_tenant_cache(session)


    @inlineCallbacks
    def operation(self):
        yield self.delete_expired_demo_platforms()

        yield self.clean()

        # The deletion of the files overwrites each of them and the compaction
        # rewrites the whole database: run on the reactor they would keep
        # every request waiting for their whole duration.
        valid_files = yield tw(db_get_tracked_files)
        yield deferToThread(self.perform_secure_deletion_of_files, self.state.settings.files_path, set(valid_files))

        valid_files = yield tw(db_get_tracked_attachments)
        yield deferToThread(self.perform_secure_deletion_of_files, self.state.settings.attachments_path, set(valid_files))

        yield deferToThread(self.perform_secure_deletion_of_temporary_files)

        yield deferToThread(compact_db)
