# Implement the notification of new submissions
import itertools

from datetime import datetime, timedelta
from sqlalchemy import not_
from sqlalchemy.sql.expression import func
from twisted.internet import defer

from globaleaks import models
from globaleaks.handlers.admin.node import db_admin_serialize_node
from globaleaks.handlers.admin.notification import db_get_notification
from globaleaks.handlers.public import db_get_submission_statuses
from globaleaks.handlers.user import user_serialize_user
from globaleaks.jobs.job import LoopingJob
from globaleaks.models import serializers
from globaleaks.models.config import ConfigFactory
from globaleaks.orm import db_del, transact, tw
from globaleaks.utils.log import log
from globaleaks.utils.templating import Templating
from globaleaks.utils.utility import datetime_now, deferred_sleep


def gen_cache_key(*args):
    return '-'.join(['{}'.format(arg) for arg in args])


class MailGenerator:
    def __init__(self, state):
        self.state = state
        self.cache = {}

    def serialize_config(self, session, key, tid, language):
        cache_key = gen_cache_key(key, tid, language)
        cache_obj = None

        if cache_key not in self.cache:
            if key == 'node':
                cache_obj = db_admin_serialize_node(session, tid, language)
            elif key == 'notification':
                cache_obj = db_get_notification(session, tid, language)
            elif key == 'submission_statuses':
                cache_obj = db_get_submission_statuses(session, tid, language)

            self.cache[cache_key] = cache_obj

        return self.cache[cache_key]

    def process_mail_creation(self, session, tid, data):
        user_id = data['user']['id']
        language = data['user']['language']

        # Do not generate emails if the user has disabled notifications
        if not data['user']['notification'] or ('tip' in data and not data['tip']['enable_notifications']):
            log.debug("Discarding emails for %s due to user's preference.", user_id)
            return

        data['node'] = self.serialize_config(session, 'node', tid, language)

        if data['node']['mode'] == 'default':
            data['notification'] = self.serialize_config(session, 'notification', tid, language)
        else:
            data['notification'] = self.serialize_config(session, 'notification', 1, language)

        if 'tip' in data:
            data['submission_statuses'] = self.serialize_config(session, 'submission_statuses', tid, language)

        subject, body = Templating().get_mail_subject_and_body(data)

        session.add(models.Mail({
            'address': data['user']['mail_address'],
            'subject': subject,
            'body': body,
            'tid': tid,
        }))

    def db_generate_emails_for_expiring_reports(self, session, tid):
        tip_expiration_threshold = self.state.tenants[tid].cache.notification.tip_expiration_threshold
        if tip_expiration_threshold <= 0:
            return

        threshold = datetime_now() + timedelta(hours=tip_expiration_threshold)

        result = session.query(models.User, func.count(models.InternalTip.id), func.min(models.InternalTip.expiration_date)) \
                        .filter(models.InternalTip.tid == tid,
                                models.ReceiverTip.internaltip_id == models.InternalTip.id,
                                models.InternalTip.expiration_date < threshold,
                                models.User.id == models.ReceiverTip.receiver_id) \
                        .group_by(models.User.id) \
                        .having(func.count(models.InternalTip.id) > 0) \
                        .all()

        for x in result:
            user = x[0]
            expiring_submission_count = x[1]
            earliest_expiration_date = x[2]

            user_desc = user_serialize_user(session, user, user.language)

            data = {
                'type': 'tip_expiration_summary',
                'node': db_admin_serialize_node(session, tid, user.language),
                'user': user_desc,
                'expiring_submission_count': expiring_submission_count,
                'earliest_expiration_date': earliest_expiration_date
            }

            # Do not generate emails if the receiver has disabled notifications
            if not data['user']['notification']:
                log.debug("Discarding emails for %s due to receiver's preference.", user.id)
                continue

            if data['node']['mode'] == 'default':
                data['notification'] = db_get_notification(session, tid, user.language)
            else:
                data['notification'] = db_get_notification(session, 1, user.language)

            subject, body = Templating().get_mail_subject_and_body(data)

            session.add(models.Mail({
                'tid': tid,
                'address': user_desc['mail_address'],
                'subject': subject,
                'body': body
            }))


    def db_generate_email_for_unread_reports(self, session, now, silent_tids):
        reminder_time = self.state.tenants[1].cache.unread_reminder_time
        if reminder_time <= 0:
            return

        for user in session.query(models.User).filter(models.User.id == models.ReceiverTip.receiver_id,
                                                      not_(models.User.tid.in_(silent_tids)),
                                                      models.User.reminder_date < now - timedelta(reminder_time),
                                                      models.ReceiverTip.last_access < models.InternalTip.update_date,
                                                      models.ReceiverTip.internaltip_id == models.InternalTip.id,
                                                      models.InternalTip.update_date < now - timedelta(reminder_time)).distinct():
            user.reminder_date = now
            data = {'type': 'unread_tips'}

            try:
                data['user'] = user_serialize_user(session, user, user.language)
                self.process_mail_creation(session, user.tid, data)
            except Exception as e:
                log.err("Unable to generate a user notification: %s", e, tid=user.tid)

    @transact
    def generate(self, session):
        # The writes are flushed all together at the commit: the first one
        # takes the write lock, that would otherwise be held while every
        # following mail is composed
        with session.no_autoflush:
            self.db_generate(session)

    def db_generate(self, session):
        now = datetime_now()

        config = ConfigFactory(session, 1)
        timestamp_daily_notifications = config.get_val('timestamp_daily_notifications')

        rtips_ids = {}
        silent_tids = []

        for tid in self.state.tenants:
            cache = self.state.tenants[tid].cache
            if cache.notification and not cache.notification.enable_receiver_notification_emails:
                silent_tids.append(tid)

        results1 = session.query(models.User, models.ReceiverTip, models.InternalTip, models.ReceiverTip) \
                          .filter(models.User.id == models.ReceiverTip.receiver_id,
                                  models.InternalTip.id == models.ReceiverTip.internaltip_id,
                                  models.ReceiverTip.new.is_(True)) \
                          .order_by(models.InternalTip.creation_date)

        results2 = session.query(models.User, models.ReceiverTip, models.InternalTip, models.Comment) \
                                 .filter(models.User.id == models.ReceiverTip.receiver_id,
                                         models.ReceiverTip.internaltip_id == models.Comment.internaltip_id,
                                         models.InternalTip.id == models.ReceiverTip.internaltip_id,
                                         models.Comment.new.is_(True)) \
                                 .order_by(models.Comment.creation_date)

        results3 = session.query(models.User, models.ReceiverTip, models.InternalTip, models.WhistleblowerFile) \
                          .filter(models.User.id == models.ReceiverTip.receiver_id,
                                    models.ReceiverTip.id == models.WhistleblowerFile.receivertip_id,
                                    models.InternalTip.id == models.ReceiverTip.internaltip_id,
                                    models.InternalFile.id == models.WhistleblowerFile.internalfile_id,
                                    models.WhistleblowerFile.new.is_(True)) \
                          .order_by(models.InternalFile.creation_date)

        results4 = session.query(models.User, models.ReceiverTip, models.InternalTip, models.ReceiverFile) \
                          .filter(models.User.id == models.ReceiverTip.receiver_id,
                                  models.ReceiverTip.internaltip_id == models.ReceiverFile.internaltip_id,
                                  models.InternalTip.id == models.ReceiverTip.internaltip_id,
                                  models.ReceiverFile.new.is_(True)) \
                          .order_by(models.ReceiverFile.creation_date)

        for user, rtip, itip, obj in itertools.chain(results1, results2, results3, results4):
            tid = user.tid

            if (tid in silent_tids) or \
                rtips_ids.get(rtip.id, False) or \
                rtip.last_notification > rtip.last_access or \
                (isinstance(obj, models.ReceiverTip) and itip.operator_id == user.id) or \
                (isinstance(obj, (models.Comment, models.ReceiverFile)) and \
                 (obj.author_id == user.id or
                  obj.visibility == models.EnumVisibility.personal.name)):
                obj.new = False
                continue

            try:
                if isinstance(obj, models.ReceiverTip):
                    data = {'type': 'tip'}
                else:
                    data = {'type': 'tip_update'}

                data['user'] = user_serialize_user(session, user, user.language)
                data['tip'] = serializers.serialize_rtip(session, itip, rtip, user.language)

                self.process_mail_creation(session, tid, data)

                # Mark the report as notified only after the mail has been
                # successfully created, so that a rendering failure leaves the
                # report eligible for retry on the next run instead of being
                # silently and permanently flagged as notified.
                obj.new = False
                rtip.last_notification = now
                rtips_ids[rtip.id] = True
            except Exception:
                log.err("Unable to generate notification for report %s", rtip.id, tid=tid)

        if now < datetime.fromtimestamp(timestamp_daily_notifications) + timedelta(1):
            return

        config.set_val('timestamp_daily_notifications', now)

        for tid in self.state.tenants:
            self.db_generate_emails_for_expiring_reports(session, tid)

        self.db_generate_email_for_unread_reports(session, now, silent_tids)

        for user in session.query(models.User).filter(models.User.id == models.ReceiverTip.receiver_id,
                                                      not_(models.User.tid.in_(silent_tids)),
                                                      models.ReceiverTip.internaltip_id == models.InternalTip.id,
                                                      models.InternalTip.reminder_date < now).distinct():

            data = {'type': 'tip_reminder'}

            try:
                data['user'] = user_serialize_user(session, user, user.language)
                self.process_mail_creation(session, user.tid, data)
            except Exception as e:
                log.err("Unable to generate a user notification: %s", e, tid=user.tid)



@transact
def get_mails_from_the_pool(session):
    """
    Fetch up to 100 email from the pool of email to be sent
    """
    ret = []

    for mail in session.query(models.Mail).order_by(models.Mail.creation_date).limit(100):
        ret.append({
            'id': mail.id,
            'address': mail.address,
            'subject': mail.subject,
            'body': mail.body,
            'tid': mail.tid
        })

    return ret


class Notification(LoopingJob):
    interval = 10
    monitor_interval = 3 * 60

    def generate_emails(self):
        return MailGenerator(self.state).generate()

    @defer.inlineCallbacks
    def spool_emails(self):
        mails = yield get_mails_from_the_pool()
        for mail in mails:
            sent = yield self.state.sendmail(mail['tid'], mail['address'], mail['subject'], mail['body'])
            if sent:
                yield tw(db_del, models.Mail, models.Mail.id == mail['id'])

            yield deferred_sleep(1)

    @defer.inlineCallbacks
    def operation(self):
        yield self.generate_emails()
        yield self.spool_emails()
