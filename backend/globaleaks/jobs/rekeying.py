# Implements the upgrade of the escrow keys of the secondary tenants
from globaleaks import rekeying
from globaleaks.jobs.job import LoopingJob
from globaleaks.utils.log import log


class Rekeying(LoopingJob):
    """
    Upgrade the escrow keys of the secondary tenants to the current
    cryptography processing the tasks enqueued at login (see globaleaks.rekeying)
    """
    interval = 10

    # A run stops starting new steps after rekeying.TIME_BUDGET seconds;
    # the step in progress, a short transaction, is always completed
    monitor_interval = 5 * 60

    announced = False

    def operation(self):
        if not Rekeying.announced:
            Rekeying.announced = True
            if rekeying.enabled():
                log.info("Hybrid encryption ML-KEM-1024 + P-384 enabled")
            else:
                log.err("Hybrid encryption ML-KEM-1024 + P-384 not available on this system (support available only starting from Debian 13 and Ubuntu 26.04)")

        return rekeying.run()
