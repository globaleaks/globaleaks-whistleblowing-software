import os
import re

from sqlalchemy.sql.expression import or_
from twisted.internet.defer import inlineCallbacks

from globaleaks import models
from globaleaks.handlers.base import BaseHandler
from globaleaks.orm import db_write_lock, transact
from globaleaks.rest import errors, requests
from globaleaks.state import State
from globaleaks.utils.fs import directory_traversal_check
from globaleaks.utils.utility import uuid4, is_uuid4


special_files = ['css', 'favicon', 'logo', 'logo-dark', 'script']


@transact
def get_files(session, tid):
    """
    Transaction to retrieve the list of files configured on a tenant

    :param session: An ORM session
    :param tid: The tenant ID on which perform the lookup
    :return: A list of descriptors of the configured files
    """
    ret = []

    for sf in session.query(models.File).filter(models.File.tid == tid):
        if not is_uuid4(sf.name):
            # Do not include files named with a uuid4 that a used to
            # associate files to other models like Context and User
            ret.append({
                'id': sf.id,
                'name': sf.name
            })

    return ret


def db_add_file(session, tid, file_id, name):
    """
    Transaction to register a file on a tenant

    :param session: An ORM session
    :param tid: The tenant ID
    :param file_id: The ID of the file to be added
    :param name: The file name
    """
    file_obj = models.File()
    file_obj.tid = tid
    file_obj.id = file_id
    file_obj.name = name
    session.merge(file_obj)


def db_get_file_by_id_or_name(session, tid, id_or_name):
    return session.query(models.File) \
                  .filter(models.File.tid == tid,
                          or_(models.File.id == id_or_name,
                              models.File.name == id_or_name)).one_or_none()


@transact
def get_file_id_by_name(session, tid, name):
    """
    Transaction returning a file ID given the file name

    :param session: An ORM session
    :param tid: A tenant on which performing the lookup
    :param name: A file name
    :return: A result model
    """
    file_obj = db_get_file_by_id_or_name(session, tid, name)
    return file_obj.id if file_obj else ''


@transact
def replace_file(session, tid, file_id, name):
    """
    Register a file in place of the one of the same name, in one
    transaction: two uploads of the same name at once would otherwise
    remove one the file of the other, and register a file failing for the
    name already registered

    :return: The id of the file replaced, whose content is to be removed
    """
    db_write_lock(session)

    replaced = session.query(models.File) \
                      .filter(models.File.tid == tid,
                              models.File.name == name).one_or_none()

    if replaced is not None:
        session.delete(replaced)
        session.flush()

    db_add_file(session, tid, file_id, name)

    return replaced.id if replaced is not None else None


@transact
def delete_file_if_existing(session, tid, id_or_name, by_name_only=False):
    if by_name_only:
        file_obj = session.query(models.File) \
                          .filter(models.File.tid == tid,
                                  models.File.name == id_or_name).one_or_none()
    else:
        file_obj = db_get_file_by_id_or_name(session, tid, id_or_name)

    if not file_obj:
        return

    path = os.path.join(State.settings.files_path, file_obj.id)
    directory_traversal_check(State.settings.files_path, path)
    if os.path.exists(path):
        os.remove(path)

    return session.delete(file_obj)


class FileInstance(BaseHandler):
    check_roles = {'admin', 'receiver'}
    invalidate_cache = True
    upload_handler = True

    allowed_mimetypes = [
        'audio/mpeg',
        'application/pdf',
        'font/ttf',
        'font/woff',
        'font/woff2',
        'image/gif',
        'image/jpeg',
        'image/png',
        'image/webp',
        'image/x-icon',
        'text/plain',
        'video/mp4'
    ]

    def permission_check(self, name):
        if self.session.role == 'admin':
            if name not in ['logo', 'logo-dark'] and \
               not re.match(requests.uuid_regexp, name) and \
               not self.session.has_permission('can_upload_files'):
                raise errors.InvalidAuthentication

        else:
            if name not in ['logo', 'logo-dark'] or \
                    not self.session.has_permission('can_edit_general_settings'):
                raise errors.InvalidAuthentication

    @inlineCallbacks
    def post(self, name):
        self.permission_check(name)

        if name == 'css':
            self.allowed_mimetypes = ['text/css']
        elif name == 'favicon':
            self.allowed_mimetypes = ['image/vnd.microsoft.icon']
        elif name in ['logo', 'logo-dark'] or re.match(requests.uuid_regexp, name):
            self.allowed_mimetypes = ['image/gif', 'image/jpeg', 'image/png', 'image/webp']
        elif name == 'script':
            self.allowed_mimetypes = ['text/javascript']

        if self.uploaded_file['type'] not in self.allowed_mimetypes:
            raise errors.InputValidationError

        if name in special_files or re.match(requests.uuid_regexp, name):
            self.uploaded_file['name'] = name
        elif self.uploaded_file['name'] in special_files or re.match(requests.uuid_regexp, self.uploaded_file['name']):
            # A custom file takes its name from the client: named as the
            # files above, or as the id of another file, it would replace
            # them skipping the checks on their type and on their owner
            raise errors.InputValidationError

        id = uuid4()

        path = os.path.join(self.state.settings.files_path, id)

        # The file is written before being registered: a failure must leave
        # neither a file registered and never served nor remove the one
        # replaced, whose content is removed only once the new one is registered.
        #
        # The file replaced is the one of the name registered, that for
        # a custom file is the name of the file and not the one of the request,
        # and never the one whose id is that name
        try:
            yield self.write_upload_plaintext_to_disk(path)
            replaced_id = yield replace_file(self.request.tid, id, self.uploaded_file['name'])
        except Exception:
            if os.path.exists(path):
                os.remove(path)

            raise

        if replaced_id is not None:
            replaced_path = os.path.join(self.state.settings.files_path, replaced_id)
            directory_traversal_check(self.state.settings.files_path, replaced_path)
            if os.path.exists(replaced_path):
                os.remove(replaced_path)

        return id

    @inlineCallbacks
    def delete(self, name):
        self.permission_check(name)

        # Without the permission to upload files a name in the form of a uuid4
        # is allowed as the one of a picture (see permission_check): only the
        # picture of a user or of a context is deleted, and never the custom
        # file having that name as its id
        if not self.session.has_permission('can_upload_files') and re.match(requests.uuid_regexp, name):
            yield delete_file_if_existing(self.request.tid, name, True)
        else:
            yield delete_file_if_existing(self.request.tid, name)


class FileCollection(BaseHandler):
    check_roles = {'admin', 'receiver'}

    def get(self):
        """
        Return the list of files and their info
        """
        if self.session.role != 'admin' and not self.session.has_permission('can_edit_general_settings'):
            raise errors.InvalidAuthentication

        return get_files(self.request.tid)
