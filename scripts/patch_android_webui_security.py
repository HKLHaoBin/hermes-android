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
DRAFT_MARKER = "# HERMES_ANDROID_DRAFT_OPERATION_TOKEN"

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

DRAFT_PROJECTION_ANCHOR = '    token = write.get("goal_continuation_id")\n'
DRAFT_PROJECTION_INSERT = '''    operation_token = write.get("operation_token")
    _stored_text = (current_draft or {}).get("text")
'''
DRAFT_PROJECTION_TAIL = '''    if operation_token is not None:
        if operation_token:
            next_draft["operation_token"] = operation_token
        else:
            next_draft.pop("operation_token", None)
    elif (
        "operation_token" in next_draft
        and text is not None
        and text != _stored_text
    ):
        # An operation token is bound to the exact draft text. A normal
        # autosave that edits the text must not leave the old admission key
        # attached to the new message.
        next_draft.pop("operation_token", None)
    return next_draft


# HERMES_ANDROID_DRAFT_OPERATION_TOKEN
'''
DRAFT_ROUTE_ANCHOR = '''        # Stage-326 hardening (per Opus advisor): size + type validation on
'''
DRAFT_ROUTE_INSERT = '''        operation_token = body.get("operation_token")
        if operation_token is not None and not isinstance(operation_token, str):
            operation_token = None
        if isinstance(operation_token, str):
            operation_token = operation_token.strip()
            if len(operation_token) > 256:
                operation_token = None

'''
DRAFT_CAS_ANCHOR = '        if_files = body.get("if_files")\n'
DRAFT_CAS_INSERT = '        if_operation_token = body.get("if_operation_token")\n'
DRAFT_CAS_CHECK_OLD = '''                    or (isinstance(if_files, list) and list(current_draft.get("files") or []) != if_files)
                ):'''
DRAFT_CAS_CHECK_NEW = '''                    or (isinstance(if_files, list) and list(current_draft.get("files") or []) != if_files)
                    or (
                        isinstance(if_operation_token, str)
                        and str(current_draft.get("operation_token") or "") != if_operation_token
                    )
                ):'''
DRAFT_WRITE_OLD = '''                next_draft = _project_session_draft_write(
                    {"text": text, "files": files, "goal_continuation_id": goal_continuation_id},
                    current_draft,
                )'''
DRAFT_WRITE_NEW = '''                next_draft = _project_session_draft_write(
                    {
                        "text": text,
                        "files": files,
                        "goal_continuation_id": goal_continuation_id,
                        "operation_token": operation_token,
                    },
                    current_draft,
                )'''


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

    if DRAFT_MARKER not in verify_routes:
        if DRAFT_PROJECTION_ANCHOR not in verify_routes:
            print("draft projection anchor did not match the pinned WebUI", file=sys.stderr)
            return 1
        patched_routes = verify_routes.replace(
            DRAFT_PROJECTION_ANCHOR,
            DRAFT_PROJECTION_ANCHOR + DRAFT_PROJECTION_INSERT,
            1,
        )
        old_tail = "    return next_draft\n\n\ndef _session_is_subagent_view_only"
        if old_tail not in patched_routes:
            print("draft projection tail did not match the pinned WebUI", file=sys.stderr)
            return 1
        patched_routes = patched_routes.replace(
            old_tail,
            DRAFT_PROJECTION_TAIL + "def _session_is_subagent_view_only",
            1,
        )
        if DRAFT_ROUTE_ANCHOR not in patched_routes:
            print("draft route anchor did not match the pinned WebUI", file=sys.stderr)
            return 1
        patched_routes = patched_routes.replace(
            DRAFT_ROUTE_ANCHOR,
            DRAFT_ROUTE_INSERT + DRAFT_ROUTE_ANCHOR,
            1,
        )
        if DRAFT_CAS_ANCHOR not in patched_routes:
            print("draft CAS anchor did not match the pinned WebUI", file=sys.stderr)
            return 1
        patched_routes = patched_routes.replace(
            DRAFT_CAS_ANCHOR,
            DRAFT_CAS_ANCHOR + DRAFT_CAS_INSERT,
            1,
        )
        if DRAFT_CAS_CHECK_OLD not in patched_routes:
            print("draft CAS comparison did not match the pinned WebUI", file=sys.stderr)
            return 1
        patched_routes = patched_routes.replace(DRAFT_CAS_CHECK_OLD, DRAFT_CAS_CHECK_NEW, 1)
        if DRAFT_WRITE_OLD not in patched_routes:
            print("draft write call did not match the pinned WebUI", file=sys.stderr)
            return 1
        patched_routes = patched_routes.replace(DRAFT_WRITE_OLD, DRAFT_WRITE_NEW, 1)
        routes.write_text(patched_routes, encoding="utf-8")
    verify_routes = routes.read_text(encoding="utf-8")
    required_draft = [
        DRAFT_MARKER,
        'operation_token = body.get("operation_token")',
        '"operation_token": operation_token',
        '"operation_token" in next_draft',
        'if_operation_token = body.get("if_operation_token")',
        'current_draft.get("operation_token")',
    ]
    missing_draft = [needle for needle in required_draft if needle not in verify_routes]
    if missing_draft:
        print(f"draft patch verification failed; missing: {missing_draft}", file=sys.stderr)
        return 1
    print(f"patched {path} and {routes}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
