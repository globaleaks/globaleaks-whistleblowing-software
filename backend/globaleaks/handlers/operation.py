from twisted.internet.defer import inlineCallbacks

from globaleaks.handlers.base import BaseHandler
from globaleaks.rest import errors, requests


class OperationHandler(BaseHandler):
    """
    Base handler for implementing handlers for executing platform configuration
    """
    require_confirmation = []

    # Optional per-operation permission map: when non-empty every operation must be listed and the
    # session must hold the mapped permission
    operation_permissions = {}

    # The operations confirmed with the password also by the users having
    # the two factor authentication enabled
    require_password_confirmation = []

    # The operations changing nothing of what is cached, after which the
    # cache is kept in the handlers that invalidate it
    keep_cache = []

    def operation_descriptors(self):
        raise NotImplementedError

    @inlineCallbacks
    def put(self, *args, **kwargs):
        request = self.validate_request(self.request.content.read(), requests.OpsDesc)

        if self.operation_permissions:
            permission = self.operation_permissions.get(request['operation'])
            if not permission or not (self.session and self.session.has_permission(permission)):
                raise errors.ForbiddenOperation

        if request['operation'] in self.require_confirmation:
            yield self.check_confirmation()
        elif request['operation'] in self.require_password_confirmation:
            yield self.check_confirmation(password=True)

        if request['operation'] in self.keep_cache:
            self.invalidate_cache = False

        func = self.operation_descriptors().get(request['operation'], None)
        if func:
            ret = yield func(self, request['args'], *args, **kwargs)
            return ret

        return None
