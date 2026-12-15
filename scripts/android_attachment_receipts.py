"""Android-only v1 preflight and single-file receipts. No turn authority."""
from contextlib import ExitStack
import hashlib
import json
import os
import re
import stat
import threading
import time

from api import auth, workspace
from api.config import MAX_UPLOAD_BYTES, STATE_DIR
from api.helpers import arm_connection_close, j
from api.models import get_session_profile_readonly, is_safe_session_id
from api.profiles import _profiles_match, get_active_profile_name

_PREFLIGHT = '/api/android/attachments/preflight'
_UPLOAD = '/api/android/attachments/upload'
_META_LIMIT = 65536
_FILE_LIMIT = min(20_000_000, MAX_UPLOAD_BYTES - 8192)
_FIELDS = {'schema_version', 'session_id', 'operation_token', 'filename', 'mime',
           'size', 'sha256', 'attachment_id'}
_lock = threading.Lock()
_create_lock = threading.Lock()
_pending = {}


class Denied(Exception):
    def __init__(self, status=400):
        self.status = status


def _require(ok, status=400):
    if not ok:
        raise Denied(status)


def _single(handler, name):
    values = handler.headers.get_all(name, [])
    _require(len(values) == 1)
    return values[0]


def _principal(handler):
    host, port = handler.server.server_address[:2]
    _require(os.getenv('HERMES_ANDROID_WEBVIEW') == '1' and host == '127.0.0.1'
             and auth.is_auth_enabled(), 503)
    _require(_single(handler, 'Host') == f'{host}:{port}' and
             _single(handler, 'Origin') == f'http://{host}:{port}', 403)
    _single(handler, 'Cookie')
    cookie = auth.parse_cookie(handler)
    _require(cookie and auth.verify_csrf_token(cookie, _single(handler, auth.CSRF_HEADER_NAME)), 403)
    return hashlib.sha256(cookie.encode()).digest()


def _owner(handler, sid):
    principal = _principal(handler)
    try:
        profile = get_session_profile_readonly(sid)
    except (KeyError, ValueError):
        raise Denied(404) from None
    active = get_active_profile_name()
    _require(_profiles_match(profile, active), 404)
    return principal, active, profile


