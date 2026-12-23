# Implements the upgrade of the keys and of the encrypted data
from twisted.internet.defer import inlineCallbacks

from globaleaks import rekeying
from globaleaks.jobs.job import LoopingJob
from globaleaks.utils.log import log


class Rekeying(LoopingJob):
    """
    Upgrade the keys and the encrypted data to the current cryptography
    processing the tasks enqueued at login (see globaleaks.rekeying)
    """
    interval = 10

    # A run stops starting new steps after rekeying.TIME_BUDGET seconds;
    # the step in progress, a short transaction, is always completed
    monitor_interval = 5 * 60

    announced = False

    @inlineCallbacks
    def operation(self):
        if not Rekeying.announced:
            Rekeying.announced = True
            if rekeying.enabled():
                log.info("Hybrid encryption ML-KEM-1024 + P-384 enabled")
            else:
                log.err("Hybrid encryption ML-KEM-1024 + P-384 not available on this system (support available only starting from Debian 13 and Ubuntu 26.04)")

        yield rekeying.run()
