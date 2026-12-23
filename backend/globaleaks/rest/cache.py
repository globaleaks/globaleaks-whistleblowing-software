from collections import OrderedDict
from threading import RLock


class Cache:
    # Tune these safely
    MAX_ENTRIES_PER_TENANT = 256

    # tid -> OrderedDict[(resource, language)] = (content_type, data)
    _tenants = {}
    _lock = RLock()

    # The invalidations of every tenant and of each one, counted: what was
    # read before an invalidation is recognized by them and is not cached
    _generation = 0
    _generations = {}

    @classmethod
    def generation(cls, tid):
        """
        :return: A value changing at every invalidation of the cache of a tenant
        """
        with cls._lock:
            return cls._generation, cls._generations.get(tid, 0)

    @classmethod
    def get(cls, tid, resource, language):
        key = (resource, language)

        with cls._lock:
            tenant_cache = cls._tenants.get(tid)
            if not tenant_cache:
                return None

            try:
                value = tenant_cache.pop(key)
                # mark as most recently used
                tenant_cache[key] = value
                return value
            except KeyError:
                return None

    @classmethod
    def set(cls, tid, resource, language, content_type, data, generation=None):
        """
        :param generation: The generation of the cache when the data was read: after an
                           invalidation the data, possibly preceding the change, is not cached
        """
        key = (resource, language)
        value = (content_type, data)

        with cls._lock:
            if generation is not None and generation != cls.generation(tid):
                return value

            tenant_cache = cls._tenants.get(tid)

            if tenant_cache is None:
                tenant_cache = OrderedDict()
                cls._tenants[tid] = tenant_cache

            # refresh if already present
            tenant_cache.pop(key, None)
            tenant_cache[key] = value

            # LRU eviction per tenant
            while len(tenant_cache) > cls.MAX_ENTRIES_PER_TENANT:
                tenant_cache.popitem(last=False)

        return value

    @classmethod
    def invalidate(cls, tid=1, tenant_only=False):
        """
        :param tenant_only: Invalidate only the root tenant and not, with it, all the others
        """
        with cls._lock:
            if tid == 1 and not tenant_only:
                # global flush (root tenant semantics preserved)
                cls._tenants.clear()
                cls._generation += 1
            else:
                cls._tenants.pop(tid, None)
                cls._generations[tid] = cls._generations.get(tid, 0) + 1
