"""Bundle the pinned WebUI's terminal assets and Android runtime paths."""

import base64
import hashlib
import re
import sys
from pathlib import Path
from urllib.request import urlopen

from stage_android_import import stage_import

root = Path(sys.argv[1])
index = root / 'static/index.html'
html = index.read_text(encoding='utf-8')
pattern = re.compile(
    r'(?P<url>https://cdn\.jsdelivr\.net/npm/xterm(?:-addon-fit|-addon-web-links)?@[^"\s]+)'
    r'" integrity="sha384-(?P<hash>[A-Za-z0-9+/=]+)"'
)


def download(url):
    with urlopen(url, timeout=30) as response:
        return response.read(2_000_001)


def vendor(match):
    url = match['url']
    package, path = url.split('/npm/', 1)[1].split('/', 1)
    local = root / 'static/vendor/android-terminal' / package / path
    data = download(url)
    if base64.b64encode(hashlib.sha384(data).digest()).decode() != match['hash']:
        raise SystemExit(f'Unexpected hash for {package}/{path}')
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(data)
    license_path = root / 'static/vendor/android-terminal' / package / 'LICENSE'
    if not license_path.exists():
        license_bytes = download(f'https://cdn.jsdelivr.net/npm/{package}/LICENSE')
        if b'MIT License' not in license_bytes and b'Permission is hereby granted' not in license_bytes:
            raise SystemExit(f'Unexpected license for {package}')
        license_path.write_bytes(license_bytes)
    return f'{local.relative_to(root).as_posix()}" integrity="sha384-{match["hash"]}"'


html, count = pattern.subn(vendor, html)
if count != 4:
    raise SystemExit(f'Expected four pinned terminal assets, got {count}')
anchor_button = '            <button type="button" class="icon-btn has-tooltip" id="btnSavedPrompts"'
if html.count(anchor_button) != 1:
    raise SystemExit('Composer toolbar insertion point changed')
html = html.replace(anchor_button, '''            <button type="button" class="icon-btn has-tooltip" id="androidComposerTerminal" data-tooltip="Terminal" data-i18n-title="terminal_title" data-i18n-aria-label="terminal_title" aria-label="Terminal" onclick="cmdTerminal()">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m4 6 6 6-6 6m9 0h7"/></svg>
            </button>
''' + anchor_button)
index.write_text(html, encoding='utf-8')

terminal = root / 'api/terminal.py'
source = terminal.read_text(encoding='utf-8')
import_anchor = 'import os\n'
if source.count(import_anchor) != 1:
    raise SystemExit('Embedded terminal import contract changed')
source = source.replace(
    import_anchor,
    'import os\nimport threading\n\n_HERMES_ANDROID_TOOLCHAIN_ANCHOR_LOCK = threading.Lock()\n',
    1,
)
openpty_anchor = '        master_fd, slave_fd = os.openpty()\n'
if source.count(openpty_anchor) != 1:
    raise SystemExit('Embedded terminal PTY setup contract changed')
source = source.replace(openpty_anchor, '''        # Reserve fd 3 only when it is free or already the expected filesDir anchor.
        _toolchain_anchor_fd = 3
        _toolchain_anchor_reserved = False
        _toolchain_anchor_owned = False
        _toolchain_anchor_guard = None
        _anchor_root = os.path.dirname(os.environ.get("HERMES_ANDROID_TOOLCHAIN_ROOT", ""))
        if _anchor_root:
            try:
                _expected_anchor = os.stat(_anchor_root)
                _expected_identity = (_expected_anchor.st_dev, _expected_anchor.st_ino)
                try:
                    _actual_anchor = os.fstat(_toolchain_anchor_fd)
                except OSError:
                    _actual_anchor = None
                if _actual_anchor is not None:
                    _actual_identity = (_actual_anchor.st_dev, _actual_anchor.st_ino)
                    if _actual_identity == _expected_identity:
                        _toolchain_anchor_reserved = True
                        _toolchain_anchor_guard = _actual_identity
                else:
                    _reserved_anchor_fd = os.open(os.devnull, os.O_RDONLY)
                    if _reserved_anchor_fd == _toolchain_anchor_fd:
                        _toolchain_anchor_owned = True
                    else:
                        try:
                            os.fstat(_toolchain_anchor_fd)
                        except OSError:
                            os.dup2(_reserved_anchor_fd, _toolchain_anchor_fd)
                            _toolchain_anchor_owned = True
                        finally:
                            os.close(_reserved_anchor_fd)
                    if _toolchain_anchor_owned:
                        _toolchain_anchor_reserved = True
                        _anchor_guard = os.fstat(_toolchain_anchor_fd)
                        _toolchain_anchor_guard = (_anchor_guard.st_dev, _anchor_guard.st_ino)
            except OSError:
                _toolchain_anchor_reserved = False
                _toolchain_anchor_owned = False
                _toolchain_anchor_guard = None
        master_fd, slave_fd = os.openpty()
''')
anchor = '        env = {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS}'
if source.count(anchor) != 1:
    raise SystemExit('Embedded terminal environment contract changed')
