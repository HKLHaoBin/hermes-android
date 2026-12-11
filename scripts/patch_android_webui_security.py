#!/usr/bin/env python3
"""Allow the Android shell to frame the loopback dashboard safely.

The pinned WebUI denies all framing by default. Android uses a sibling loopback
origin for the dashboard, so the server must allow only the privileged shell
origin when the Android runtime explicitly opts in.
"""

from __future__ import annotations

import pathlib
import sys

MARKER = "# HERMES_ANDROID_FRAME_POLICY"
CORS_MARKER = "# HERMES_ANDROID_CORS_POLICY"

OLD = """    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('X-Frame-Options', 'DENY')
    handler.send_header('Referrer-Policy', 'same-origin')
    handler.send_header(_CSP_HEADER_NAME, _build_csp_enforced_policy(extra_connect_src, extra_frame_src, extra_img_src))
    handler.send_header(
        'Permissions-Policy',
        'camera=(), microphone=(self), geolocation=(), clipboard-write=(self)'
    )"""

NEW = """    handler.send_header('X-Content-Type-Options', 'nosniff')
    android_frame = os.environ.get('HERMES_ANDROID_WEBVIEW') == '1'
    if not android_frame:
        handler.send_header('X-Frame-Options', 'DENY')
    handler.send_header('Referrer-Policy', 'same-origin')
    csp = _build_csp_enforced_policy(extra_connect_src, extra_frame_src, extra_img_src)
    if android_frame:
        csp = csp.replace(
            \"frame-ancestors 'none';\",
            \"frame-ancestors http://hermes.localhost:19123;\",
        )
        request_origin = handler.headers.get('Origin', '')
        allowed_origin = os.environ.get('HERMES_WEBUI_ALLOWED_ORIGINS', '').strip()
        if request_origin and request_origin == allowed_origin:
            handler.send_header('Access-Control-Allow-Origin', request_origin)
            handler.send_header('Access-Control-Allow-Credentials', 'true')
            handler.send_header('Vary', 'Origin')
    handler.send_header(_CSP_HEADER_NAME, csp)
    handler.send_header(
        'Permissions-Policy',
        'camera=(), microphone=(self), geolocation=(), clipboard-write=(self)'
    )
    # HERMES_ANDROID_FRAME_POLICY"""

CORS_OLD = '    handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")'
CORS_NEW = '''    if os.environ.get("HERMES_ANDROID_WEBVIEW") == "1":
        handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Hermes-Session-Token, X-Hermes-CSRF-Token")
        handler.send_header("Access-Control-Allow-Credentials", "true")
    else:
        handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
    # HERMES_ANDROID_CORS_POLICY'''


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: patch_android_webui_security.py <staged-webui-root>", file=sys.stderr)
        return 2
    root = pathlib.Path(sys.argv[1]).resolve()
    path = root / "api" / "helpers.py"
    routes = root / "api" / "routes.py"
    if not path.is_file() or not routes.is_file():
        print(f"WebUI security sources not found under {root}", file=sys.stderr)
        return 1

    text = path.read_text(encoding="utf-8")
    if MARKER not in text:
        if OLD not in text:
            print("security header block did not match the pinned WebUI", file=sys.stderr)
            return 1
        path.write_text(text.replace(OLD, NEW, 1), encoding="utf-8")
    verify = path.read_text(encoding="utf-8")
    required = [MARKER, "HERMES_ANDROID_WEBVIEW", "X-Frame-Options", "hermes.localhost:19123", "Access-Control-Allow-Origin"]
    missing = [needle for needle in required if needle not in verify]
    if missing:
        print(f"frame patch verification failed; missing: {missing}", file=sys.stderr)
        return 1

    route_text = routes.read_text(encoding="utf-8")
    if CORS_MARKER not in route_text:
        if CORS_OLD not in route_text:
            print("CORS preflight header block did not match the pinned WebUI", file=sys.stderr)
            return 1
        routes.write_text(route_text.replace(CORS_OLD, CORS_NEW, 1), encoding="utf-8")
    verify_routes = routes.read_text(encoding="utf-8")
    required_routes = [CORS_MARKER, "X-Hermes-Session-Token", "Access-Control-Allow-Credentials"]
    missing_routes = [needle for needle in required_routes if needle not in verify_routes]
    if missing_routes:
        print(f"CORS patch verification failed; missing: {missing_routes}", file=sys.stderr)
        return 1
    print(f"patched {path} and {routes}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