def _object(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _json(data):
    try:
        value = json.loads(data.decode('utf-8'), object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise Denied() from None
    _require(type(value) is dict)
    return value


def _text(value, limit):
    _require(type(value) is str and 0 < len(value) <= limit and value == value.strip()
             and value.isprintable() and len(value.encode('utf-8')) <= limit)
    return value


def _validate(sid, token, rows):
    _text(sid, 120)
    _require(is_safe_session_id(sid) and re.fullmatch(r'[A-Za-z0-9_-]+', sid))
    _text(token, 256)
    _require(type(rows) is list and 1 <= len(rows) <= 20)
    found = {}
    for row in rows:
        _require(type(row) is dict and row.keys() == _FIELDS)
        _require(type(row['schema_version']) is int and row['schema_version'] == 1)
        _require(row['session_id'] == sid and row['operation_token'] == token)
        _require(type(row['size']) is int and 0 <= row['size'] <= _FILE_LIMIT)
        name = _text(row['filename'], 255)
        _require(name not in ('.', '..') and not any(c in name for c in '/\\:'))
        _text(row['mime'], 255)
        digest = _text(row['sha256'], 64)
        _require(re.fullmatch('[0-9a-f]{64}', digest) and digest == row['attachment_id'])
        _require(digest not in found)
        found[digest] = row
    return found


def _multipart(media, data):
    # Closed four-part wire grammar. Legacy parse_multipart collapses duplicate
    # keys and accepts malformed fields, so never project through that parser.
    match = re.fullmatch(r'multipart/form-data; boundary=([A-Za-z0-9_-]{16,70})', media)
    _require(match)
    marker = b'--' + match[1].encode('ascii')
    parts = data.split(marker, 6)
    _require(len(parts) == 6 and not parts[0] and parts[-1] == b'--\r\n')
    values = []
    for key, part in zip(('session_id', 'operation_token', 'envelope', 'file'), parts[1:-1]):
        prefix = f'\r\nContent-Disposition: form-data; name="{key}"'
        if key == 'file':
            prefix += '; filename="attachment"\r\nContent-Type: application/octet-stream'
        header = (prefix + '\r\n\r\n').encode('ascii')
        _require(part.startswith(header) and part.endswith(b'\r\n') and len(part) >= len(header) + 2)
        _require(key == 'file' or len(part) <= 6144)
        values.append(part[len(header):-2])
    sid, token, envelope, content = values
    _require(len(content) <= _FILE_LIMIT and len(data) - len(content) <= 8192)
    try:
        return sid.decode('utf-8'), token.decode('utf-8'), [_json(envelope)], content
    except UnicodeError:
        raise Denied() from None


def _request(handler, path):
    _require(handler.command == 'POST' and handler.path == path and path in (_PREFLIGHT, _UPLOAD))
    _require('Transfer-Encoding' not in handler.headers and 'Content-Encoding' not in handler.headers)
    media = _single(handler, 'Content-Type')
    length = _single(handler, 'Content-Length')
    _require(re.fullmatch('[1-9][0-9]{0,7}', length))
    limit = _META_LIMIT if path == _PREFLIGHT else _FILE_LIMIT + 8192
    _require(int(length) <= min(limit, MAX_UPLOAD_BYTES), 413)
    data = handler.rfile.read(int(length))
    _require(len(data) == int(length))
    if path == _UPLOAD:
        return _multipart(media, data)
    _require(media in ('application/json', 'application/json; charset=utf-8'))
    obj = _json(data)
    _require(obj.keys() == {'session_id', 'operation_token', 'attachments'})
    return obj['session_id'], obj['operation_token'], obj['attachments'], None


def _storage():
    # Do not use the pathname-only compatibility branch of the workspace API.
    _require(workspace._DIR_FD_OK and workspace._O_NOFOLLOW and workspace._O_DIRECTORY
             and getattr(os, 'O_NONBLOCK', 0) and getattr(os, 'O_NOFOLLOW', 0)
             and not os.getenv('HERMES_WEBUI_ATTACHMENT_DIR') and _FILE_LIMIT > 0, 503)
    _require(STATE_DIR.is_dir() and STATE_DIR.resolve(strict=True) == STATE_DIR, 503)


def _destination(sid, token, digest):
    # Never let a filename, path, receipt or an override select the destination.
    key = json.dumps([sid, token, digest], separators=(',', ':')).encode('ascii')
    ref = 'a1-' + hashlib.sha256(key).hexdigest()
    inbox = STATE_DIR / 'attachments' / sid
    for directory in (inbox.parent, inbox):
        try:
            _require(stat.S_ISDIR(directory.lstat().st_mode), 409)
        except FileNotFoundError:
            break
    dest = inbox / ref
    _require(dest.resolve() == dest and not os.path.lexists(dest), 409)
    return dest


def _admit(operation, owner, rows, uploading):
    # Bounded one-shot membership. No cookie, attachment bytes or persistent
    # client-provided receipt is retained. Exclusive creation also fences restarts.
    with _lock:
        now = time.monotonic()
        for key in [k for k, entry in _pending.items() if entry[0] <= now]:
            del _pending[key]
        entry = _pending.get(operation)
        if not uploading:
            _require(entry is None, 409)
            _require(len(_pending) < 128, 503)
            _pending[operation] = now + 300, owner, rows.copy()
            return
        digest, row = next(iter(rows.items()))
        _require(entry and entry[1] == owner and entry[2].get(digest) == row, 409)
        del entry[2][digest]


def _persist(fd, dest, content, row):
    # Hold the writer through readback so a replacement cannot reuse its inode.
    with os.fdopen(fd, 'wb') as writer:
        if writer.write(content) != len(content):
            raise OSError('short write')
        writer.flush()
        os.fsync(writer.fileno())
        original = os.fstat(writer.fileno())
        if not stat.S_ISREG(original.st_mode) or original.st_nlink != 1:
            raise OSError('invalid file')
        saved = hashlib.sha256()
        size = 0
        # The pinned helper opens leaves in blocking mode. Anchor the parent
        # with it, then open the leaf nonblocking in case it became a FIFO.
        with ExitStack() as handles:
            parent = workspace.open_anchored_fd(STATE_DIR, dest.parent, want_dir=True)
            handles.callback(os.close, parent)
            # _storage requires both platform flags; never substitute zero.
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW') | getattr(os, 'O_NONBLOCK')
            leaf = os.open(dest.name, flags, dir_fd=parent)
            handles.callback(os.close, leaf)
            reopened = os.fstat(leaf)
            if not stat.S_ISREG(reopened.st_mode) or not os.path.samestat(original, reopened):
                raise OSError('replaced')
            reader = handles.enter_context(os.fdopen(leaf, 'rb', closefd=False))
            while chunk := reader.read(65536):
                size += len(chunk)
                if size > row['size']:
                    raise OSError('unexpected size')
                saved.update(chunk)
        current = dest.lstat()
        if (not os.path.samestat(original, current) or current.st_nlink != 1
                or dest.resolve(strict=True) != dest or original.st_mtime_ns != current.st_mtime_ns
                or size != current.st_size or size != row['size'] or saved.hexdigest() != row['sha256']):
            raise OSError('unverified attachment')
    return size, saved.hexdigest()


def _dispatch(handler, path):
    principal = _principal(handler)
    _storage()
    sid, token, rows, content = _request(handler, path)
    by_digest = _validate(sid, token, rows)
    if content is not None:
        _require(len(content) == rows[0]['size'] and hashlib.sha256(content).hexdigest() == rows[0]['sha256'])
    owner = _owner(handler, sid)
    _require(owner[0] == principal, 403)
    for digest in by_digest:
        dest = _destination(sid, token, digest)
    _admit((sid, token), owner, by_digest, content is not None)
    scope = {'session_id': sid, 'operation_token': token}
    if content is None:
        return 200, dict(scope, status='supported', attachments=rows)
    # Shared parents require serialized anchored creation. Recheck the exact
    # admission owner after waiting, while denial is still free of file effects.
    with _create_lock:
        _require(_owner(handler, sid) == owner, 403)
        try:
            fd = workspace.open_anchored_create_fd(STATE_DIR, dest)
        except Exception:
            return 500, {'status': 'uncertain'}
    try:
        size, digest = _persist(fd, dest, content, rows[0])
        if _owner(handler, sid) != owner:
            raise Denied()
    except Exception:
        # Once creation may have occurred, neither retry nor unlink by pathname.
        return 500, {'status': 'uncertain'}
    return 200, dict(scope, status='confirmed', envelope=rows[0], confirmed_size=size,
                     confirmed_sha256=digest, remote_reference=dest.name)


def handle_attachment(handler, path):
    try:
        status, result = _dispatch(handler, path)
    except Denied as error:
        status = error.status
        result = {'status': 'unsupported' if status == 503 else 'rejected'}
    except Exception:
        status, result = 503, {'status': 'unsupported'}
    if status != 200:
        arm_connection_close(handler)
    return j(handler, result, status=status, pretty=False)
