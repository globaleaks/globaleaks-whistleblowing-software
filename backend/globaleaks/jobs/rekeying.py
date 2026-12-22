"""
Rekeying job: processes the tasks enqueued at login, requiring the key of the user: the upgrade of the
keys and of the encrypted data to the current cryptography and the sharing of the identity access
requests with the custodians (see globaleaks.utils.rekeying)
"""
import time

from nacl.exceptions import CryptoError
from twisted.internet import reactor
from twisted.internet.defer import inlineCallbacks
from twisted.internet.task import deferLater

from globaleaks.jobs.job import LoopingJob
from globaleaks.utils.log import log
from globaleaks.utils.rekeying import INTERRUPTED, _expired, _remove_expired_tasks, enabled, files_done, \
                                      get_identity_requests_to_share, get_secondary_escrow_tids, \
                                      get_tips_to_rekey, get_tips_with_files, queue, rekey_secondary_escrow_key, \
                                      rekey_tip, rekey_tip_files, secondary_escrow, share_identity_request, tips_failed


# Time after which a run of the job stops starting new steps. The job runs
# every 10 seconds: the budget limits the share of the time spent by the
# upgrade, competing for the CPU (and for the GIL) with the requests.
TIME_BUDGET = 5

# Pause between the steps of a run, each a transaction holding the write
# lock: SQLite grants the lock without any fairness, and steps performed back
# to back would keep the requests waiting for it for most of a run
STEP_PAUSE = 0.02


def _pause():
    return deferLater(reactor, STEP_PAUSE, lambda: None)


@inlineCallbacks
def _for_each_tip(task, step, ids, deadline):
    """
    Perform a step on each report once per task, even if the task is resumed by a following run

    :param step: A tuple (name, function of the report id)
    :return: True if all the reports have been processed
    """
    done = task.setdefault('done', set())
    name, function = step

    for itip_id in ids:
        if (name, itip_id) in done:
            continue

        done.add((name, itip_id))

        if (yield function(itip_id)) == INTERRUPTED:
            done.discard((name, itip_id))

        yield _pause()

        if _expired(deadline):
            return False

    return True


def _is_permanent(e):
    """
    Return True for the failures that do not change by themselves (e.g. a
    key that does not decrypt or does not match), unlike the ones of the
    database (e.g. locked)
    """
    return isinstance(e, (CryptoError, ValueError))


def _tip_failed(itip_id, source, e):
    """
    Remember the report that the key of a holder failed to upgrade (see tips_failed)
    """
    if _is_permanent(e):
        tips_failed.add((source[1] if source[0] == 'user' else itip_id, itip_id))


@inlineCallbacks
def _rekey_tip(itip_id, source):
    try:
        yield rekey_tip(itip_id, source)
    except Exception as e:
        _tip_failed(itip_id, source, e)
        log.err("Unable to upgrade the encryption of tip %s: %s", itip_id, e)


@inlineCallbacks
def _share_identity_request(task, iar_id):
    try:
        yield share_identity_request(task['tid'], task['id'], task['cc'], iar_id)
    except Exception as e:
        log.err("Unable to share the identity access request %s: %s", iar_id, e)


@inlineCallbacks
def _rekey_files_of_tip(itip_id, source, deadline=None):
    try:
        ret = yield rekey_tip_files(itip_id, source, deadline)
        if ret is True:
            files_done.add(itip_id)

        return ret
    except Exception as e:
        _tip_failed(itip_id, source, e)
        log.err("Unable to upgrade the keys of the files of tip %s: %s", itip_id, e)


@inlineCallbacks
def _process_secondary_escrow_keys(task, deadline):
    """
    Perform the upgrade of the escrow keys of the secondary tenants
    accessible with the root escrow key held by the user of a task

    :return: True if completed
    """
    for tid in (yield get_secondary_escrow_tids()):
        if tid in task['failed']:
            continue

        try:
            result = yield rekey_secondary_escrow_key(task['id'], task['cc'], tid, task.setdefault('root_keys', {}))
            if result is None:
                # Not attempted again
                task['failed'].add(tid)
                secondary_escrow['failed'].add(tid)
            elif not result:
                return True
        except Exception as e:
            task['failed'].add(tid)
            if _is_permanent(e):
                # Not depending on the task: not attempted again at every login
                secondary_escrow['failed'].add(tid)

            log.err("Unable to upgrade the escrow key of tenant %d: %s", tid, e)

        yield _pause()

        if _expired(deadline):
            return False

    return True


@inlineCallbacks
def process_task(task, deadline):
    """
    Perform the work requiring the key of a task: the identity access requests
    are given to the custodians missing them and the data accessible with the
    key is upgraded

    :return: True if completed
    """
    if task['type'] == 'user':
        ids = list((yield get_identity_requests_to_share(task['tid'], task['id'])))
        if not (yield _for_each_tip(task, ('requests', lambda iar_id: _share_identity_request(task, iar_id)), ids, deadline)):
            return False

    if not enabled():
        return True

    if task['type'] == 'whistleblower':
        source = ('whistleblower', task['cc'])
        filters = {'itip_id': task['id']}
    else:
        if task.get('escrow'):
            if not (yield _process_secondary_escrow_keys(task, deadline)):
                return False

            task['escrow'] = False
            task.pop('root_keys', None)

        source = ('user', task['id'], task['cc'])
        filters = {'user_id': task['id']}

    ids = yield get_tips_to_rekey(task['tid'], **filters)
    if not (yield _for_each_tip(task, ('tips', lambda itip_id: _rekey_tip(itip_id, source)), ids, deadline)):
        return False

    ids = yield get_tips_with_files(task['tid'], **filters)
    return (yield _for_each_tip(task, ('files', lambda itip_id: _rekey_files_of_tip(itip_id, source, deadline)), ids, deadline))


@inlineCallbacks
def run(time_budget=None):
    """
    Process the queue of the tasks; invoked periodically by the Rekeying job.

    Every run performs at least one step (a transaction) and stops starting
    new steps once the time budget is exhausted; the remaining work is
    performed by the following runs. Completed and expired tasks are removed
    from the queue.
    """
    if time_budget is None:
        time_budget = TIME_BUDGET

    deadline = time.monotonic() + time_budget

    _remove_expired_tasks()

    for key in list(queue):
        task = queue.get(key)
        if task is None:
            continue

        try:
            completed = yield process_task(task, deadline)
        except Exception as e:
            log.err("Unable to perform the upgrade of the encryption: %s", e)
            completed = True

        if queue.get(key) is task:
            if completed:
                del queue[key]
            else:
                # The following run starts from the other tasks
                queue.move_to_end(key)

        if _expired(deadline):
            break


class Rekeying(LoopingJob):
    """
    Upgrade the keys and the encrypted data to the current cryptography
    processing the tasks enqueued at login (see globaleaks.utils.rekeying)
    """
    interval = 10

    # A run stops starting new steps after TIME_BUDGET seconds;
    # the step in progress, a short transaction, is always completed
    monitor_interval = 5 * 60

    announced = False

    @inlineCallbacks
    def operation(self):
        if not Rekeying.announced:
            Rekeying.announced = True
            if enabled():
                log.info("Hybrid encryption ML-KEM-1024 + P-384 enabled")
            else:
                log.err("Hybrid encryption ML-KEM-1024 + P-384 not available on this system (support available only starting from Debian 13 and Ubuntu 26.04)")

        yield run()
