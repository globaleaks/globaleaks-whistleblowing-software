import os

from twisted.internet.defer import inlineCallbacks

from globaleaks.handlers.admin import file
from globaleaks.rest import errors
from globaleaks.tests import helpers
from globaleaks.utils.utility import uuid4

files = [
    {'handler': 'css', 'name': 'file.css'},
    {'handler': 'script', 'name': 'file.js'},
    {'handler': 'logo', 'name': 'file.png'},
    {'handler': 'logo-dark', 'name': 'file.png'},
    {'handler': 'favicon', 'name': 'file.ico'},
    {'handler': 'custom', 'name': 'file.txt'},
]

permissions = {'can_upload_files': True}


class TestFileInstance(helpers.TestHandler):
    _handler = file.FileInstance

    @inlineCallbacks
    def test_post_prevent_unauthorized_admin_uploads(self):
        for f in files:
            handler = self.request({}, role='admin', attachment=self.get_dummy_attachment(f['name']))
            if f['handler'] in ['logo', 'logo-dark']:
                yield handler.post(f['handler'])
            else:
                yield self.assertFailure(handler.post(f['handler']), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_post_prevent_wrong_filetypes(self):
        for f in files:
            handler = self.request({}, role='admin', permissions=permissions, attachment=self.get_dummy_attachment(f['name'] + ".wrong.ext"))
            yield self.assertFailure(handler.post(f['handler']), errors.InputValidationError)

    @inlineCallbacks
    def test_post_accepts_correct_files(self):
        for f in files:
            handler = self.request({}, role='admin', permissions=permissions, attachment=self.get_dummy_attachment(f['name']))
            yield handler.post(f['handler'])

    @inlineCallbacks
    def test_post_prevent_unauthorized_recipients_to_upload_any_file(self):
        for f in files:
            handler = self.request({}, role='receiver', attachment=self.get_dummy_attachment(f['name']))
            yield self.assertFailure(handler.post(f['handler']), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_post_enable_authorized_recipients_to_upload_the_logos_and_only_them(self):
        for f in files:
            handler = self.request({}, role='receiver', permissions={'can_edit_general_settings': True}, attachment=self.get_dummy_attachment(f['name']))
            if f['handler'] in ['logo', 'logo-dark']:
                yield handler.post(f['handler'])
            else:
                yield self.assertFailure(handler.post(f['handler']), errors.InvalidAuthentication)

    @inlineCallbacks
    def test_post_duplicated(self):
        handler = self.request({}, role='admin', permissions=permissions, attachment=self.get_dummy_attachment(files[0]['name']))
        yield handler.post(files[0]['handler'])
        yield handler.post(files[0]['handler'])

    @inlineCallbacks
    def test_post_duplicated_custom_file(self):
        # A custom file is replaced by the upload of a file of the same name
        for content in (b'first', b'second'):
            handler = self.request({}, role='admin', permissions=permissions,
                                   attachment=self.get_dummy_attachment('file.txt', content))
            file_id = yield handler.post('custom')

        response = yield file.get_files(1)
        self.assertEqual(response, [{'id': file_id, 'name': 'file.txt'}])

        self.assertEqual(os.listdir(self.state.settings.files_path), [file_id])
        with open(os.path.join(self.state.settings.files_path, file_id), 'rb') as f:
            self.assertEqual(f.read(), b'second')

    @inlineCallbacks
    def test_post_prevent_custom_file_named_as_a_file_of_another_kind(self):
        # A custom file named as the logo, the stylesheet, the script, the
        # favicon or as the id of another file replaced that file, skipping
        # the checks on the type and on the owner of a picture
        handler = self.request({}, role='admin', permissions=permissions, attachment=self.get_dummy_attachment('file.png'))
        logo_id = yield handler.post('logo')

        handler = self.request({}, role='admin', permissions=permissions, attachment=self.get_dummy_attachment('file.txt'))
        custom_id = yield handler.post('custom')

        for name in file.special_files + [custom_id, uuid4()]:
            attachment = self.get_dummy_attachment('file.txt')
            attachment['name'] = name
            handler = self.request({}, role='admin', permissions=permissions, attachment=attachment)
            yield self.assertFailure(handler.post('custom'), errors.InputValidationError)

        response = yield file.get_files(1)
        self.assertEqual(sorted(response, key=lambda x: x['name']),
                         [{'id': custom_id, 'name': 'file.txt'}, {'id': logo_id, 'name': 'logo'}])

        self.assertEqual(sorted(os.listdir(self.state.settings.files_path)), sorted([custom_id, logo_id]))

    @inlineCallbacks
    def test_post_not_written_is_not_registered(self):
        # A file registered and not written to disk would be listed and never
        # served, one written and not registered would stay on the disk, and
        # the failure must not remove the file that it replaces
        handler = self.request({}, role='admin', permissions=permissions, attachment=self.get_dummy_attachment('file.txt'))
        file_id = yield handler.post('custom')

        def failing(*args):
            raise OSError("No space left on device")

        for target, name in ((None, 'write_upload_plaintext_to_disk'), (file, 'db_add_file')):
            handler = self.request({}, role='admin', permissions=permissions, attachment=self.get_dummy_attachment('file.txt'))
            self.patch(target or handler, name, failing)
            yield self.assertFailure(handler.post('custom'), OSError)

            response = yield file.get_files(1)
            self.assertEqual(response, [{'id': file_id, 'name': 'file.txt'}])
            self.assertEqual(os.listdir(self.state.settings.files_path), [file_id])


    @inlineCallbacks
    def test_delete(self):
        handler = self.request({}, role='admin', permissions=permissions, attachment=self.get_dummy_attachment(files[0]['name']))
        file_id = yield handler.post(files[0]['handler'])
        yield handler.delete(file_id)


class TestFileInstancePictures(helpers.TestHandlerWithPopulatedDB):
    _handler = file.FileInstance

    def post_picture(self, tid, name):
        handler = self.request({}, tid=tid, role='admin', attachment=self.get_dummy_attachment('file.png'))
        return handler.post(name)

    @inlineCallbacks
    def test_delete_without_the_permission_to_upload_files_removes_only_pictures(self):
        # The id of a custom file is a uuid4 as the name of a picture: an
        # administrator not allowed to upload files deletes the pictures, and
        # not the custom files by their id
        handler = self.request({}, role='admin', permissions=permissions, attachment=self.get_dummy_attachment('file.txt'))
        custom_id = yield handler.post('custom')

        yield self.post_picture(1, self.dummyReceiver_1['id'])

        handler = self.request({}, role='admin')
        yield handler.delete(custom_id)
        yield handler.delete(self.dummyReceiver_1['id'])

        response = yield file.get_files(1)
        self.assertEqual(response, [{'id': custom_id, 'name': 'file.txt'}])


class TestFileCollection(helpers.TestHandler):
    _handler = file.FileCollection

    @inlineCallbacks
    def test_get(self):
        self._handler = file.FileInstance

        for f in files:
            handler = self.request({}, role='admin', permissions=permissions, attachment=self.get_dummy_attachment(f['name']))
            yield handler.post(f['handler'])

        self._handler = file.FileCollection
        handler = self.request(role='admin', permissions=permissions)
        response = yield handler.get()

        self.assertEqual(len(response), len(files))
