from globaleaks.handlers.base import BaseHandler
from globaleaks.rest import requests


class OperationHandler(BaseHandler):
    """
    Base handler for implementing handlers for executing platform configuration
    """
    require_confirmation = []

    # The operations confirmed with the password also by the users having
    # the two factor authentication enabled
    require_password_confirmation = []

    def operation_descriptors(self):
        raise NotImplementedError

    def put(self, *args, **kwargs):
        request = self.validate_request(self.request.content.read(), requests.OpsDesc)

        if request['operation'] in self.require_confirmation:
            self.check_confirmation()
        elif request['operation'] in self.require_password_confirmation:
            self.check_confirmation(password=True)

        func = self.operation_descriptors().get(request['operation'], None)
        if func:
            return func(self, request['args'], *args, **kwargs)
