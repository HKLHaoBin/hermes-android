"""Add two Android POST cases to the staged WebUI, never to a checkout."""
import hashlib
from pathlib import Path


# Pristine inputs at 21426ee7ffcd620f5e9d53401ee21c4c6dbb9c9d. Pin the
# enclosing auth and CSRF control flow, not just a replaceable upload line.
_PINS = {
    'server.py': '269826239116c7fbadd934ec61766430d5a1b01897232d2e6e77a6fcd84b0ac3',
    'api/routes.py': '69f7d33fe9427812eb663d83428d2b4a588817f54afb47e563b78ce062c9119c',
}
_ANCHOR = '    if parsed.path == "/api/upload":\n        return handle_upload(handler)\n'
_CASES = '''    if parsed.path in ("/api/android/attachments/preflight", "/api/android/attachments/upload"):
        from api.android_attachment_receipts import handle_attachment
        return handle_attachment(handler, parsed.path)

'''


def stage_receipts(root: Path) -> None:
    if (root / '.git').exists() or (root / 'api').resolve() != root / 'api':
        raise RuntimeError('Expected an isolated Android staging directory')
    for name, digest in _PINS.items():
        source = root / name
        if source.is_symlink() or hashlib.sha256(source.read_bytes()).hexdigest() != digest:
            raise RuntimeError(f'Android attachment dispatch input changed: {name}')
    routes = root / 'api/routes.py'
    text = routes.read_text(encoding='utf-8')
    if text.count(_ANCHOR) != 1:
        raise RuntimeError('Expected one pinned upload dispatch')
    module = Path(__file__).with_name('android_attachment_receipts.py')
    with (root / 'api' / module.name).open('xb') as target:
        target.write(module.read_bytes())
    routes.write_text(text.replace(_ANCHOR, _CASES + _ANCHOR), encoding='utf-8', newline='\n')
