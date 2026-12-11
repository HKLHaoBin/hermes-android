"""Static contract checks for the production WebUI/WebView security boundary.

These checks inspect the pinned WebUI inputs and the Android shell adapter. They
never start the Android runtime, compile Kotlin, or claim browser/device
acceptance.
"""
from __future__ import annotations

import ast
import hashlib
import hmac
import http.cookies
import io
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from android_gateway_bridge import install

ROOT = Path(__file__).resolve().parents[1]
JAVA = ROOT / "android/app/src/main/java/io/github/hermesandroid"
ASSETS = ROOT / "android/app/src/main/assets/ui"
PINNED_WEBUI = Path(os.environ.get("HERMES_WEBUI_SOURCE", ROOT / "build/pr15-static-inputs/webui"))
PINNED_HASHES = {
    "server.py": "269826239116c7fbadd934ec61766430d5a1b01897232d2e6e77a6fcd84b0ac3",
    "api/auth.py": "e2dfd8fbf0ff42ee7dc36219a1216499e5880f14c12f8ef0263f7b43d3e639c5",
    "api/helpers.py": "3ebc5603e32b523323596617f887d2ca66a141a22411f2d34e5b40ac5309087d",
    "api/routes.py": "69f7d33fe9427812eb663d83428d2b4a588817f54afb47e563b78ce062c9119c",
    "api/run_journal.py": "80a1da9e222dbf61acaf9fdee72408a8826fcdcc7a27a24ee33f2002d74af14b",
    "static/i18n.js": "3be5f5ba25002177c33996492dfc33229f64a4da41b00dd31b7a45ea594055dc",
}
ACTIVITY = (JAVA / "MainActivity.kt").read_text(encoding="utf-8")
ASSET_SERVER = (JAVA / "AssetServer.kt").read_text(encoding="utf-8")
BRIDGE = (ROOT / "scripts/android_gateway_bridge.py").read_text(encoding="utf-8")
ANDROID_WEBUI = (ROOT / "scripts/android_webui.py").read_text(encoding="utf-8")
SECURITY_PATCH = (ROOT / "scripts/patch_android_webui_security.py").read_text(encoding="utf-8")
UI = (ASSETS / "app.js").read_text(encoding="utf-8")
INDEX = (ASSETS / "index.html").read_text(encoding="utf-8")
CONSOLE_I18N = (ASSETS / "console-i18n.js").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github/workflows/build-apk.yml").read_text(encoding="utf-8")
BUILD = (ROOT / "android/app/build.gradle.kts").read_text(encoding="utf-8")
MOCK_GATEWAY = (ROOT / "tools/mock_gateway.py").read_text(encoding="utf-8")


