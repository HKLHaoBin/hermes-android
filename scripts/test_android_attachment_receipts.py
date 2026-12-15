"""Isolated pinned staging + synthetic requests. No server, network or user files."""
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from urllib.parse import urlparse

import patch_android_webui_security
import stage_android_webui
from test_android_webui_security import PINNED_WEBUI, load_definitions

PREFLIGHT = '/api/android/attachments/preflight'
UPLOAD = '/api/android/attachments/upload'
BOUNDARY = 'synthetic-boundary-93'
MEDIA = 'multipart/form-data; boundary=' + BOUNDARY


def multipart(row, data, *, sid='sid', token='op', extra=False):
    fields = [('session_id', sid.encode()), ('operation_token', token.encode()),
              ('envelope', json.dumps(row).encode()), ('file', data)]
    if extra:
        fields.append(fields[-1])
    body = io.BytesIO()
    for name, value in fields:
        body.write(f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"'.encode())
        if name == 'file':
            body.write(b'; filename="attachment"\r\nContent-Type: application/octet-stream')
        body.write(b'\r\n\r\n' + value + b'\r\n')
    body.write(f'--{BOUNDARY}--\r\n'.encode())
    return body.getvalue()


class Receipts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        for name in ('server.py', 'api/routes.py', 'api/helpers.py', 'api/upload.py',
                     'api/workspace.py', 'static/index.html'):
            (root / name).parent.mkdir(exist_ok=True)
            shutil.copyfile(PINNED_WEBUI / name, root / name)
        with patch.object(sys, 'argv', ['stage', str(root)]):
            if stage_android_webui.main() or patch_android_webui_security.main():
                raise AssertionError('staging failed')
        cls.root = root
        cls.route = staticmethod(load_definitions(root / 'api/routes.py', {'handle_post'}, {
            'RequestDiagnostics': NS(maybe_start=lambda *a, **kw: None), 'logger': None,
            '_csrf_exempt_path': lambda path: False, '_check_csrf': lambda h: h.csrf,
            '_csrf_rejection_error': lambda h: 'rejected',
            '_handle_extension_sidecar_proxy': lambda *a, **kw: False,
            'j': lambda h, result, status: (status, result),
            'handle_upload': lambda h: 'legacy', 'handle_workspace_upload': lambda h: 'workspace',
            'handle_upload_extract': lambda h: 'extract',
        })['handle_post'])
        cls.fs = load_definitions(root / 'api/workspace.py', {
            'open_anchored_create_fd', 'open_anchored_fd', '_DIR_FD_OK', '_O_NOFOLLOW',
            '_O_DIRECTORY', '_O_BINARY',
        }, {'Path': Path, 'os': os})

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name).resolve()
        self.active = self.profile = 'default'
        self.cookie = secrets.token_hex(16)
        auth = NS(is_auth_enabled=lambda: True, parse_cookie=lambda h: h.cookie,
                  CSRF_HEADER_NAME='X-Hermes-CSRF-Token', verify_csrf_token=lambda c, t: bool(c and t))
        # On Windows only, simulate capability flags for the synthetic success
        # cases. Actual I/O uses the pinned helpers with their original globals.
        self.io = NS(open_anchored_create_fd=self.fs['open_anchored_create_fd'],
                     open_anchored_fd=self.fs['open_anchored_fd'],
                     _DIR_FD_OK=True, _O_NOFOLLOW=True, _O_DIRECTORY=True)
        api = NS(auth=auth, workspace=self.io)
        modules = {
            'api': api, 'api.config': NS(MAX_UPLOAD_BYTES=20*1024*1024, STATE_DIR=self.state),
            'api.helpers': NS(arm_connection_close=lambda h: setattr(h, 'closed', True),
                              j=lambda h, result, status, **kw: (status, result)),
            'api.models': NS(is_safe_session_id=lambda sid: sid == 'sid',
                             get_session_profile_readonly=lambda sid: self.profile),
            'api.profiles': NS(_profiles_match=lambda a, b: a == b, get_active_profile_name=lambda: self.active),
        }
        spec = importlib.util.spec_from_file_location('api.android_attachment_receipts',
                                                       self.root / 'api/android_attachment_receipts.py')
        if spec is None or spec.loader is None:
            raise AssertionError('missing staged service')
        self.service = importlib.util.module_from_spec(spec)
        modules[spec.name] = self.service
        self.enterContext(patch.dict(sys.modules, modules))
        self.enterContext(patch.dict(os.environ, HERMES_ANDROID_WEBVIEW='1', HERMES_WEBUI_ATTACHMENT_DIR=''))
        spec.loader.exec_module(self.service)
        if not self.fs['_DIR_FD_OK']:
            # Windows fixture only: stand in for a directory handle with the
            # exact synthetic inbox. Do not patch the process-wide os module.
            inbox = self.state / 'attachments/sid'
            api_os = NS(**vars(os))
            api_os.O_NOFOLLOW, api_os.O_NONBLOCK = 0x20000, 0x800

            def parent(root, path, *, want_dir):
                self.assertEqual((root, path, want_dir), (self.state, inbox, True))
                return inbox

            def read_leaf(name, flags, *, dir_fd):
                self.assertIs(dir_fd, inbox)
                self.assertEqual(Path(name).name, name)
                self.assertEqual(flags, os.O_RDONLY | api_os.O_NOFOLLOW | api_os.O_NONBLOCK)
                return self.fs['open_anchored_fd'](self.state, inbox / name, want_dir=False)

            self.io.open_anchored_fd = parent
            api_os.open = read_leaf
            api_os.close = lambda fd: None if fd is inbox else os.close(fd)
            self.enterContext(patch.object(self.service, 'os', api_os))
        self.data = secrets.token_bytes(137) + b'\r\n'
        digest = hashlib.sha256(self.data).hexdigest()
        self.row = dict(session_id='sid', operation_token='op', schema_version=1,
                        attachment_id=digest, sha256=digest, size=len(self.data),
                        filename='example.zip', mime='application/zip')

    def request(self, path, data=b'', media='application/json', csrf=True, duplicate=False):
        headers = Message()
        headers['Host'] = '127.0.0.1:1234'
        headers['Origin'] = 'http://' + headers['Host']
        headers['Cookie'] = self.cookie
        headers['X-Hermes-CSRF-Token'] = secrets.token_hex(8)
        headers['Content-Type'] = media
        headers['Content-Length'] = str(len(data))
        if duplicate:
            headers['Content-Length'] = str(len(data))
        handler = NS(server=NS(server_address=('127.0.0.1', 1234)), cookie=self.cookie, csrf=csrf,
                     path=path, command='POST', headers=headers, rfile=io.BytesIO(data))
        return self.route(handler, urlparse(path))

    def preflight(self, *rows, **kw):
        body = dict(session_id='sid', operation_token='op', attachments=rows or [self.row])
        return self.request(PREFLIGHT, json.dumps(body).encode(), **kw)

    def upload(self, row=None, data=None, **kw):
        return self.request(UPLOAD, multipart(row or self.row, self.data if data is None else data, **kw), MEDIA)

    def test_guard_order_and_legacy_dispatch(self):
        self.assertEqual(self.preflight(csrf=False)[0], 403)
        self.assertEqual(self.request('/api/upload'), 'legacy')
        self.assertEqual(self.request('/api/workspace/upload'), 'workspace')
        self.assertEqual(self.request('/api/upload/extract'), 'extract')
        self.assertIn('verified_import_receipt', (self.root / 'api/upload.py').read_text(encoding='utf-8'))
        self.io._DIR_FD_OK = False
        self.assertEqual(self.preflight()[0], 503)
        self.io._DIR_FD_OK = True
        self.cookie = ''
        self.assertEqual(self.preflight()[0], 403)
        self.assertFalse(list(self.state.iterdir()))

    def test_anchor_drift_fails_before_hook(self):
        shutil.copyfile(PINNED_WEBUI / 'server.py', self.state / 'server.py')
        (self.state / 'api').mkdir()
        (self.state / 'static').mkdir()
        (self.state / 'static/index.html').touch()
        original = (PINNED_WEBUI / 'api/routes.py').read_text(encoding='utf-8')
        anchor = '    if parsed.path == "/api/upload":'
        for change in ('', anchor + '\n' + anchor):
            (self.state / 'api/routes.py').write_text(original.replace(anchor, change), encoding='utf-8', newline='\n')
            with patch.object(sys, 'argv', ['stage', str(self.state)]), self.assertRaises(RuntimeError):
                stage_android_webui.main()
            self.assertFalse((self.state / 'api/android_attachment_receipts.py').exists())

    def test_exact_receipt_no_extraction_or_replay(self):
        self.assertEqual(self.preflight(), (200, dict(status='supported', session_id='sid',
                                                      operation_token='op', attachments=[self.row])))
        self.assertFalse(list(self.state.iterdir()))
        self.assertEqual(self.preflight()[0], 409)
        code, result = self.upload()
        self.assertEqual(code, 200)
        ref = result['remote_reference']
        self.assertRegex(ref, r'^a1-[0-9a-f]{64}$')
        self.assertEqual(result, dict(status='confirmed', session_id='sid', operation_token='op',
                                      envelope=self.row, confirmed_size=len(self.data),
                                      confirmed_sha256=self.row['sha256'], remote_reference=ref))
        inbox = self.state / 'attachments/sid'
        self.assertEqual(list(inbox.iterdir()), [inbox / ref])
        self.assertTrue((inbox / ref).read_bytes() == self.data)
        self.assertEqual(self.upload()[0], 409)
        self.service._pending.clear()
        self.assertEqual(self.preflight()[0], 409)

    def test_bad_metadata_and_duplicates(self):
        for change in (dict(schema_version=True), dict(size=False), dict(size=20_000_001),
                       dict(sha256='A'*64), dict(filename='../other'), dict(session_id='other'),
                       dict(operation_token='other'), dict(remote_reference='foreign')):
            self.assertEqual(self.preflight(dict(self.row, **change))[0], 400)
        self.assertEqual(self.preflight(self.row, self.row)[0], 400)
        self.assertEqual(self.preflight(duplicate=True)[0], 400)
        self.assertEqual(self.request(PREFLIGHT, b'{"session_id":1,"session_id":2}')[0], 400)
        self.assertFalse(list(self.state.iterdir()))

    def test_requires_exact_live_admission_before_effects(self):
        self.assertEqual(self.upload()[0], 409)
        self.assertEqual(self.preflight()[0], 200)
        self.assertEqual(self.upload(extra=True)[0], 400)
        self.assertEqual(self.upload(sid='other')[0], 400)
        self.assertEqual(self.upload(token='other')[0], 400)
        self.assertEqual(self.upload(dict(self.row, filename='changed'))[0], 409)
        self.assertEqual(self.upload(data=bytes(len(self.data)))[0], 400)
        self.active = 'other'
        self.assertEqual(self.upload()[0], 404)
        self.active = self.profile
        self.cookie = secrets.token_hex(16)
        self.assertEqual(self.upload()[0], 409)
        self.assertFalse(list(self.state.iterdir()))

    def test_unsafe_parent_preserved(self):
        self.assertEqual(self.preflight()[0], 200)
        parent = self.state / 'attachments'
        parent.touch()
        self.assertEqual(self.upload()[0], 409)
        self.assertEqual(parent.stat().st_size, 0)

    def _change_owner_while_waiting(self, *, deleted):
        from threading import Event

        self.assertEqual(self.preflight()[0], 200)
        lock = self.service._create_lock
        waiting = Event()

        class WaitingLock:
            def __enter__(self):
                waiting.set()
                if not lock.acquire(timeout=5):
                    raise TimeoutError('creation lock not released')

            def __exit__(self, *exc):
                lock.release()

        with patch.object(self.service, '_create_lock', WaitingLock()), ThreadPoolExecutor(1) as pool:
            with lock:
                request = pool.submit(self.upload)
                self.assertTrue(waiting.wait(5))
                if deleted:
                    self.enterContext(patch.object(self.service, 'get_session_profile_readonly', side_effect=KeyError))
                else:
                    # Still visible, but no longer the exact admitted owner.
                    self.active = self.profile = 'transferred'
            result = request.result(timeout=5)
        self.assertFalse(list(self.state.iterdir()))
        self.assertEqual(result, (404 if deleted else 403, {'status': 'rejected'}))
        if not deleted:
            self.active = self.profile = 'default'
            self.assertEqual(self.upload()[0], 409)

    def test_deleted_while_waiting_cannot_create(self):
        self._change_owner_while_waiting(deleted=True)

    def test_transferred_while_waiting_cannot_create(self):
        self._change_owner_while_waiting(deleted=False)

    def test_owner_change_after_create_still_prevents_confirmation(self):
        self.assertEqual(self.preflight()[0], 200)
        create = self.io.open_anchored_create_fd

        def transfer(root, dest):
            fd = create(root, dest)
            self.active = self.profile = 'transferred'
            return fd

        self.io.open_anchored_create_fd = transfer
        self.assertEqual(self.upload(), (500, {'status': 'uncertain'}))

    def test_missing_nonblock_is_unsupported_before_effects(self):
        api_os = NS(**vars(self.service.os))
        del api_os.O_NONBLOCK
        with patch.object(self.service, 'os', api_os):
            self.assertEqual(self.preflight(), (503, {'status': 'unsupported'}))
        self.assertFalse(list(self.state.iterdir()))

    def test_replaced_fifo_requires_nonblocking_anchored_open(self):
        self.assertEqual(self.preflight()[0], 200)
        api_os = NS(**vars(self.service.os))
        opened = []
        flags_seen = []

        def replaced(leaf, flags, *, dir_fd):
            flags_seen.append(flags)
            if not flags & api_os.O_NONBLOCK or not flags & api_os.O_NOFOLLOW:
                raise OSError('unsafe leaf open')  # Never let the test itself block.
            if hasattr(os, 'mkfifo') and os.open in os.supports_dir_fd:
                os.unlink(leaf, dir_fd=dir_fd)
                os.mkfifo(leaf, dir_fd=dir_fd)
                fd = os.open(leaf, flags, dir_fd=dir_fd)
            else:
                fd, writer = os.pipe()  # Windows: synthetic nonregular leaf.
                os.close(writer)
            opened.append(fd)
            return fd

        api_os.open = replaced
        with patch.object(self.service, 'os', api_os):
            result = self.upload()
        self.assertEqual(len(flags_seen), 1)
        self.assertEqual(len(opened), 1)
        self.assertEqual(result, (500, {'status': 'uncertain'}))
        with self.assertRaises(OSError):
            os.fstat(opened[0])
        self.assertEqual(self.upload()[0], 409)

    def test_wrong_persisted_bytes_never_confirm(self):
        self.assertEqual(self.preflight()[0], 200)
        api_os = NS(**vars(self.service.os))
        open_leaf = api_os.open
        corrupted = []

        def corrupt(name, flags, *, dir_fd):
            (self.state / 'attachments/sid' / name).write_bytes(bytes(len(self.data)))
            corrupted.append(name)
            return open_leaf(name, flags, dir_fd=dir_fd)

        api_os.open = corrupt
        with patch.object(self.service, 'os', api_os):
            self.assertEqual(self.upload(), (500, {'status': 'uncertain'}))
        self.assertEqual(len(corrupted), 1)
        self.assertEqual(self.upload()[0], 409)

    def test_distinct_uploads_converge_on_missing_inbox(self):
        from threading import Event

        other = self.data + b'!'
        digest = hashlib.sha256(other).hexdigest()
        second = dict(self.row, size=len(other), sha256=digest, attachment_id=digest)
        self.assertEqual(self.preflight(self.row, second)[0], 200)
        parent = self.state / 'attachments'
        self.assertFalse(parent.exists())

        # Hold the first creator after its missing-parent observation. The
        # second either contends on the actual service lock or also observes
        # the missing parent. Never use a sleep to select the interleaving.
        observed = Event()
        converged = Event()
        create_lock = getattr(self.service, '_create_lock', None)
        if create_lock is not None:
            class ObservedLock:
                def __enter__(self):
                    if not create_lock.acquire(blocking=False):
                        converged.set()
                        create_lock.acquire()

                def __exit__(self, *exc):
                    create_lock.release()

            self.enterContext(patch.object(self.service, '_create_lock', ObservedLock()))

        def create(root, dest):
            # Model the pinned openat branch's non-idempotent mkdir even
            # on Windows, then delegate exclusive leaf creation as usual.
            if not parent.exists():
                if observed.is_set():
                    converged.set()
                observed.set()
                if not converged.wait(5):
                    raise TimeoutError('uploads did not converge')
                parent.mkdir()
            return self.fs['open_anchored_create_fd'](root, dest)

        self.io.open_anchored_create_fd = create
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.upload)
            self.assertTrue(observed.wait(5))
            next_upload = pool.submit(self.upload, second, other)
            results = [first.result(), next_upload.result()]
        self.assertTrue(converged.is_set())
        self.assertEqual(sorted(code for code, _ in results), [200, 200])
        refs = set()
        for (_, receipt), row, data in zip(results, (self.row, second), (self.data, other)):
            self.assertEqual(receipt['status'], 'confirmed')
            self.assertEqual(receipt['envelope'], row)
            self.assertEqual(receipt['confirmed_sha256'], row['sha256'])
            ref = receipt['remote_reference']
            refs.add(ref)
            self.assertTrue((parent / 'sid' / ref).read_bytes() == data)
            self.assertEqual(self.upload(row, data)[0], 409)
        self.assertEqual(len(refs), 2)

    def test_concurrent_duplicate_has_one_winner(self):
        self.assertEqual(self.preflight()[0], 200)
        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(lambda _: self.upload()[0], range(2)))
        self.assertEqual(sorted(codes), [200, 409])


if __name__ == '__main__':
    unittest.main()