source = source.replace(anchor, '        # Build an isolated environment for this child; never mutate the WebUI process.\n'
    '        _base_env = dict(os.environ)\n'
    '        _launch_marker = _base_env.get("HERMES_ANDROID_LAUNCH_ID")\n'
    '        _toolchain_script = _base_env.get("HERMES_ANDROID_TOOLCHAIN_SCRIPT")\n'
    '        _base_toolchain_path = _base_env.get("HERMES_ANDROID_TOOLCHAIN_BASE_PATH", "")\n'
    '        _base_toolchain_ld = _base_env.get("HERMES_ANDROID_TOOLCHAIN_BASE_LD_LIBRARY_PATH", "")\n'
    '        _child_env = dict(_base_env)\n'
    '        if _launch_marker:\n'
    '            _child_env["HERMES_ANDROID_LAUNCH_ID"] = _launch_marker\n'
    '        if _base_toolchain_path:\n'
    '            _child_env["PATH"] = _base_toolchain_path\n'
    '        if "LD_LIBRARY_PATH" in _base_env:\n'
    '            _child_env["LD_LIBRARY_PATH"] = _base_toolchain_ld\n'
    '        _toolchain_anchor_fd = 3\n'
    '        _toolchain_anchor_ready = False\n'
    '        _anchor_root = os.path.dirname(_base_env.get("HERMES_ANDROID_TOOLCHAIN_ROOT", ""))\n'
    '        if _anchor_root and _toolchain_anchor_reserved:\n'
    '            try:\n'
    '                _expected_anchor = os.stat(_anchor_root)\n'
    '                _actual_anchor = os.fstat(_toolchain_anchor_fd)\n'
    '                _expected_identity = (_expected_anchor.st_dev, _expected_anchor.st_ino)\n'
    '                _actual_identity = (_actual_anchor.st_dev, _actual_anchor.st_ino)\n'
    '                if _actual_identity != _expected_identity:\n'
    '                    if not _toolchain_anchor_owned or _toolchain_anchor_guard != _actual_identity:\n'
    '                        raise OSError("toolchain alias fd is occupied by another resource")\n'
    '                    _opened_anchor = os.open(_anchor_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))\n'
    '                    try:\n'
    '                        _current_anchor = os.fstat(_toolchain_anchor_fd)\n'
    '                        _current_identity = (_current_anchor.st_dev, _current_anchor.st_ino)\n'
    '                        if _current_identity != _toolchain_anchor_guard:\n'
    '                            raise OSError("toolchain alias fd was reused before repair")\n'
    '                        if _opened_anchor != _toolchain_anchor_fd:\n'
    '                            os.dup2(_opened_anchor, _toolchain_anchor_fd)\n'
    '                    finally:\n'
    '                        if _opened_anchor != _toolchain_anchor_fd:\n'
    '                            os.close(_opened_anchor)\n'
    '                os.set_inheritable(_toolchain_anchor_fd, True)\n'
    '                _toolchain_anchor_ready = True\n'
    '            except OSError:\n'
    '                _toolchain_anchor_ready = False\n'
    '        if _toolchain_script and os.path.isfile(_toolchain_script):\n'
    '            try:\n'
    '                _runner = _base_env.get("HERMES_PYTHON") or __import__("sys").executable\n'
    '                _result = __import__("subprocess").run([_runner, _toolchain_script, "--catalog", _base_env["HERMES_ANDROID_TOOLCHAIN_CATALOG"], "--root", _base_env["HERMES_ANDROID_TOOLCHAIN_ROOT"], "env"], capture_output=True, text=True, check=False, env=_base_env)\n'
    '                if _result.returncode == 0:\n'
    '                    _tool_env = __import__("json").loads(_result.stdout)\n'
    '                    _paths = _tool_env.get("path", [])\n'
    '                    if isinstance(_paths, list):\n'
    '                        _child_env["PATH"] = ":".join(_paths + ([_base_toolchain_path] if _base_toolchain_path else []))\n'
    '                    if "LD_LIBRARY_PATH" in _base_env:\n'
    '                        _ld = _tool_env.get("ld_library_path", [])\n'
    '                        if isinstance(_ld, list):\n'
    '                            _child_env["LD_LIBRARY_PATH"] = ":".join(_ld + ([_base_toolchain_ld] if _base_toolchain_ld else []))\n'
    '            except (OSError, ValueError, KeyError, TypeError):\n'
    '                pass\n'
    '        # Bundle paths only; do not inherit server passwords or provider keys.\n'
    '        _safe_env_keys = _SAFE_ENV_KEYS | {"HERMES_HOME", "PREFIX", "PATH", "LD_LIBRARY_PATH", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "HERMES_ANDROID_LAUNCH_ID", "HERMES_ANDROID_TOOLCHAIN_ROOT", "HERMES_ANDROID_TOOLCHAIN_CATALOG", "HERMES_ANDROID_TOOLCHAIN_SCRIPT", "HERMES_ANDROID_TOOLCHAIN_ALIAS_FD", "HERMES_ANDROID_TOOLCHAIN_BASE_PATH", "HERMES_ANDROID_TOOLCHAIN_BASE_LD_LIBRARY_PATH"}\n'
    '        env = {k: v for k, v in _child_env.items() if k in _safe_env_keys}\n')
pass_fds_anchor = '                "close_fds": True,\n'
if source.count(pass_fds_anchor) != 1:
    raise SystemExit('Embedded terminal spawn contract changed')
source = source.replace(pass_fds_anchor, pass_fds_anchor + '                "pass_fds": (3,) if _toolchain_anchor_ready else (),\n')
reservation_start = '        # Reserve fd 3 only when it is free or already the expected filesDir anchor.\n'
if source.count(reservation_start) != 1:
    raise SystemExit('Embedded terminal reservation contract changed')
spawn_end = source.find('\n        )\n', source.index(pass_fds_anchor))
if spawn_end < 0:
    raise SystemExit('Embedded terminal spawn boundary changed')
spawn_end += len('\n        )\n')
reservation_body = source[source.index(reservation_start):spawn_end]
source = (
    source[:source.index(reservation_start)]
    + '        with _HERMES_ANDROID_TOOLCHAIN_ANCHOR_LOCK:\n'
    + ''.join('    ' + line if line.strip() else line for line in reservation_body.splitlines(True))
    + source[spawn_end:]
)
terminal.write_text(source, encoding='utf-8')
stage_import(root)