def load_definitions(path, names, namespace, constant_prefixes=()):
    """Run only named pinned functions/constants, never application startup."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    selected = []
    found = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            selected.append(node)
            found.add(node.name)
        elif isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and (target.id in names or target.id.startswith(constant_prefixes))
            for target in node.targets
        ):
            selected.append(node)
            found.update(target.id for target in node.targets if isinstance(target, ast.Name))
    missing = set(names) - found
    if missing:
        raise AssertionError(f"missing pinned definitions: {sorted(missing)}")
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


class Headers:
    def __init__(self, **headers):
        self.headers = headers
        self.output = {}
        self.status = None
        self.wfile = io.BytesIO()
        self.close_connection = False
        self.path = ""

    def send_header(self, name, value):
        self.output[name] = value

    def send_response(self, status):
        self.status = status

    def end_headers(self):
        pass


def pinned_auth():
    # Isolate persistence/key provisioning; cookie signing, verification,
    # expiry, CSRF and the actual /api/* authentication guard stay production.
    key = secrets.token_bytes(32)
    ns = {"os": os, "re": re, "hmac": hmac, "hashlib": hashlib,
          "secrets": secrets, "time": time, "http": http,
          "logger": logging.getLogger(__name__), "_sessions": {},
          "_SESSIONS_LOCK": threading.RLock(), "_signing_key": lambda: key,
          "_save_sessions": lambda sessions: None, "_resolve_session_ttl": lambda: 3600,
          "is_auth_enabled": lambda: True, "is_trusted_auth_enabled": lambda: False,
          "request_declares_body": lambda handler: False}
    return load_definitions(PINNED_WEBUI / "api/auth.py", {
        "COOKIE_NAME", "CSRF_HEADER_NAME", "PUBLIC_PATHS", "_COOKIE_NAME_RE", "_resolve_cookie_name",
        "_session_expiry", "create_session", "verify_session", "_prune_expired_sessions",
        "_session_token_from_cookie_value", "read_cookie", "parse_cookie", "get_session_info",
        "ensure_trusted_auth_session", "_remember_trusted_auth_session",
        "trusted_session_allows_active_profile", "_request_profile_matches_bound",
        "csrf_token_for_session", "verify_csrf_token", "check_auth", "check_auth_or_close",
        "reset_trusted_auth_request_state",
    }, ns)


def pinned_routes(path=PINNED_WEBUI / "api/routes.py"):
    ns = {"os": os, "_re": re, "_CSRF_FAILURE_ATTR": "_hermes_csrf_failure_reason",
          "arm_connection_close_if_body_pending": lambda handler: None}
    return load_definitions(path, {
        "_normalize_host_port", "_ports_match", "_allowed_public_origins",
        "_is_browser_unsafe_request", "_check_same_origin_browser_request",
        "_clear_csrf_failure_reason", "_set_csrf_failure_reason", "_check_csrf",
        "apply_cors_preflight_headers",
    }, ns)


class AndroidWebUISecurityContractTests(unittest.TestCase):
    def test_inputs_are_the_exact_workflow_pinned_public_webui(self):
        for name, digest in PINNED_HASHES.items():
            with self.subTest(name=name):
                self.assertEqual(hashlib.sha256((PINNED_WEBUI / name).read_bytes()).hexdigest(), digest)
        server = (PINNED_WEBUI / "server.py").read_text(encoding="utf-8")
        self.assertNotIn('"/api/ws"', server)
        self.assertIn("from api.auth import check_auth_or_close", server)

    def test_job_outcome_mapping_matches_the_pinned_authoritative_journal(self):
        journal = load_definitions(PINNED_WEBUI / "api/run_journal.py", {"_terminal_state_for_event"}, {})
        routes = load_definitions(PINNED_WEBUI / "api/routes.py", {"_run_journal_status_payload"}, {})
        coordinator = (JAVA / "AgentJobCoordinator.kt").read_text(encoding="utf-8")
        start = coordinator.index("private fun terminalOutcome(")
        end = coordinator.index("private fun isGenerationActive(", start)
        mapping = dict(re.findall(r'"([a-z_-]+)"\s*-> JobState\.([A-Z]+)', coordinator[start:end]))
        for event, body, expected in (
            ("done", {}, "SUCCEEDED"), ("stream_end", {}, "SUCCEEDED"),
            ("cancel", {}, "CANCELLED"), ("apperror", {"type": "cancelled"}, "CANCELLED"),
            ("error", {"type": "provider_error"}, "FAILED"),
            ("apperror", {"type": "interrupted"}, "FAILED"),
            ("done", {"terminal_state": "tool_limit_reached"}, "FAILED"),
        ):
            with self.subTest(event=event, body=body):
                state = journal["_terminal_state_for_event"](event, body)
                payload = routes["_run_journal_status_payload"]({"session_id": "sid", "run_id": "stream",
                    "terminal": True, "terminal_state": state}, active=False)
                self.assertEqual(mapping[payload["terminal_state"]], expected)
                self.assertEqual((payload["session_id"], payload["run_id"]), ("sid", "stream"))
        lost = routes["_run_journal_status_payload"]({"terminal": False}, active=False)
        self.assertEqual(lost["terminal_state"], "lost-worker-bookkeeping")
        self.assertNotIn(lost["terminal_state"], mapping)

    def test_real_pinned_auth_guard_and_csrf_reject_forged_expired_and_missing_cookies(self):
        auth = pinned_auth()
        cookie = auth["create_session"]()
        self.assertTrue(auth["verify_session"](cookie))
        self.assertTrue(auth["check_auth_or_close"](Headers(Cookie="hermes_session=" + cookie), urlsplit("/api/ws")))
        csrf = auth["csrf_token_for_session"](cookie)
        self.assertTrue(auth["verify_csrf_token"](cookie, csrf))
        self.assertFalse(auth["verify_csrf_token"](cookie, "invalid-fixture"))
        for value in ("", "invalid-fixture", cookie[:-1] + ("a" if cookie[-1] != "a" else "b")):
            handler = Headers(Cookie="hermes_session=" + value)
            self.assertFalse(auth["check_auth_or_close"](handler, urlsplit("/api/ws")))
            self.assertEqual(handler.status, 401)
        auth["_sessions"][cookie.rsplit(".", 1)[0]] = time.time() - 1
        self.assertFalse(auth["verify_session"](cookie))

    def test_real_pinned_cors_and_csrf_require_allowlisted_origin_plus_session_token(self):
        auth = pinned_auth()
        routes = pinned_routes()
        cookie = auth["create_session"]()
        csrf = auth["csrf_token_for_session"](cookie)
        module = types.ModuleType("api.auth")
        for name in ("CSRF_HEADER_NAME", "is_auth_enabled", "parse_cookie", "verify_csrf_token"):
            setattr(module, name, auth[name])
        parent = types.ModuleType("api")
        setattr(parent, "auth", module)
        with patch.dict(os.environ, {"HERMES_WEBUI_ALLOWED_ORIGINS": "http://hermes.localhost:19123"}), \
                patch.dict(sys.modules, {"api": parent, "api.auth": module}):
            for origin, token, allowed in (
                ("http://hermes.localhost:19123", csrf, True),
                ("http://other.invalid", csrf, False),
                ("http://hermes.localhost:19123", "", False),
                ("http://hermes.localhost:19123", "invalid-fixture", False),
            ):
                handler = Headers(Origin=origin, Host="127.0.0.1:9123", Cookie="hermes_session=" + cookie,
                                  **{"X-Hermes-CSRF-Token": token})
                self.assertEqual(routes["_check_csrf"](handler), allowed)
                routes["apply_cors_preflight_headers"](handler)
                self.assertEqual("Access-Control-Allow-Origin" in handler.output, origin != "http://other.invalid")

    def test_upgrade_cannot_reuse_authenticated_request_cache_with_an_invalid_cookie(self):
        class Handler(Headers):
            def do_GET(self):
                raise AssertionError("upgrade must use the adapter")

        auth = pinned_auth()
        cookie = auth["create_session"]()
        handler = Handler(Cookie="hermes_session=" + cookie, Origin="http://hermes.localhost:19123", Upgrade="websocket")
        self.assertTrue(auth["check_auth_or_close"](handler, urlsplit("/api/session")))
        self.assertTrue(hasattr(handler, "_trusted_auth_session_reconciled"))
        handler.headers["Cookie"] = "hermes_session=invalid-fixture"
        handler.path = "/api/ws"


        module = types.SimpleNamespace(Handler=Handler,
            check_auth_or_close=auth["check_auth_or_close"],
            reset_trusted_auth_request_state=auth["reset_trusted_auth_request_state"])
        install(module)
        with patch("android_gateway_bridge._GatewayBridge") as bridge:
            handler.do_GET()
            bridge.assert_not_called()
        self.assertEqual(handler.status, 401)

    def test_android_launcher_requires_loopback_auth_and_installs_the_real_adapter(self):
        self.assertIn("self.server_address[0] != '127.0.0.1'", ANDROID_WEBUI)
        self.assertIn("not is_auth_enabled()", ANDROID_WEBUI)
        self.assertIn("install_gateway_bridge(server)", ANDROID_WEBUI)
        self.assertIn("create_session()", ANDROID_WEBUI)
        self.assertIn("_auth_cookie_header", ANDROID_WEBUI)

    def test_ws_adapter_rejects_cross_origin_and_unauthenticated_clients(self):
        self.assertIn("parsed.path == \"/api/ws\"", BRIDGE)
        self.assertIn('handler.headers.get("Origin", "") != _SHELL_ORIGIN', BRIDGE)
        self.assertIn("_write_response(handler, 403, \"invalid websocket origin\")", BRIDGE)
        self.assertIn('auth_check = getattr(server_module, "check_auth_or_close", None)', BRIDGE)
        self.assertIn("auth_check(handler, parsed)", BRIDGE)

    def test_android_bridge_and_ui_relay_persistent_session_events(self):
        self.assertIn("/api/session/stream", BRIDGE)
        self.assertIn("_dispatch_session_sse", BRIDGE)
        for event_name in ("server_turn_started", "session-updated", "bg_task_complete"):
            self.assertIn(event_name, BRIDGE)
            self.assertIn("case '" + event_name + "'", UI)
        self.assertIn("known_count", BRIDGE)
        self.assertIn("messageCount", UI)
        self.assertIn('if not handler.headers.get("Cookie", "")', BRIDGE)
        self.assertIn("_write_response(handler, 401,", BRIDGE)
        self.assertNotIn("Access-Control-Allow-Origin: *", SECURITY_PATCH)

    def test_shell_metadata_is_referer_bound_and_profile_fail_closed(self):
        self.assertIn('uri.host == SHELL_HOST', ASSET_SERVER)
        self.assertIn('uri.port == port', ASSET_SERVER)
        self.assertIn('referer.host == SHELL_HOST', ASSET_SERVER)
        self.assertIn('referer.port == SHELL_PORT', ASSET_SERVER)
        self.assertGreaterEqual(ASSET_SERVER.count("if (!shellReferer(requestHeaders))"), 2)
        self.assertIn('if (profile != AgentJobCoordinator.AGENT_PROFILE) forbidden()', ASSET_SERVER)
        self.assertIn("Content-Security-Policy", ASSET_SERVER)
        self.assertIn("frame-ancestors 'none'", ASSET_SERVER)

    def test_webview_bridge_navigation_and_iframe_boundaries_are_explicit(self):
        self.assertIn('implementation("androidx.webkit:webkit:1.12.1")', BUILD)
        self.assertIn("WebViewCompat.addWebMessageListener", ACTIVITY)
        self.assertIn("setOf(\"http://${AssetServer.SHELL_HOST}:$port\")", ACTIVITY)
        self.assertIn("!isMainFrame", ACTIVITY)
        self.assertIn("sourceOrigin.toString()", ACTIVITY)
        self.assertIn("!request.isForMainFrame && isShellOrigin(url)", ACTIVITY)
        self.assertIn("!request.isForMainFrame && isShellOrigin(request.url)", ACTIVITY)
        self.assertIn("if (request.isForMainFrame && !isTrustedShellUrl(url.toString()))", ACTIVITY)
        self.assertIn("AssetServer.handle(this@MainActivity, request.url, loadedShellPort, request.requestHeaders)", ACTIVITY)
        self.assertNotIn("addJavascriptInterface", ACTIVITY)

    def test_dashboard_transport_projection_and_recovery_use_the_pinned_contract(self):
        self.assertIn("/api/ws", UI)
        self.assertIn("session_id", UI)
        self.assertIn("stream_id", UI)
        self.assertIn("session.resume", UI)
        self.assertIn("session.recovery", UI)
        self.assertIn("X-Hermes-Session-Token", UI)
        self.assertIn("X-Hermes-CSRF-Token", UI)
        self.assertNotIn("/api/ws?token=", UI)
        self.assertIn("python3 scripts/test_android_gateway_bridge.py", WORKFLOW)
        self.assertIn("node --test scripts/test_android_shell_transport.js", WORKFLOW)

    def test_mock_gateway_uses_the_same_cookie_origin_handshake_as_the_adapter(self):
        self.assertIn('headers.get("origin", "")', MOCK_GATEWAY)
        self.assertIn('headers.get("cookie", "")', MOCK_GATEWAY)
        self.assertIn('SHELL_ORIGIN = "http://hermes.localhost:19123"', MOCK_GATEWAY)
        self.assertNotIn("MOCK_SHELL_ORIGIN", MOCK_GATEWAY)
        self.assertIn("hermes_session=", MOCK_GATEWAY)
        self.assertIn('cookie_value(cookie, "hermes_session") == configured_cookie_value', MOCK_GATEWAY)
        self.assertNotIn("/api/ws?token=", MOCK_GATEWAY)
        self.assertNotIn('f"http://127.0.0.1:{PORT}"', MOCK_GATEWAY)

    def test_session_event_recovery_and_prompt_retry_contracts_are_explicit(self):
        self.assertIn("_gateway_inflight", UI)
        self.assertIn("_gateway_recovery", UI)
        self.assertIn("重新检查原提交", UI)
        self.assertIn("delivery_uncertain === true", UI)
        self.assertIn("addPromptRecoveryControl(req, card)", UI)
        self.assertIn("_gateway_inflight: true", UI)
        self.assertIn("queueUncertainSubmission", UI)
        self.assertIn("operation_token", UI)
        self.assertIn("item.delivery_uncertain !== true", UI)
        self.assertIn("goal_continuation_id: p.continuation_id || p.goal_continuation_id || ''", UI)
        self.assertIn("unsupported", BRIDGE)
        self.assertIn("vault.unlock_prompt", BRIDGE)
        self.assertIn("session_stream_session_id", BRIDGE)
        self.assertIn("_stop_session_stream", BRIDGE)
        self.assertIn("except socket.timeout:\n                            break", BRIDGE)

    def test_localization_fallback_is_injected_into_the_dashboard_origin(self):
        self.assertIn('assets.open("ui/console-i18n.js")', ACTIVITY)
        self.assertIn("window.installConsoleI18n", ACTIVITY)
        self.assertIn("hermes-dashboard-set-locale", ACTIVITY)
        self.assertIn("'Chat': '对话'", CONSOLE_I18N)
        self.assertIn("'Reconnect': '重新连接'", CONSOLE_I18N)
        self.assertIn("hermes-lang", ACTIVITY)
        self.assertNotIn('<script src="console-i18n.js"></script>', INDEX)
        self.assertIn("new URLSearchParams(location.search).get('bridge')", UI)

    def test_patched_cors_and_frame_headers_are_opt_in_and_origin_exact(self):
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp) / "webui"
            (staged / "api").mkdir(parents=True)
            for name in ("helpers.py", "routes.py"):
                shutil.copyfile(PINNED_WEBUI / "api" / name, staged / "api" / name)
            result = subprocess.run([sys.executable, str(ROOT / "scripts/patch_android_webui_security.py"), str(staged)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            ns = load_definitions(staged / "api/helpers.py", {
                "_security_headers", "_build_csp_enforced_policy", "_csp_connect_src", "_csp_frame_src",
                "_csp_img_src", "_csp_extra_connect_src", "_csp_extra_frame_src", "_csp_extra_img_src",
                "_valid_csp_extra_connect_source", "_valid_csp_extra_frame_source", "_valid_csp_extra_img_source",
            }, {"os": os, "_re": re, "logger": logging.getLogger(__name__)}, constant_prefixes=("_CSP_",))
            routes = pinned_routes(staged / "api/routes.py")
            for enabled in ("0", "1"):
                with patch.dict(os.environ, {
                    "HERMES_ANDROID_WEBVIEW": enabled,
                    "HERMES_WEBUI_ALLOWED_ORIGINS": "http://hermes.localhost:19123",
                    "HERMES_WEBUI_CSP_CONNECT_EXTRA": "", "HERMES_WEBUI_CSP_FRAME_EXTRA": "",
                    "HERMES_WEBUI_CSP_IMG_EXTRA": "",
                }):
                    for origin in ("http://hermes.localhost:19123", "http://other.invalid"):
                        handler = Headers(Origin=origin, Host="127.0.0.1:9123")
                        ns["_security_headers"](handler)
                        allowed = enabled == "1" and origin == "http://hermes.localhost:19123"
                        self.assertEqual("Access-Control-Allow-Origin" in handler.output, allowed)
                        if enabled == "1":
                            self.assertNotIn("X-Frame-Options", handler.output)
                            self.assertIn("frame-ancestors http://hermes.localhost:19123;", handler.output["Content-Security-Policy"])
                        else:
                            self.assertEqual(handler.output["X-Frame-Options"], "DENY")
                            self.assertIn("frame-ancestors 'none';", handler.output["Content-Security-Policy"])
                        preflight = Headers(Origin=origin, Host="127.0.0.1:9123")
                        routes["apply_cors_preflight_headers"](preflight)
                        if origin == "http://other.invalid":
                            self.assertNotIn("Access-Control-Allow-Origin", preflight.output)
                        elif enabled == "1":
                            self.assertEqual(preflight.output["Access-Control-Allow-Credentials"], "true")
                            self.assertIn("X-Hermes-CSRF-Token", preflight.output["Access-Control-Allow-Headers"])
                        else:
                            self.assertNotIn("Access-Control-Allow-Credentials", preflight.output)
                            self.assertEqual(preflight.output["Access-Control-Allow-Headers"], "Content-Type, Authorization")

    def test_android_draft_patch_persists_and_clears_the_exact_operation_token(self):
        tool = ROOT / "scripts/patch_android_webui_security.py"
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp) / "webui"
            shutil.copytree(PINNED_WEBUI, staged)
            result = subprocess.run(
                [sys.executable, os.fspath(tool), os.fspath(staged)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            routes_path = staged / "api/routes.py"
            routes_text = routes_path.read_text(encoding="utf-8")
            self.assertIn('operation_token = body.get("operation_token")', routes_text)
            self.assertIn('"operation_token": operation_token', routes_text)
            self.assertIn('"operation_token"', routes_text[routes_text.index("if parsed.path == \"/api/session/draft\":"):])
            self.assertIn('if_operation_token = body.get("if_operation_token")', routes_text)
            self.assertIn('current_draft.get("operation_token")', routes_text)
            projected = load_definitions(routes_path, {"_project_session_draft_write"}, {})
            project = projected["_project_session_draft_write"]
            first = project({
                "text": "handoff", "files": [], "goal_continuation_id": "", "operation_token": "ui-op-1",
            }, {})
            self.assertEqual(first["operation_token"], "ui-op-1")
            unchanged = project({"text": "handoff", "files": []}, first)
            self.assertEqual(unchanged["operation_token"], "ui-op-1")
            edited = project({"text": "edited", "files": []}, first)
            self.assertNotIn("operation_token", edited)
            cleared = project({
                "text": "", "files": [], "goal_continuation_id": "", "operation_token": "",
            }, first)
            self.assertNotIn("operation_token", cleared)

    def test_security_patch_is_idempotent_and_fails_closed_on_unknown_pinned_source(self):
        tool = ROOT / "scripts/patch_android_webui_security.py"
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp) / "webui"
            shutil.copytree(PINNED_WEBUI, staged)
            first = subprocess.run(
                [sys.executable, os.fspath(tool), os.fspath(staged)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            second = subprocess.run(
                [sys.executable, os.fspath(tool), os.fspath(staged)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            helpers = (staged / "api/helpers.py").read_text(encoding="utf-8")
            routes = (staged / "api/routes.py").read_text(encoding="utf-8")
            self.assertIn("HERMES_ANDROID_FRAME_POLICY", helpers)
            self.assertIn("HERMES_ANDROID_WEBVIEW", helpers)
            self.assertIn("Access-Control-Allow-Origin", helpers)
            self.assertIn("HERMES_ANDROID_CORS_POLICY", routes)
            self.assertIn("X-Hermes-CSRF-Token", routes)

            broken = Path(tmp) / "broken"
            (broken / "api").mkdir(parents=True)
            (broken / "api/helpers.py").write_text("# not the pinned helper\n", encoding="utf-8")
            (broken / "api/routes.py").write_text("# not the pinned routes\n", encoding="utf-8")
            failed = subprocess.run(
                [sys.executable, os.fspath(tool), os.fspath(broken)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("did not match the pinned WebUI", failed.stdout + failed.stderr)


if __name__ == "__main__":
    unittest.main()
