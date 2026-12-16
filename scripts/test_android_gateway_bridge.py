"""Integration checks for the Android REST/SSE-to-WebSocket adapter."""
from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import socket
import struct
import threading
import types
import unittest
from unittest.mock import Mock, call, patch
from urllib.parse import urlparse

from android_gateway_bridge import (
    BridgeHttpError,
    _GatewayBridge,
    _STREAM_CURSORS,
    _STREAM_CURSOR_LOCK,
    _STREAM_OWNERS,
    _STREAM_EPOCHS,
    _STREAM_OPERATION_LOCKS,
    _admission_matches_session,
    _admission_operation_token,
    _canonical_attachment_envelope,
    _prompt_identity,
    _recovered_owner,
    _session_projection,
    _stream_operation_lock,
    install,
)


class FakeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _write_json(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            body = b'<script>window.__HERMES_CONFIG__={csrfToken:"csrf-test"};</script>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/providers":
            self._write_json(200, {"providers": [{"name": "test"}]})
        elif path == "/api/sessions":
            self._write_json(200, {"sessions": []})
        elif path == "/api/session":
            self._write_json(200, {"session": {
                "session_id": "socket-sid", "active_stream_id": "socket-stream", "messages": [],
            }})
        elif path in {"/api/approval/pending", "/api/clarify/pending"}:
            self._write_json(200, {"pending": []})
        elif path == "/api/chat/stream":
            getattr(self.server, "stream_headers").append(dict(self.headers))
            cursor = self.headers.get("Last-Event-ID")
            body = (b'' if cursor == "socket-stream:1" else b'id: socket-stream:1\nevent: token\ndata: {"text":"one"}\n\n')
            body += b'id: socket-stream:2\nevent: done\ndata: {"text":"one"}\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._write_json(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        body = json.loads(raw or b"{}") if "application/json" in self.headers.get("Content-Type", "") else {}
        if path == "/api/session/new":
            setattr(self.server, "new_session_body", body)
            self._write_json(200, {"session": {"session_id": "sid-1", "messages": [], "model": "test"}})
        elif path == "/api/upload":
            self._write_json(200, {"filename": "a.txt", "path": "a.txt", "mime": "text/plain", "size": 5})
        else:
            self._write_json(404, {"error": "not found", "body": body})

    def log_message(self, format: str, *args):
        pass

    def handle_error(self, request, client_address):
        # The bridge intentionally closes long-lived SSE sockets during WebSocket
        # teardown; the fixture should not turn that expected reset into noise.
        pass


class AndroidGatewayBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def check_auth_or_close(handler, parsed):
            # Deterministic session-store boundary, not a real signed auth cookie.
            if handler.headers.get("Cookie") == "hermes_session=[REDACTED]":
                return True
            handler._write_json(401, {"error": "Authentication required"})
            return False

        module = types.SimpleNamespace(Handler=FakeHandler, check_auth_or_close=check_auth_or_close,
                                       reset_trusted_auth_request_state=lambda handler: None)
        install(module)
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeHandler)
        setattr(cls.server, "stream_headers", [])
        setattr(cls.server, "new_session_body", None)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    @staticmethod
    def _read_exact(sock, n):
        chunks = []
        while sum(map(len, chunks)) < n:
            chunk = sock.recv(n - sum(map(len, chunks)))
            if not chunk:
                raise ConnectionError("closed")
            chunks.append(chunk)
        return b"".join(chunks)

    @classmethod
    def _read_frame(cls, sock):
        first, second = cls._read_exact(sock, 2)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack(">H", cls._read_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack(">Q", cls._read_exact(sock, 8))[0]
        data = cls._read_exact(sock, length)
        return first & 0x0F, data

    @staticmethod
    def _masked_frame(payload, fin=True, opcode=1):
        mask = b"test"
        data = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        length = len(data)
        first = (0x80 if fin else 0) | opcode
        if length < 126:
            header = bytes((first, 0x80 | length))
        else:
            header = bytes((first, 0x80 | 126)) + struct.pack(">H", length)
        return header + mask + data

    def _connect(self):
        sock = socket.create_connection(("127.0.0.1", int(self.server.server_port)), timeout=5)
        key = base64.b64encode(b"android-bridge-test").decode()
        request = (
            f"GET /api/ws HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nOrigin: http://hermes.localhost:19123\r\nCookie: hermes_session=[REDACTED]\r\n\r\n"
        ).encode()
        sock.sendall(request)
        response = b""
        while b"\r\n\r\n" not in response:
            response += sock.recv(1)
        self.assertIn(b"101 Switching Protocols", response)
        opcode, payload = self._read_frame(sock)
        self.assertEqual(opcode, 1)
        self.assertEqual(json.loads(payload)["params"]["type"], "gateway.ready")
        return sock

    def test_install_rejects_a_server_without_its_real_authentication_guard(self):
        class UnguardedHandler:
            def do_GET(self):
                pass

        with self.assertRaisesRegex(RuntimeError, "authentication guard"):
            install(types.SimpleNamespace(Handler=UnguardedHandler))

    def test_socket_upgrade_rejects_missing_invalid_cookie_and_cross_origin(self):
        for origin, cookie, status in (
            ("http://hermes.localhost:19123", None, 401),
            ("http://hermes.localhost:19123", "hermes_session=invalid-fixture", 401),
            ("http://other.invalid", "hermes_session=[REDACTED]", 403),
            (None, "hermes_session=[REDACTED]", 403),
        ):
            with self.subTest(origin=origin, has_cookie=cookie is not None):
                with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=5) as sock:
                    headers = [
                        "GET /api/ws HTTP/1.1", "Host: 127.0.0.1", "Connection: Upgrade",
                        "Upgrade: websocket", "Sec-WebSocket-Version: 13",
                        "Sec-WebSocket-Key: YW5kcm9pZC1nYXRlLXRlc3Q=",
                    ]
                    if origin is not None:
                        headers.append("Origin: " + origin)
                    if cookie is not None:
                        headers.append("Cookie: " + cookie)
                    sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode())
                    response = b""
                    while b"\r\n\r\n" not in response:
                        byte = sock.recv(1)
                        self.assertTrue(byte, "response closed before headers")
                        response += byte
                    self.assertIn(f" {status} ".encode(), response.split(b"\r\n", 1)[0])
                    self.assertNotIn(b"101 Switching Protocols", response)
                    length = next(int(row.split(b":", 1)[1]) for row in response.split(b"\r\n")
                                  if row.lower().startswith(b"content-length:"))
                    self._read_exact(sock, length)
                    sock.shutdown(socket.SHUT_WR)

    def test_ping_and_session_create(self):
        sock = self._connect()
        try:
            for request in (
                {"jsonrpc": "2.0", "id": "p1", "method": "gateway.ping", "params": {}},
                {"jsonrpc": "2.0", "id": "s1", "method": "session.create", "params": {
                    "prev_session_id": "prev-sid", "workspace": "D:/workspace",
                    "workspace_inherited_from_prev_session": True, "profile": "default",
                }},
                {"jsonrpc": "2.0", "id": "u1", "method": "file.attach", "params": {
                    "session_id": "sid-1", "operation_token": "op-upload-1",
                    "name": "a.txt", "data_url": "data:text/plain;base64,SGVsbG8="}},
            ):
                payload = json.dumps(request).encode()
                if request["id"] == "p1":
                    midpoint = len(payload) // 2
                    sock.sendall(self._masked_frame(payload[:midpoint], fin=False, opcode=1))
                    sock.sendall(self._masked_frame(payload[midpoint:], fin=True, opcode=0))
                else:
                    sock.sendall(self._masked_frame(payload))
                while True:
                    opcode, payload = self._read_frame(sock)
                    frame = json.loads(payload)
                    if frame.get("id") == request["id"]:
                        break
                if request["id"] == "u1":
                    self.assertIn("error", frame)
                    self.assertEqual(frame["error"]["data"]["code"], "attachment_capability_unavailable")
                    self.assertFalse(frame["error"]["data"]["delivery_uncertain"])
                else:
                    self.assertNotIn("error", frame)
                if request["id"] == "s1":
                    self.assertEqual(frame["result"]["session_id"], "sid-1")
                    new_session_body = getattr(self.server, "new_session_body", None)
                    assert isinstance(new_session_body, dict)
                    self.assertEqual(new_session_body["prev_session_id"], "prev-sid")
                    self.assertEqual(new_session_body["workspace"], "D:/workspace")
                    self.assertTrue(new_session_body["workspace_inherited_from_prev_session"])

        finally:
            try:
                sock.close()
            except OSError:
                pass
    def test_session_projection_and_draft_save_preserve_continuation_state(self):
        projected = _session_projection({"session": {
            "session_id": "sid-draft",
            "continuation_session_id": "sid-next",
            "composer_draft": {
                "text": "continue the goal",
                "goal_continuation_id": "goal-1",
                "operation_token": "op-draft-1",
            },
        }})
        self.assertEqual(projected["continuation_session_id"], "sid-next")
        hidden = _session_projection({"session": {
            "session_id": "sid-hidden",
            "runtime_journal_snapshot": {"continuation_session_id": "sid-next-hidden"},
        }})
        self.assertEqual(hidden["continuation_session_id"], "sid-next-hidden")
        self.assertEqual(projected["composer_draft"]["text"], "continue the goal")
        self.assertEqual(projected["composer_draft"]["goal_continuation_id"], "goal-1")
        self.assertEqual(projected["composer_draft"]["operation_token"], "op-draft-1")

        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(side_effect=[
            {"operation_token": "op-draft-1"},
            {"session": {"composer_draft": {"operation_token": "op-draft-1"}}},
            {"ok": True},
        ])
        bridge._response = Mock()
        bridge._dispatch({"id": "draft-1", "method": "session.draft.save", "params": {
            "session_id": "sid-draft", "text": "continue the goal",
            "goal_continuation_id": "goal-1", "operation_token": "op-draft-1", "files": [],
        }})
        bridge._request.assert_has_calls([
            call("POST", "/api/session/draft", {
                "session_id": "sid-draft", "text": "continue the goal",
                "goal_continuation_id": "goal-1", "operation_token": "op-draft-1", "files": [],
            }),
            call("GET", "/api/session?session_id=sid-draft&messages=0"),
        ])
        self.assertEqual(bridge._request.call_count, 2)

        bridge._request = Mock(return_value={"ok": True})
        bridge._dispatch({"id": "draft-2", "method": "session.draft.save", "params": {
            "session_id": "sid-draft", "text": "ordinary", "goal_continuation_id": "", "files": [],
        }})
        bridge._request.assert_called_once_with("POST", "/api/session/draft", {
            "session_id": "sid-draft", "text": "ordinary",
            "goal_continuation_id": "", "files": [],
        })

    def test_draft_save_rejects_an_operation_token_the_server_does_not_echo(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(side_effect=[
            {"ok": True},
            {"session": {"composer_draft": {}}},
        ])
        bridge._response = Mock()
        bridge._dispatch({"id": "draft-unconfirmed", "method": "session.draft.save", "params": {
            "session_id": "sid-draft", "text": "handoff", "files": [],
            "goal_continuation_id": "", "operation_token": "op-unconfirmed",
        }})
        error = bridge._response.call_args.kwargs["error"]
        self.assertIsInstance(error, BridgeHttpError)
        self.assertEqual(error.status, 409)
        self.assertTrue(error.data["operation_token_persistence_unconfirmed"])

    def test_draft_clear_compare_and_clear_requires_exact_token_and_readback(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(side_effect=[
            {"session": {"composer_draft": {
                "text": "already admitted", "goal_continuation_id": "goal-1",
                "operation_token": "op-clear-1", "files": [{"name": "a.txt"}],
            }}},
            {"ok": True, "draft": {}},
            {"session": {"composer_draft": {}}},
        ])
        bridge._response = Mock()
        bridge._dispatch({"id": "draft-clear", "method": "session.draft.clear", "params": {
            "session_id": "sid-draft", "operation_token": "op-clear-1",
        }})
        result = bridge._response.call_args.kwargs["result"]
        self.assertTrue(result["cleared"])
        self.assertTrue(result["cleanup_verified"])
        bridge._request.assert_has_calls([
            call("GET", "/api/session?session_id=sid-draft&messages=0"),
            call("POST", "/api/session/draft", {
                "session_id": "sid-draft", "text": "", "files": [],
                "goal_continuation_id": "", "operation_token": "",
                "if_operation_token": "op-clear-1",
                "if_text": "already admitted", "if_files": [{"name": "a.txt"}],
            }),
            call("GET", "/api/session?session_id=sid-draft&messages=0"),
        ])

    def test_draft_clear_refuses_to_delete_a_different_operation_token(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(return_value={"session": {"composer_draft": {
            "text": "newer draft", "operation_token": "op-newer",
        }}})
        bridge._response = Mock()
        bridge._dispatch({"id": "draft-mismatch", "method": "session.draft.clear", "params": {
            "session_id": "sid-draft", "operation_token": "op-old",
        }})
        error = bridge._response.call_args.kwargs["error"]
        self.assertIsInstance(error, BridgeHttpError)
        self.assertEqual(error.status, 409)
        self.assertEqual(error.data["code"], "operation_token_cleanup_mismatch")
        self.assertEqual(bridge._request.call_count, 1)

    def test_admission_token_source_must_be_direct_pending_or_draft(self):
        session = {
            "active_stream_id": "stream-1",
            "session": {"operation_token": "nested-token"},
        }
        token, source = _admission_operation_token(session)
        self.assertIsNone(token)
        self.assertIsNone(source)

    def test_session_prompt_resolution_uses_originating_request_fence(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        with bridge.session_stream_lock:
            bridge.session_stream_session_id = "sid"
            bridge.session_stream_installed_request_id = 2
        self.assertFalse(bridge._fenced_session_event(
            "prompt.resolved", "sid", {"request_id": "old"}, 1,
        ))
        self.assertTrue(bridge._fenced_session_event(
            "prompt.resolved", "sid", {"request_id": "new"}, 2,
        ))
        self.assertEqual([event[2]["request_id"] for event in events], ["new"])

    def test_socket_sse_delivery_and_ack_checkpoint_survive_bridge_takeover(self):
        first = self._connect()
        second = None
        self.addCleanup(_STREAM_CURSORS.pop, "socket-stream", None)
        self.addCleanup(_STREAM_EPOCHS.pop, "socket-stream", None)
        try:
            first.sendall(self._masked_frame(json.dumps({"id": "resume-1", "method": "session.resume", "params": {"session_id": "socket-sid"}}).encode()))
            frames = [json.loads(self._read_frame(first)[1]) for _ in range(3)]
            self.assertEqual(frames[0]["id"], "resume-1")
            token, done = frames[1:]
            self.assertEqual(token["params"]["type"], "message.delta")
            self.assertEqual(done["params"]["type"], "message.complete")
            self.assertNotIn("socket-stream", _STREAM_CURSORS)
            first.sendall(self._masked_frame(json.dumps({"id": "barrier", "method": "gateway.ping"}).encode()))
            while True:
                barrier = json.loads(self._read_frame(first)[1])
                if barrier.get("id") == "barrier":
                    break
            second = self._connect()
            second.sendall(self._masked_frame(json.dumps({"id": "resume-2", "method": "session.resume", "params": {
                "session_id": "socket-sid", "stream_id": "socket-stream", "after_event_id": "socket-stream:1",
            }}).encode()))
            self.assertEqual(json.loads(self._read_frame(second)[1])["id"], "resume-2")
            replay = json.loads(self._read_frame(second)[1])
            self.assertEqual(replay["stream"]["event_id"], "socket-stream:2")
            self.assertNotEqual(replay["stream"]["subscription_id"], token["stream"]["subscription_id"])
            self.assertEqual(getattr(self.server, "stream_headers")[-1].get("Last-Event-ID"), "socket-stream:1")
        finally:
            first.close()
            if second is not None:
                second.close()

    def test_session_stream_rechecks_owner_before_each_buffered_event(self):
        def run_worker(event_name, token, replacement_token=None):
            bridge = _GatewayBridge(types.SimpleNamespace(
                server=types.SimpleNamespace(server_port=19123),
                headers={"Cookie": "hermes_session=[REDACTED]"},
            ))
            events = []

            def emit(event_type, session_id=None, payload=None):
                events.append((event_type, session_id, payload))
                bridge.closed.set()

            bridge._event = emit

            class Response:
                status = 200

                def __init__(self):
                    self.lines = [
                        ("event: " + event_name).encode(),
                        b'data: {"stream_id":"stream-1"}',
                        b"\n",
                    ]

                def readline(self):
                    if not self.lines:
                        return b""
                    line = self.lines.pop(0)
                    if line == b"\n" and replacement_token is not None:
                        with bridge.session_stream_lock:
                            bridge.session_stream_tokens["sid"] = replacement_token
                    return line

            response = Response()

            class Connection:
                sock = None

                def request(self, method, path, headers=None):
                    return None

                def getresponse(self):
                    return response

                def close(self):
                    return None

            with bridge.session_stream_lock:
                bridge.session_stream_tokens["sid"] = token
                bridge.session_stream_session_id = "sid"
            with patch("android_gateway_bridge.http.client.HTTPConnection", return_value=Connection()):
                bridge._session_stream_worker("sid", token)
            return events

        current = run_worker("server_turn_started", "current-token")
        self.assertEqual([event[0] for event in current], ["server_turn_started"])

        replacement = run_worker("stream_end", "replacement-token")
        self.assertEqual([event[0] for event in replacement], ["stream_end"])

        stale = run_worker("server_turn_started", "old-token", "replacement-token")
        self.assertEqual(stale, [], "replaced workers must drop buffered events")

    def test_session_stream_dispatch_rechecks_token_inside_dispatch_gap(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        events = []

        def emit(event_type, session_id=None, payload=None):
            events.append((event_type, session_id, payload))
            bridge.closed.set()

        bridge._event = emit

        class Response:
            status = 200

            def __init__(self):
                self.lines = [
                    b"event: server_turn_started",
                    b'data: {"stream_id":"stream-1"}',
                    b"\n",
                ]

            def readline(self):
                if not self.lines:
                    return b""
                return self.lines.pop(0)

        response = Response()

        class Connection:
            sock = None

            def request(self, method, path, headers=None):
                return None

            def getresponse(self):
                return response

            def close(self):
                return None

        original_dispatch = bridge._dispatch_session_sse

        def replace_after_worker_check(event_name: str, raw: str, session_id: str,
                                       token: str | None = None,
                                       generation: int | None = None,
                                       session_request_id: int | None = None) -> bool:
            with bridge.session_stream_lock:
                bridge.session_stream_tokens["sid"] = "replacement-token"
                bridge.session_stream_owner_generations.pop("sid", None)
            if token is None:
                return original_dispatch(event_name, raw, session_id)
            if generation is None:
                return original_dispatch(event_name, raw, session_id, token)
            return original_dispatch(event_name, raw, session_id, token, generation, session_request_id)

        bridge._dispatch_session_sse = replace_after_worker_check
        with bridge.session_stream_lock:
            bridge.session_stream_tokens["sid"] = "old-token"
            bridge.session_stream_session_id = "sid"
        with patch("android_gateway_bridge.http.client.HTTPConnection", return_value=Connection()):
            bridge._session_stream_worker("sid", "old-token")
        self.assertEqual(events, [], "replacement in the dispatch gap must fence stale UI/recovery")

    def test_concurrent_session_replacements_install_only_the_latest_owner(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        with bridge.session_stream_lock:
            bridge.session_stream_session_id = "previous-session"
            bridge.session_stream_tokens["previous-session"] = "previous-token"
        stop_barrier = threading.Barrier(2)

        def serialized_stop(session_id):
            stop_barrier.wait()
            with bridge.session_stream_lock:
                bridge.session_stream_tokens.pop(session_id, None)
                bridge.session_stream_connections.pop(session_id, None)
                if bridge.session_stream_session_id == session_id:
                    bridge.session_stream_session_id = None

        bridge._stop_session_stream = serialized_stop

        class NoStartThread:
            def __init__(self, *args, **kwargs):
                return None

            def start(self):
                return None

        def replace(session_id):
            bridge._start_session_stream(session_id)

        runners = [
            threading.Thread(target=replace, args=("replacement-a",)),
            threading.Thread(target=replace, args=("replacement-b",)),
        ]
        for runner in runners:
            runner.daemon = True
        with patch("android_gateway_bridge.threading.Thread", NoStartThread):
            for runner in runners:
                runner.start()
            for runner in runners:
                runner.join(timeout=2)
                self.assertFalse(runner.is_alive())

        with bridge.session_stream_lock:
            owners = dict(bridge.session_stream_tokens)
            current = bridge.session_stream_session_id
        self.assertEqual(len(owners), 1, "a concurrent replacement must retire the older token")
        self.assertEqual(set(owners), {current})

    def test_stale_session_worker_finalizer_cannot_clear_replacement_owner(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))

        class NoStartThread:
            def __init__(self, *args, **kwargs):
                return None

            def start(self):
                return None

        with patch("android_gateway_bridge.threading.Thread", NoStartThread):
            bridge._start_session_stream("sid", known_count=1)
            with bridge.session_stream_lock:
                old_token = bridge.session_stream_tokens["sid"]
                old_generation = bridge.session_stream_owner_generations["sid"]
            bridge._start_session_stream("sid", known_count=2)
            with bridge.session_stream_lock:
                replacement_token = bridge.session_stream_tokens["sid"]
                replacement_generation = bridge.session_stream_owner_generations["sid"]

        self.assertNotEqual(old_token, replacement_token)
        self.assertGreater(replacement_generation, old_generation)
        bridge._session_stream_worker("sid", old_token, generation=old_generation)
        with bridge.session_stream_lock:
            self.assertEqual(bridge.session_stream_tokens.get("sid"), replacement_token)
            self.assertEqual(bridge.session_stream_owner_generations.get("sid"), replacement_generation)

    def test_older_session_replacement_response_cannot_override_newer_request(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))

        class NoStartThread:
            def __init__(self, *args, **kwargs):
                return None

            def start(self):
                return None

        with patch("android_gateway_bridge.threading.Thread", NoStartThread):
            bridge._start_session_stream("newer-session", request_id=2)
            bridge._start_session_stream("older-session", request_id=1)

        with bridge.session_stream_lock:
            self.assertEqual(bridge.session_stream_session_id, "newer-session")
            self.assertEqual(set(bridge.session_stream_tokens), {"newer-session"})

    def test_stale_session_resume_cannot_start_its_turn_stream_after_replacement(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        bridge._request = Mock(return_value={"session": {
            "session_id": "older-session",
            "active_stream_id": "older-stream",
            "messages": [],
            "message_count": 0,
        }})
        bridge._response = Mock()
        bridge._claim_stream = Mock(return_value="older-stream-token")
        started = []
        resumed_questions = []
        bridge._start_stream = lambda *args, **kwargs: started.append((args, kwargs))
        bridge._resume_pending_questions = lambda *args, **kwargs: resumed_questions.append((args, kwargs))
        original_start_session_stream = bridge._start_session_stream

        def install_newer_before_old_postprocessing(*args, **kwargs):
            original_start_session_stream("newer-session", request_id=2)
            return False

        bridge._start_session_stream = install_newer_before_old_postprocessing

        class NoStartThread:
            def __init__(self, *args, **kwargs):
                return None

            def start(self):
                return None

        with patch("android_gateway_bridge.threading.Thread", NoStartThread):
            bridge._dispatch({"id": "resume", "method": "session.resume", "params": {
                "session_id": "older-session",
            }})

        self.assertEqual(started, [], "a stale resume must not start its old turn SSE worker")
        self.assertEqual(resumed_questions, [], "a stale resume must not recover old pending prompts")
        bridge._claim_stream.assert_not_called()
        with bridge.session_stream_lock:
            self.assertEqual(bridge.session_stream_session_id, "newer-session")

    def test_session_resume_claim_is_fenced_after_newer_stream_install(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        bridge._request = Mock(return_value={"session": {
            "session_id": "older-session",
            "active_stream_id": "older-stream",
            "messages": [],
            "message_count": 0,
        }})
        bridge._response = Mock()
        started = []
        bridge._start_stream = lambda *args, **kwargs: started.append((args, kwargs))
        bridge._resume_pending_questions = lambda *args, **kwargs: None
        original_claim = bridge._claim_stream

        def claim_after_replacement(stream_id, cursor=None, reset=False, **kwargs):
            bridge._start_session_stream("newer-session", request_id=2)
            return original_claim(stream_id, cursor, reset, **kwargs)

        bridge._claim_stream = claim_after_replacement
        try:
            class NoStartThread:
                def __init__(self, *args, **kwargs):
                    return None

                def start(self):
                    return None

            with patch("android_gateway_bridge.threading.Thread", NoStartThread):
                bridge._dispatch({"id": "resume", "method": "session.resume", "params": {
                    "session_id": "older-session",
                }})

            self.assertEqual(started, [], "a fenced stale resume must not start its old turn worker")
            with bridge.session_stream_lock:
                self.assertEqual(bridge.session_stream_session_id, "newer-session")
            with _STREAM_CURSOR_LOCK:
                self.assertNotIn("older-stream", _STREAM_OWNERS)
        finally:
            bridge._stop_session_stream()
            with _STREAM_CURSOR_LOCK:
                _STREAM_OWNERS.pop("older-stream", None)
                _STREAM_CURSORS.pop("older-stream", None)
                _STREAM_EPOCHS.pop("older-stream", None)

    def test_post_claim_session_replacement_retires_old_turn_and_returns_fenced_rpc(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        bridge._request = Mock(return_value={"session": {
            "session_id": "older-session",
            "active_stream_id": "older-stream",
            "messages": [],
            "message_count": 0,
        }})
        responses = []

        class NoStartThread:
            def __init__(self, *args, **kwargs):
                return None

            def start(self):
                return None

        def response(request_id, result=None, error=None):
            responses.append((request_id, result, error))

        original_claim = bridge._claim_stream

        def claim_then_replace(stream_id, cursor=None, reset=False, **kwargs):
            token = original_claim(stream_id, cursor, reset, **kwargs)
            bridge._start_session_stream("newer-session", request_id=99)
            return token

        bridge._claim_stream = claim_then_replace
        bridge._response = response
        bridge._start_stream = Mock()
        bridge._resume_pending_questions = Mock()
        try:
            with patch("android_gateway_bridge.threading.Thread", NoStartThread):
                bridge._dispatch({"id": "resume", "method": "session.resume", "params": {
                    "session_id": "older-session",
                }})

            self.assertEqual(len(responses), 1)
            self.assertIsNone(responses[0][2])
            self.assertTrue(responses[0][1]["fenced"], "stale RPC must return an explicit fence result")
            self.assertEqual(bridge._start_stream.call_count, 0,
                             "replacement after claim must not start the retired turn worker")
            self.assertEqual(bridge._resume_pending_questions.call_count, 0,
                             "replacement after claim must not recover stale prompts")
            with _STREAM_CURSOR_LOCK:
                self.assertNotIn("older-stream", _STREAM_OWNERS,
                                 "replacement must retire the old per-turn owner")
        finally:
            bridge._stop_session_stream()
            with _STREAM_CURSOR_LOCK:
                _STREAM_OWNERS.pop("older-stream", None)
                _STREAM_CURSORS.pop("older-stream", None)
                _STREAM_EPOCHS.pop("older-stream", None)

    def test_uncertain_admission_recovery_uses_the_current_session_request_fence(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        bridge.session_stream_session_id = "sid"
        bridge.session_stream_installed_request_id = 42
        bridge._request = Mock(return_value={"session": {
            "session_id": "sid",
            "pending_user_message": "hello",
            "active_stream_id": "stream-1",
            "runtime_journal": {"stream_id": "stream-1", "run_id": "run-1"},
        }})
        bridge._start_stream = Mock(return_value=True)
        result = bridge._recover_uncertain_admission(
            "sid", {"session_id": "sid", "message": "hello", "goal_continuation_id": ""},
            OSError("response lost"), {},
        )
        self.assertTrue(result["recovered"])
        self.assertEqual(bridge._start_stream.call_args.kwargs["session_request_id"], 42)

    def test_live_stream_epoch_and_cursor_survive_more_than_256_other_claims(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        stream_ids = ["live-stream"]
        try:
            live_token = bridge._claim_stream("live-stream")
            bridge.stream_pending["live-stream"] = ["live-stream:1"]
            _STREAM_CURSORS["live-stream"] = "live-stream:0"
            for index in range(257):
                stream_id = f"other-stream-{index}"
                stream_ids.append(stream_id)
                bridge._claim_stream(stream_id)
            bridge._ack_stream({
                "stream_id": "live-stream",
                "subscription_id": live_token,
                "event_id": "live-stream:1",
            })
            self.assertEqual(_STREAM_EPOCHS.get("live-stream"), live_token)
            self.assertEqual(_STREAM_CURSORS.get("live-stream"), "live-stream:1")
        finally:
            with _STREAM_CURSOR_LOCK:
                for stream_id in stream_ids:
                    _STREAM_CURSORS.pop(stream_id, None)
                    _STREAM_EPOCHS.pop(stream_id, None)
                    _STREAM_OWNERS.pop(stream_id, None)

    def test_prompt_recovery_deduplicates_and_uses_unique_ids(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        sent = []
        setattr(bridge, "_send", sent.append)
        pending = {
            "session_id": "sid-1",
            "approval_id": "approval-1",
            "run_id": "run-1",
            "command": "echo hi",
        }

        def request(method, path, body=None):
            if path.startswith("/api/approval/pending"):
                return {"pending": [pending]}
            if path.startswith("/api/clarify/pending"):
                return {"pending": []}
            raise AssertionError((method, path, body))

        bridge._request = request
        bridge._resume_pending_questions("sid-1", stream_id="stream-1")
        bridge._dispatch_sse("approval", json.dumps(pending), "sid-1", "stream-1")
        bridge._dispatch_sse(
            "approval",
            json.dumps({**pending, "approval_id": "approval-2"}),
            "sid-1",
            "stream-1",
        )

        prompts = [frame for frame in sent if frame.get("method") == "approval"]
        self.assertEqual(len(prompts), 2)
        self.assertNotEqual(prompts[0]["id"], prompts[1]["id"])
        self.assertTrue(all(frame["id"].startswith("android-prompt-") for frame in prompts))

    def test_prompt_identity_includes_every_server_run_owner_component(self):
        base = {
            "session_id": "sid-1",
            "approval_id": "approval-1",
            "run_id": "run-1",
            "mirror_token": "mirror-1",
            "execution_generation": "generation-1",
            "stream_id": "stream-1",
        }
        for key, value in (
            ("run_id", "run-2"),
            ("mirror_token", "mirror-2"),
            ("execution_generation", "generation-2"),
            ("stream_id", "stream-2"),
        ):
            changed = {**base, key: value}
            self.assertNotEqual(_prompt_identity("approval", base), _prompt_identity("approval", changed), key)

    def test_unsupported_credential_prompts_are_rejected_before_ui_rendering(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        bridge._request = Mock(return_value={"ok": True, "cancelled": True})
        handled = bridge._dispatch_sse(
            "vault.code",
            json.dumps({"session_id": "sid-1", "prompt": "code", "run_id": "run-1"}),
            "sid-1", "stream-1",
        )
        self.assertTrue(handled)
        error = next(event[2] for event in events if event[0] == "prompt.error")
        self.assertTrue(error["unsupported"])
        self.assertFalse(error["retryable"])
        self.assertEqual(error["cancel_state"], "cancelled")
        self.assertEqual(bridge._request.call_args.args[0], "GET")
        self.assertTrue(any(event[0] == "message.complete" for event in events))

    def test_unsupported_credential_prompt_keeps_recovery_when_cancel_is_unknown(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        bridge._request = Mock(side_effect=BridgeHttpError(502, "cancel unavailable"))
        self.assertTrue(bridge._dispatch_sse(
            "vault.code", json.dumps({"session_id": "sid-1"}), "sid-1", "stream-1",
        ))
        error = next(event[2] for event in events if event[0] == "prompt.error")
        self.assertTrue(error["delivery_uncertain"])
        self.assertTrue(any(event[0] == "session.recovery" for event in events))
        self.assertFalse(any(event[0] == "message.complete" for event in events))

    def test_unsupported_credential_prompt_keeps_recovery_when_cancel_is_explicitly_not_cancelled(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        bridge._request = Mock(return_value={"ok": True, "cancelled": False})
        self.assertTrue(bridge._dispatch_sse(
            "vault.code", json.dumps({"session_id": "sid-1"}), "sid-1", "stream-1",
        ))
        error = next(event[2] for event in events if event[0] == "prompt.error")
        self.assertEqual(error["cancel_state"], "unknown")
        self.assertTrue(error["delivery_uncertain"])
        self.assertTrue(any(event[0] == "session.recovery" for event in events))
        self.assertFalse(any(event[0] == "message.complete" for event in events))

    def test_pending_prompt_is_reemitted_after_returning_to_a_session(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        sent = []
        setattr(bridge, "_send", sent.append)
        pending = {"session_id": "sid-a", "approval_id": "approval-a", "run_id": "run-a"}
        bridge._request = Mock(side_effect=lambda method, path, body=None: {
            "pending": [pending] if path.startswith("/api/approval/pending") else [],
        })
        bridge._resume_pending_questions("sid-a")
        bridge._resume_pending_questions("sid-a")
        prompts = [frame for frame in sent if frame.get("method") == "approval"]
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[0]["id"], prompts[1]["id"])
        self.assertEqual(len(bridge.server_requests), 1)

    def test_pending_prompt_reemit_carries_active_stream_id(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        sent = []
        setattr(bridge, "_send", sent.append)
        pending = {"session_id": "sid-a", "approval_id": "approval-a", "run_id": "run-a"}
        bridge._request = Mock(side_effect=lambda method, path, body=None: {
            "pending": [pending] if path.startswith("/api/approval/pending") else [],
        })
        bridge._resume_pending_questions("sid-a", stream_id="stream-a")
        prompt = next(frame for frame in sent if frame.get("method") == "approval")
        self.assertEqual(prompt["params"]["stream_id"], "stream-a")
        self.assertTrue(prompt["params"]["_gateway_recovery"])

    def test_recovered_prompt_remains_answerable_until_delivery_is_started(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        sent = []
        setattr(bridge, "_send", sent.append)
        pending = {"session_id": "sid-a", "approval_id": "approval-a", "run_id": "run-a"}
        bridge._request = Mock(return_value={"pending": [pending]})
        bridge._resume_pending_questions("sid-a")
        prompt = next(frame for frame in sent if frame.get("method") == "approval")
        self.assertNotIn("_gateway_inflight", prompt["params"])
        self.assertEqual(prompt["params"]["run_id"], "run-a")
        self.assertNotIn("mirror_token", prompt["params"])

    def test_pinned_local_prompts_keep_stream_scope_without_synthetic_run_id(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        sent = []
        bridge._send = sent.append
        bridge._dispatch_sse(
            "approval",
            json.dumps({"session_id": "sid-local", "approval_id": "approval-local", "command": "echo hi"}),
            "sid-local", "stream-local",
        )
        bridge._dispatch_sse(
            "clarify",
            json.dumps({"session_id": "sid-local", "clarify_id": "clarify-local", "question": "which?"}),
            "sid-local", "stream-local",
        )
        prompts = [frame for frame in sent if frame.get("method") in {"approval", "clarify"}]
        self.assertEqual({frame["method"] for frame in prompts}, {"approval", "clarify"})
        for frame in prompts:
            self.assertEqual(frame["params"]["stream_id"], "stream-local")
            self.assertNotIn("run_id", frame["params"])
            self.assertNotIn("mirror_token", frame["params"])
            self.assertTrue(frame["params"]["_gateway_stream_scoped_prompt"])

    def test_pinned_local_approval_and_clarify_answers_use_only_the_local_contract(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        sent = []
        bridge._send = sent.append
        bridge._dispatch_sse(
            "approval",
            json.dumps({"session_id": "sid-local", "approval_id": "approval-local", "command": "echo hi"}),
            "sid-local", "stream-local",
        )
        bridge._dispatch_sse(
            "clarify",
            json.dumps({"session_id": "sid-local", "clarify_id": "clarify-local"}),
            "sid-local", "stream-local",
        )
        approval = next(frame for frame in sent if frame.get("method") == "approval")
        clarify = next(frame for frame in sent if frame.get("method") == "clarify")
        calls = []

        def request(method, path, body=None):
            calls.append((method, path, body))
            if path.startswith("/api/session?"):
                return {"session": {"active_stream_id": "stream-local"}}
            if path.startswith("/api/approval/pending?"):
                return {"pending": {
                    "session_id": "sid-local", "approval_id": "approval-local",
                    "stream_id": "stream-local",
                }}
            if path.startswith("/api/clarify/pending?"):
                return {"pending": {
                    "session_id": "sid-local", "clarify_id": "clarify-local",
                    "stream_id": "stream-local",
                }}
            return {"ok": True}

        bridge._request = request
        bridge._handle_server_response({"id": approval["id"], "result": {"choice": "once"}})
        bridge._handle_server_response({"id": clarify["id"], "result": {"answer": "first"}})
        approval_body = next(body for _method, path, body in calls if path == "/api/approval/respond")
        clarify_body = next(body for _method, path, body in calls if path == "/api/clarify/respond")
        self.assertEqual(approval_body, {
            "session_id": "sid-local", "approval_id": "approval-local", "choice": "once",
        })
        self.assertEqual(clarify_body, {
            "session_id": "sid-local", "clarify_id": "clarify-local",
            "answer": "first", "response": "first",
        })

    def test_late_stream_scoped_approval_is_rejected_after_stream_replacement(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        sent = []
        bridge._send = sent.append
        bridge._dispatch_sse(
            "approval",
            json.dumps({"session_id": "sid-reused", "approval_id": "approval-reused"}),
            "sid-reused", "stream-old",
        )
        approval = next(frame for frame in sent if frame.get("method") == "approval")
        calls = []
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )

        def request(method, path, body=None):
            calls.append((method, path, body))
            if path.startswith("/api/session?"):
                return {"session": {"active_stream_id": "stream-new"}}
            return {"ok": True}

        bridge._request = request
        bridge._handle_server_response({"id": approval["id"], "result": {"choice": "once"}})

        self.assertFalse(any(path == "/api/approval/respond" for _method, path, _body in calls))
        error = next(payload for event_type, _session_id, payload in events if event_type == "prompt.error")
        self.assertTrue(error["stale_owner"])
        self.assertFalse(error["delivery_uncertain"])

    def test_submit_reports_uncertain_custody_when_the_turn_stream_cannot_attach(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1", "model": "test"}},
            {"stream_id": "stream-1"},
            {"active": True, "stream_id": "stream-1", "journal": {
                "session_id": "sid-1", "run_id": "run-1",
                "terminal": False, "terminal_state": None,
            }},
        ])
        bridge._start_stream = Mock(return_value=False)
        result = bridge._submit({
            "session_id": "sid-1", "text": "hello", "operation_token": "op-1",
        })
        self.assertTrue(result["delivery_uncertain"])
        self.assertFalse(result["stream_attached"])
        self.assertEqual(result["stream_id"], "stream-1")

    def test_stream_scoped_approval_requires_pending_row_stream_owner(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"}
        ))
        sent = []
        setattr(bridge, "_send", sent.append)
        bridge._dispatch_sse(
            "approval",
            json.dumps({"session_id": "sid-owner", "approval_id": "approval-owner"}),
            "sid-owner", "stream-current",
        )
        approval = next(frame for frame in sent if frame.get("method") == "approval")
        calls = []
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )

        def request(method, path, body=None):
            calls.append((method, path, body))
            if path.startswith("/api/session?"):
                return {"session": {"active_stream_id": "stream-current"}}
            if path.startswith("/api/approval/pending?"):
                # Same prompt id without the authoritative stream owner is
                # ambiguous and must not be allowed to settle a successor.
                return {"pending": {
                    "session_id": "sid-owner", "approval_id": "approval-owner",
                }}
            raise AssertionError((method, path, body))

        bridge._request = request
        bridge._handle_server_response({"id": approval["id"], "result": {"choice": "once"}})

        self.assertFalse(any(path == "/api/approval/respond" for _method, path, _body in calls))
        error = next(payload for event_type, _session_id, payload in events if event_type == "prompt.error")
        self.assertTrue(error["stale_owner"])
        self.assertFalse(error["delivery_uncertain"])

    def test_stream_scoped_approval_rejects_an_unshaped_pending_snapshot(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"}
        ))
        sent = []
        setattr(bridge, "_send", sent.append)
        bridge._dispatch_sse(
            "approval",
            json.dumps({"session_id": "sid-unshaped", "approval_id": "approval-unshaped"}),
            "sid-unshaped", "stream-current",
        )
        approval = next(frame for frame in sent if frame.get("method") == "approval")
        calls = []
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )

        def request(method, path, body=None):
            calls.append((method, path, body))
            if path.startswith("/api/session?"):
                return {"session": {"active_stream_id": "stream-current"}}
            if path.startswith("/api/approval/pending?"):
                return {"ok": True}
            raise AssertionError((method, path, body))

        bridge._request = request
        bridge._handle_server_response({"id": approval["id"], "result": {"choice": "once"}})

        self.assertFalse(any(path == "/api/approval/respond" for _method, path, _body in calls))
        error = next(payload for event_type, _session_id, payload in events if event_type == "prompt.error")
        self.assertTrue(error["stale_owner"])
        self.assertFalse(error["delivery_uncertain"])

    def test_remote_approval_owner_metadata_is_forwarded_only_as_a_complete_pair(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        request_id = bridge._register_prompt("approval", {
            "session_id": "sid-remote", "approval_id": "approval-remote",
            "run_id": "run-remote", "mirror_token": "mirror-remote",
            "stream_id": "stream-remote", "execution_generation": "generation-remote",
        })
        calls = []
        bridge._request = lambda method, path, body=None: calls.append((method, path, body)) or {"ok": True}
        bridge._event = lambda *_args, **_kwargs: None
        bridge._handle_server_response({"id": request_id, "result": {"choice": "once"}})
        body = calls[-1][2]
        self.assertEqual(body["run_id"], "run-remote")
        self.assertEqual(body["mirror_token"], "mirror-remote")
        self.assertNotIn("stream_id", body)
        self.assertNotIn("execution_generation", body)

    def test_remote_approval_run_without_mirror_is_not_forwarded_as_a_partial_pair(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        request_id = bridge._register_prompt("approval", {
            "session_id": "sid-remote", "approval_id": "approval-no-mirror",
            "run_id": "run-remote", "stream_id": "stream-remote",
        })
        calls = []
        bridge._request = lambda method, path, body=None: calls.append((method, path, body)) or {"ok": True}
        bridge._event = lambda *_args, **_kwargs: None
        bridge._handle_server_response({"id": request_id, "result": {"choice": "once"}})
        body = calls[-1][2]
        self.assertNotIn("run_id", body)
        self.assertNotIn("mirror_token", body)

    def test_inflight_prompt_reemit_stays_disabled_after_an_answer_was_started(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        sent = []
        bridge._send = sent.append
        pending = {"session_id": "sid-a", "approval_id": "approval-a", "run_id": "run-a"}
        request_id = bridge._register_prompt("approval", pending)
        assert request_id is not None
        bridge.server_request_inflight.add(request_id)
        bridge._request = Mock(return_value={"pending": [pending]})
        bridge._resume_pending_questions("sid-a")
        prompt = next(frame for frame in sent if frame.get("method") == "approval")
        self.assertTrue(prompt["params"].get("_gateway_inflight"))

    def test_forced_prompt_reemit_preserves_inflight_correlation(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        payload = {"session_id": "sid-1", "approval_id": "approval-1", "description": "first"}
        request_id = bridge._register_prompt("approval", payload)
        assert request_id is not None
        bridge.server_request_inflight.add(request_id)
        replacement = {**payload, "description": "second"}
        self.assertEqual(bridge._register_prompt("approval", replacement, force=True), request_id)
        self.assertEqual(bridge.server_requests[request_id][1]["description"], "first")

    def test_missing_pending_prompt_resolves_the_old_ui_card(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        request_id = bridge._register_prompt(
            "approval", {"session_id": "sid-a", "approval_id": "approval-a"}
        )
        bridge._request = Mock(return_value={"pending": []})
        bridge._resume_pending_kind("sid-a", "approval", "/api/approval/pending", 0)
        self.assertNotIn(request_id, bridge.server_requests)
        self.assertEqual(events[-1][0], "prompt.resolved")
        self.assertEqual(events[-1][2]["request_id"], request_id)

    def test_empty_pending_snapshot_cannot_retire_a_prompt_arriving_during_its_get(self):
        for kind, id_key in (("approval", "approval_id"), ("clarify", "clarify_id")):
            with self.subTest(kind=kind):
                bridge = _GatewayBridge(types.SimpleNamespace(
                    server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"}))
                sent = []
                bridge._send = lambda frame: sent.append(frame)
                old_id = bridge._register_prompt(kind, {"session_id": "sid-a", id_key: "old"})
                live = {"session_id": "sid-a", id_key: "new", "execution_generation": 2}
                def request(method, path, body=None):
                    bridge._emit_prompt(kind, live, stream_id="live-stream")
                    return {"pending": [], "pending_count": 0} if kind == "approval" else {"pending": None}
                bridge._request = request
                bridge._resume_pending_kind("sid-a", kind, "/api/" + kind + "/pending", 0)
                live_id = next(frame["id"] for frame in sent if frame.get("method") == kind)
                self.assertIn(live_id, bridge.server_requests)
                self.assertNotIn(old_id, bridge.server_requests)
                resolved = [frame["params"]["payload"]["request_id"] for frame in sent
                            if frame.get("params", {}).get("type") == "prompt.resolved"]
                self.assertEqual(resolved, [old_id])

    def test_pending_api_head_and_count_do_not_resolve_prompts_still_queued(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        old_id = bridge._register_prompt(
            "approval", {"session_id": "sid-a", "approval_id": "approval-old"}
        )
        bridge._request = Mock(return_value={
            "pending": {"session_id": "sid-a", "approval_id": "approval-head"},
            "pending_count": 2,
        })
        setattr(bridge, "_send", lambda frame: None)
        bridge._resume_pending_kind("sid-a", "approval", "/api/approval/pending", 0)
        self.assertIn(old_id, bridge.server_requests)
        self.assertFalse(any(event[0] == "prompt.resolved" for event in events))

    def test_clarify_head_recovery_retires_known_earlier_prompt_before_reemitting_head(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        sent = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        setattr(bridge, "_send", sent.append)
        first = {"session_id": "sid-a", "clarify_id": "clarify-first"}
        head = {"session_id": "sid-a", "clarify_id": "clarify-head"}
        first_id = bridge._register_prompt("clarify", first)
        head_id = bridge._register_prompt("clarify", head)
        assert first_id is not None
        assert head_id is not None
        bridge._request = Mock(return_value={"pending": head})
        bridge._resume_pending_kind(
            "sid-a", "clarify", "/api/clarify/pending", 0, [first_id, head_id]
        )
        self.assertNotIn(first_id, bridge.server_requests)
        self.assertIn(head_id, bridge.server_requests)
        self.assertTrue(any(
            event[0] == "prompt.resolved" and event[2]["request_id"] == first_id
            for event in events
        ))
        prompts = [frame for frame in sent if frame.get("method") == "clarify"]
        self.assertEqual([frame["id"] for frame in prompts], [head_id])

    def test_new_bridge_can_resolve_known_old_prompt_when_server_returns_empty(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        bridge._request = Mock(return_value={"pending": None, "pending_count": 0})
        known_id = "android-prompt-known-old"
        bridge._resume_pending_questions("sid-a", [{"id": known_id, "kind": "approval"}])
        self.assertEqual(events[-1][0], "prompt.resolved")
        self.assertEqual(events[-1][2]["request_id"], known_id)

    def test_clarify_batch_answers_are_forwarded_and_resolved(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        payload = {
            "session_id": "sid-1", "clarify_id": "clarify-1", "run_id": "run-1",
            "mirror_token": "mirror-1", "stream_id": "stream-1", "execution_generation": "generation-1",
        }
        request_id = bridge._register_prompt("clarify", payload)
        calls = []
        def request(method, path, body=None):
            calls.append((method, path, body))
            if path.startswith("/api/session?"):
                return {"session": {"active_stream_id": "stream-1"}}
            if path.startswith("/api/clarify/pending?"):
                return {"pending": {
                    "session_id": "sid-1", "clarify_id": "clarify-1", "run_id": "run-1",
                    "mirror_token": "mirror-1", "stream_id": "stream-1", "execution_generation": "generation-1",
                }}
            return {"ok": True}

        bridge._request = request

        bridge._handle_server_response({
            "id": request_id,
            "result": {
                "answers": {"q1": "first", "q2": ["second", "third"]},
                "outcome": "submitted",
            },
        })

        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][1], "/api/session?session_id=sid-1&messages=0")
        self.assertEqual(calls[1][1], "/api/clarify/pending?session_id=sid-1")
        self.assertEqual(calls[2][1], "/api/clarify/respond")
        response = json.loads(calls[2][2]["response"])
        self.assertEqual(response["answers"], {"q1": "first", "q2": ["second", "third"]})
        self.assertEqual(calls[2][2]["answer"], calls[2][2]["response"])
        self.assertEqual(calls[2][2]["run_id"], "run-1")
        self.assertEqual(calls[2][2]["mirror_token"], "mirror-1")
        self.assertNotIn("stream_id", calls[2][2])
        self.assertNotIn("execution_generation", calls[2][2])
        self.assertNotIn(request_id, bridge.server_requests)
        self.assertEqual(events[-1][0], "prompt.resolved")

    def test_clarify_response_is_rejected_when_the_session_owner_stream_changed(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        payload = {
            "session_id": "sid-1", "clarify_id": "clarify-1", "run_id": "run-old",
            "mirror_token": "mirror-old", "stream_id": "stream-old", "execution_generation": "generation-old",
        }
        request_id = bridge._register_prompt("clarify", payload)
        calls = []
        def request(method, path, body=None):
            calls.append((method, path, body))
            if path.startswith("/api/session?"):
                return {"session": {"active_stream_id": "stream-new"}}
            raise AssertionError((method, path, body))
        bridge._request = request
        bridge._handle_server_response({"id": request_id, "result": {"answer": "old"}})
        self.assertEqual(len(calls), 1)
        self.assertEqual(events[-1][0], "prompt.error")
        self.assertFalse(events[-1][2]["retryable"])
        self.assertNotIn(request_id, bridge.server_requests)

    def test_clarify_response_is_rejected_when_the_same_stream_republishes_a_new_owner(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        payload = {
            "session_id": "sid-1", "clarify_id": "clarify-1", "run_id": "run-old",
            "mirror_token": "mirror-old", "stream_id": "stream-same", "execution_generation": 1,
        }
        request_id = bridge._register_prompt("clarify", payload)
        calls = []
        def request(method, path, body=None):
            calls.append((method, path, body))
            if path.startswith("/api/session?"):
                return {"session": {"active_stream_id": "stream-same"}}
            if path.startswith("/api/clarify/pending?"):
                return {"pending": {
                    "session_id": "sid-1", "clarify_id": "clarify-1", "run_id": "run-new",
                    "mirror_token": "mirror-new", "stream_id": "stream-same", "execution_generation": 2,
                }}
            raise AssertionError((method, path, body))
        bridge._request = request
        bridge._handle_server_response({"id": request_id, "result": {"answer": "old"}})
        self.assertEqual([path for _, path, _ in calls], [
            "/api/session?session_id=sid-1&messages=0",
            "/api/clarify/pending?session_id=sid-1",
        ])
        self.assertEqual(events[-1][0], "prompt.error")
        self.assertFalse(events[-1][2]["retryable"])
        self.assertTrue(events[-1][2]["stale_owner"])
        self.assertNotIn(request_id, bridge.server_requests)

    def test_clarify_response_fails_closed_when_pending_row_omits_owner_tuple(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        payload = {
            "session_id": "sid-1", "clarify_id": "clarify-1", "run_id": "run-1",
            "mirror_token": "mirror-1", "stream_id": "stream-1", "execution_generation": "generation-1",
        }
        request_id = bridge._register_prompt("clarify", payload)
        calls = []
        def request(method, path, body=None):
            calls.append((method, path, body))
            if path.startswith("/api/session?"):
                return {"session": {"active_stream_id": "stream-1"}}
            if path.startswith("/api/clarify/pending?"):
                return {"pending": {"session_id": "sid-1", "clarify_id": "clarify-1"}}
            raise AssertionError((method, path, body))
        bridge._request = request
        bridge._handle_server_response({"id": request_id, "result": {"answer": "old"}})
        self.assertEqual([path for _, path, _ in calls], [
            "/api/session?session_id=sid-1&messages=0",
            "/api/clarify/pending?session_id=sid-1",
        ])
        self.assertFalse(events[-1][2]["retryable"])
        self.assertTrue(events[-1][2]["stale_owner"])
        self.assertNotIn(request_id, bridge.server_requests)

    def test_failed_prompt_response_stays_retryable(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        request_id = bridge._register_prompt(
            "approval", {
                "session_id": "sid-1", "approval_id": "approval-1",
                "run_id": "run-1", "stream_id": "stream-1",
            }
        )
        bridge._request = Mock(side_effect=BridgeHttpError(502, "backend unavailable"))

        bridge._handle_server_response({"id": request_id, "result": {"choice": "once"}})

        self.assertIn(request_id, bridge.server_requests)
        self.assertEqual(events[-1][0], "prompt.error")
        self.assertTrue(events[-1][2]["retryable"])

        bridge._request = Mock(return_value={"ok": True})
        bridge._handle_server_response({"id": request_id, "result": {"choice": "once"}})
        self.assertNotIn(request_id, bridge.server_requests)
        self.assertEqual(events[-1][0], "prompt.resolved")

    def test_session_list_preserves_pinned_display_fields(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        sent = []
        setattr(bridge, "_send", sent.append)
        bridge._request = lambda method, path, body=None: {
            "sessions": [{
                "id": "sid-1",
                "display_title": "Pinned title",
                "last_message_at": "2026-11-26T12:00:00Z",
                "last_message": "Pinned preview",
                "created_at": "2026-11-25T12:00:00Z",
            }]
        }

        bridge._dispatch({"id": "list-1", "method": "session.list", "params": {}})

        row = sent[-1]["result"]["sessions"][0]
        self.assertEqual(row["title"], "Pinned title")
        self.assertEqual(row["display_title"], "Pinned title")
        self.assertEqual(row["preview"], "Pinned preview")
        self.assertEqual(row["last_message_at"], "2026-11-26T12:00:00Z")
        self.assertEqual(row["last_active"], "2026-11-26T12:00:00Z")

    def test_prompt_id_is_stable_across_bridge_reconnects(self):
        payload = {"session_id": "sid-1", "clarify_id": "clarify-1"}
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        first = _GatewayBridge(handler)
        second = _GatewayBridge(handler)
        self.assertEqual(first._register_prompt("clarify", payload), second._register_prompt("clarify", payload))

    def test_prompt_identity_fences_reused_id_by_execution_generation(self):
        first = {"session_id": "sid-1", "approval_id": "approval-1", "run_id": "run-1", "execution_generation": 1}
        second = {**first, "execution_generation": 2}
        self.assertNotEqual(_prompt_identity("approval", first), _prompt_identity("approval", second))

    def test_recovery_event_promotes_stream_id_to_top_level(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        frames = []
        setattr(bridge, "_send", lambda frame: frames.append(frame))
        bridge._event("session.recovery", "sid-1", {"stream_id": "stream-a"})
        self.assertEqual(frames[-1]["params"]["stream_id"], "stream-a")

    def test_interrupt_never_retargets_a_new_turn_after_the_captured_stream_finishes(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"}))
        lookups = iter(["stream-a", "stream-b", "stream-b", "stream-b"])
        cancelled = []
        frames = []
        def request(method, path, body=None):
            if path.startswith("/api/session?"):
                return {"session": {"active_stream_id": next(lookups)}}
            cancelled.append(path)
            return {"cancelled": True}
        bridge._request = request
        bridge._send = lambda frame: frames.append(frame)
        bridge._dispatch({"id": "stop-a", "method": "session.interrupt",
                          "params": {"session_id": "sid", "stream_id": "stream-a"}})
        self.assertEqual(cancelled, [])
        self.assertEqual(frames[-1]["result"]["stream_id"], "stream-a")
        self.assertEqual(frames[-1]["result"]["status"], "no_active_stream")

    def test_interrupt_keeps_custody_when_the_active_pointer_is_lost_but_journal_is_nonterminal(self):
        for latest_session in (
            {"active_stream_id": None,
             "runtime_journal": {"stream_id": "stream-a", "run_id": "run-a", "terminal": False}},
            {"active_stream_id": "stream-b",
             "runtime_journal_snapshot": {"stream_id": "stream-a", "run_id": "run-a", "terminal": False}},
        ):
            with self.subTest(latest_session=latest_session):
                bridge = _GatewayBridge(types.SimpleNamespace(
                    server=types.SimpleNamespace(server_port=19123), headers={}))
                bridge._request = Mock(side_effect=[
                    {"session": {"active_stream_id": "stream-a"}},
                    {"session": latest_session},
                ])

                result = bridge._interrupt("sid", "stream-a")

                self.assertEqual(result["status"], "uncertain")
                self.assertTrue(result["delivery_uncertain"])
                self.assertEqual(result["stream_id"], "stream-a")
                self.assertEqual(bridge._request.call_count, 2)

    def test_interrupt_preserves_explicit_no_active_after_the_last_session_read(self):
        for reply in ({"no_active_stream": True, "cancelled": False},
                      {"status": "no_active_stream", "cancelled": False}):
            with self.subTest(reply=reply):
                bridge = _GatewayBridge(types.SimpleNamespace(
                    server=types.SimpleNamespace(server_port=19123), headers={}))
                bridge._request = Mock(side_effect=[
                    {"session": {"active_stream_id": "stream-a"}},
                    {"session": {"active_stream_id": "stream-a"}},
                    reply,
                ])
                bridge._response = Mock()
                bridge._dispatch({"id": "stop-a", "method": "session.interrupt",
                                  "params": {"session_id": "sid", "stream_id": "stream-a"}})
                request_id, result = bridge._response.call_args.args
                self.assertEqual(request_id, "stop-a")
                self.assertEqual(result["status"], "no_active_stream")
                self.assertFalse(result["cancelled"])
                self.assertFalse(result.get("delivery_uncertain", False))
                self.assertEqual(result["stream_id"], "stream-a")
                self.assertEqual(bridge._request.call_args.args,
                                 ("GET", "/api/chat/cancel?stream_id=stream-a"))
                self.assertEqual(bridge._request.call_count, 3)

    def test_interrupt_returns_uncertainty_for_cancel_false_and_no_stream(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(side_effect=[{"session": {}}, {
            "session": {"active_stream_id": "stream-a"},
        }, {
            "session": {"active_stream_id": "stream-a"},
        }, {"ok": True, "cancelled": False}])
        no_stream = bridge._interrupt("sid-empty")
        assert isinstance(no_stream, dict)
        self.assertEqual(no_stream["status"], "no_active_stream")
        uncertain = bridge._interrupt("sid-active", "stream-a")
        assert isinstance(uncertain, dict)
        self.assertTrue(uncertain["delivery_uncertain"])
        self.assertEqual(uncertain["stream_id"], "stream-a")
        lookup_lost = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        lookup_lost._request = Mock(side_effect=OSError("session lookup lost"))
        self.assertTrue(lookup_lost._interrupt("sid-lost")["delivery_uncertain"])

    def test_early_prompt_response_is_queued_until_recovery_registers_prompt(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        payload = {"session_id": "sid-1", "approval_id": "queued"}
        request_id = "android-prompt-" + _prompt_identity("approval", payload)
        response = {"id": request_id, "result": {"choice": "once"}}
        _GatewayBridge._handle_server_response(bridge, response)
        self.assertIn(request_id, bridge.early_server_responses)
        consumed = threading.Event()
        recovered = []

        def handle(frame):
            recovered.append(frame)
            consumed.set()

        setattr(bridge, "_handle_server_response", handle)
        request_id = bridge._register_prompt("approval", payload)
        self.assertIsNotNone(request_id)
        request_id = str(request_id)
        consumed.wait(timeout=1)
        self.assertEqual(recovered, [response])
        self.assertNotIn(request_id, bridge.early_server_responses)

    def test_recovery_control_event_requests_transcript_recovery(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        bridge._dispatch_sse(
            "apperror",
            json.dumps({"type": "interrupted", "recovery_control": True, "message": "gap"}),
            "sid-1",
            "stream-1",
        )
        self.assertEqual(events[-1][0], "session.recovery")
        self.assertNotIn("stream-1", bridge.stream_terminal)

    def test_provider_auth_401_is_terminal_sanitized_and_deduplicated(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        raw_error = json.dumps({
            "error": "HTTP 401: Authentication Fails (key sk-secret-should-not-leak)",
            "text": "request body secret",
        })
        self.assertTrue(bridge._dispatch_sse("error", raw_error, "sid-1", "stream-1"))
        self.assertTrue(bridge._dispatch_sse("error", raw_error, "sid-1", "stream-1"))
        self.assertTrue(bridge._dispatch_sse("error", raw_error, "sid-1", "stream-2"))
        provider_events = [event for event in events if event[0] == "provider.auth"]
        completions = [event for event in events if event[0] == "message.complete"]
        self.assertEqual(len(provider_events), 2)
        self.assertEqual(len(completions), 2)
        self.assertEqual([event[2]["stream_id"] for event in provider_events], ["stream-1", "stream-2"])
        for event in provider_events + completions:
            payload = event[2]
            self.assertEqual(payload["code"], "provider_auth_terminal")
            self.assertEqual(payload["http_status"], 401)
            self.assertFalse(payload["retryable"])
            self.assertTrue(payload["terminal"])
            self.assertTrue(payload["setup_required"])
            self.assertEqual(payload["scope"], "primary")
            serialized = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn("sk-secret-should-not-leak", serialized)
            self.assertNotIn("request body secret", serialized)
        self.assertEqual(bridge.stream_terminal, {"stream-1", "stream-2"})

    def test_standalone_401_answer_text_is_not_provider_auth(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        for index, event_name in enumerate(("stream_end", "error", "apperror"), start=1):
            for field in ("text", "error"):
                with self.subTest(event_name=event_name, field=field):
                    events.clear()
                    self.assertTrue(bridge._dispatch_sse(
                        event_name,
                        json.dumps({field: "The answer contains standalone 401 as plain text."}),
                        "sid-1",
                        f"ordinary-{index}-{field}",
                    ))
                    self.assertEqual([event[0] for event in events], ["message.complete"])
                    self.assertFalse(any(event[2].get("provider_auth_failure") for event in events))

    def test_primary_message_only_provider_auth_is_terminal_sanitized_and_non_retryable(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        raw_message = "HTTP 401: invalid token [provider-secret]"
        self.assertTrue(bridge._dispatch_sse(
            "apperror", json.dumps({"message": raw_message}), "sid-1", "message-only-1",
        ))
        provider = next(event[2] for event in events if event[0] == "provider.auth")
        completion = next(event[2] for event in events if event[0] == "message.complete")
        for payload in (provider, completion):
            self.assertTrue(payload["terminal"])
            self.assertFalse(payload["retryable"])
            self.assertTrue(payload["setup_required"])
            self.assertEqual(payload["code"], "provider_auth_terminal")
            self.assertNotIn(raw_message, json.dumps(payload, ensure_ascii=False))

    def test_primary_bare_http_401_fields_are_terminal_sanitized_and_non_retryable(self):
        for field, raw_message, leaked_text in (
            ("error", "HTTP 401", "HTTP 401"),
            ("message", "Unauthorized (HTTP 401) [provider-secret]", "provider-secret"),
        ):
            with self.subTest(field=field):
                bridge = _GatewayBridge(types.SimpleNamespace(
                    server=types.SimpleNamespace(server_port=19123),
                    headers={"Cookie": "hermes_session=[REDACTED]"},
                ))
                events = []
                bridge._event = lambda event_type, session_id=None, payload=None: events.append(
                    (event_type, session_id, payload)
                )
                self.assertTrue(bridge._dispatch_sse(
                    "error", json.dumps({field: raw_message}), "sid-1", "bare-401-" + field,
                ))
                provider = next(event[2] for event in events if event[0] == "provider.auth")
                completion = next(event[2] for event in events if event[0] == "message.complete")
                for payload in (provider, completion):
                    self.assertTrue(payload["terminal"])
                    self.assertFalse(payload["retryable"])
                    self.assertTrue(payload["setup_required"])
                    self.assertEqual(payload["code"], "provider_auth_terminal")
                    self.assertEqual(
                        payload["message"],
                        "服务商认证失败（HTTP 401），已停止重试。请打开服务商设置检查配置后再试。",
                    )
                    if leaked_text != "HTTP 401":
                        self.assertNotIn(leaked_text, json.dumps(payload, ensure_ascii=False))

    def test_primary_nested_bare_http_401_is_terminal_sanitized_and_hides_secret(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        self.assertTrue(bridge._dispatch_sse(
            "error",
            json.dumps({"error": {"message": "Unauthorized (HTTP 401) [nested-secret]"}}),
            "sid-1",
            "nested-bare-401",
        ))
        for event_type in ("provider.auth", "message.complete"):
            payload = next(event[2] for event in events if event[0] == event_type)
            self.assertTrue(payload["terminal"])
            self.assertFalse(payload["retryable"])
            self.assertTrue(payload["setup_required"])
            self.assertEqual(payload["code"], "provider_auth_terminal")
            self.assertEqual(
                payload["message"],
                "服务商认证失败（HTTP 401），已停止重试。请打开服务商设置检查配置后再试。",
            )
            self.assertNotIn("nested-secret", json.dumps(payload, ensure_ascii=False))

    def test_primary_session_provider_auth_deduplicates_one_stream_but_not_the_next(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        for stream_id in ("session-stream-1", "session-stream-1", "session-stream-2"):
            self.assertTrue(bridge._dispatch_session_sse(
                "error",
                json.dumps({"stream_id": stream_id, "error": "HTTP 401: Unauthorized"}),
                "sid-1",
            ))
        self.assertEqual(
            [event[0] for event in events],
            ["provider.auth", "message.complete", "provider.auth", "message.complete"],
        )
        self.assertEqual(
            [event[2]["stream_id"] for event in events if event[0] == "provider.auth"],
            ["session-stream-1", "session-stream-2"],
        )

    def test_auxiliary_title_401_is_suppressed_and_distinct_from_primary(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        self.assertFalse(bridge._dispatch_sse(
            "title_status",
            json.dumps({"session_id": "sid-1", "error": "HTTP 401"}),
            "sid-1", "stream-1",
        ))
        self.assertEqual([event[0] for event in events], ["provider.auth"])
        self.assertEqual(events[0][2]["scope"], "auxiliary_title")
        self.assertTrue(events[0][2]["suppressed"])
        self.assertNotIn("stream-1", bridge.stream_terminal)
        self.assertTrue(bridge._dispatch_sse(
            "error",
            json.dumps({"http_status": 401, "message": "HTTP 401"}),
            "sid-1", "stream-1",
        ))
        scopes = [(event[2].get("scope"), event[2].get("suppressed")) for event in events]
        self.assertIn(("auxiliary_title", True), scopes)
        self.assertIn(("primary", False), scopes)
        self.assertEqual(sum(1 for event in events if event[0] == "message.complete"), 1)

    def test_session_stream_provider_auth_is_suppressed_after_owner_check(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        self.assertTrue(bridge._dispatch_session_sse(
            "title_status", json.dumps({"error": "HTTP 401"}), "sid-1",
        ))
        self.assertEqual([event[0] for event in events], ["provider.auth"])
        self.assertEqual(events[0][2]["scope"], "auxiliary_title")
        self.assertTrue(events[0][2]["suppressed"])

    def test_auxiliary_nested_message_401_is_suppressed_without_secret_leak(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        self.assertTrue(bridge._dispatch_session_sse(
            "title_status",
            json.dumps({"error": {"message": "Unauthorized (HTTP 401) [title-secret]"}}),
            "sid-1",
        ))
        self.assertEqual([event[0] for event in events], ["provider.auth"])
        self.assertEqual(events[0][2]["scope"], "auxiliary_title")
        self.assertTrue(events[0][2]["suppressed"])
        self.assertNotIn("title-secret", json.dumps(events, ensure_ascii=False))

    def test_non_image_upload_produces_agent_reference_text(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        bridge._attachment_capability_preflight = Mock(return_value={"supported": True})
        bridge._multipart_request = Mock(return_value={"path": "/workspace/note.md", "size": 4})
        result = bridge._upload_attachment({
            "session_id": "sid-1",
            "operation_token": "op-1",
            "filename": "note.md",
            "mime": "text/markdown",
            "content_base64": "bm90ZQ==",
        })
        self.assertEqual(result["ref_text"], "附件路径：/workspace/note.md")
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["session_id"], "sid-1")
        self.assertEqual(result["operation_token"], "op-1")
        self.assertEqual(result["filename"], "note.md")
        self.assertEqual(result["size"], 4)
        self.assertEqual(result["sha256"], hashlib.sha256(b"note").hexdigest())
        self.assertEqual(result["attachment_id"], result["sha256"])
        self.assertEqual(result["upload"]["path"], "/workspace/note.md")

    def test_attachment_upload_requires_nonblank_session_and_operation_token(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._multipart_request = Mock()
        for field in ("session_id", "operation_token"):
            with self.subTest(field=field):
                params = {
                    "session_id": "sid-1",
                    "operation_token": "op-1",
                    "filename": "note.md",
                    "mime": "text/markdown",
                    "content_base64": "bm90ZQ==",
                }
                params[field] = "   "
                with self.assertRaises(BridgeHttpError) as raised:
                    bridge._upload_attachment(params)
                self.assertEqual(raised.exception.data["code"], "attachment_binding_invalid")
                self.assertFalse(raised.exception.data["delivery_uncertain"])
        bridge._multipart_request.assert_not_called()

    def test_attachment_upload_preserves_digest_case_in_canonical_identity(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        attachment = {
            "schema_version": 1,
            "attachment_id": "A" * 64,
            "session_id": "sid-1",
            "operation_token": "op-1",
            "filename": "hello.txt",
            "mime": "text/plain",
            "size": 5,
            "sha256": "A" * 64,
        }
        with self.assertRaises(BridgeHttpError) as raised:
            _canonical_attachment_envelope(attachment, session_id="sid-1", operation_token="op-1")
        self.assertEqual(raised.exception.data["code"], "attachment_envelope_invalid")

    def test_attachment_envelope_requires_explicit_integer_schema_version(self):
        attachment = {
            "attachment_id": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
            "session_id": "sid-1",
            "operation_token": "op-1",
            "filename": "hello.txt",
            "mime": "text/plain",
            "size": 5,
            "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        }
        with self.assertRaises(BridgeHttpError) as raised:
            _canonical_attachment_envelope(attachment, session_id="sid-1", operation_token="op-1")
        self.assertEqual(raised.exception.data["code"], "attachment_envelope_invalid")

        attachment["schema_version"] = 1
        canonical = _canonical_attachment_envelope(
            attachment, session_id="sid-1", operation_token="op-1",
        )
        self.assertEqual(canonical["schema_version"], 1)

    def test_attachment_envelope_rejects_boolean_schema_version(self):
        attachment = {
            "schema_version": True,
            "attachment_id": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
            "session_id": "sid-1",
            "operation_token": "op-1",
            "filename": "hello.txt",
            "mime": "text/plain",
            "size": 5,
            "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        }
        with self.assertRaises(BridgeHttpError) as raised:
            _canonical_attachment_envelope(attachment, session_id="sid-1", operation_token="op-1")
        self.assertEqual(raised.exception.data["code"], "attachment_envelope_invalid")

    def test_attachment_envelope_rejects_noncanonical_size_and_digest(self):
        base = {
            "schema_version": 1,
            "attachment_id": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
            "session_id": "sid-1", "operation_token": "op-1", "filename": "hello.txt",
            "mime": "text/plain", "size": 5,
            "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        }
        for field, value in (("size", True), ("sha256", "2CF24DBA5FB0A30E26E83B2AC5B9E29E1B161E5C1FA7425E73043362938B9824")):
            with self.subTest(field=field):
                with self.assertRaises(BridgeHttpError) as raised:
                    _canonical_attachment_envelope(dict(base, **{field: value}), session_id="sid-1", operation_token="op-1")
                self.assertEqual(raised.exception.data["code"], "attachment_envelope_invalid")

    def test_attachment_preflight_is_fail_closed_when_capability_contract_is_missing(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._response = Mock()
        bridge._dispatch({"id": "attachment-preflight", "method": "attachment.preflight", "params": {
            "session_id": "sid-1",
            "operation_token": "op-1",
            "attachments": [{
                "schema_version": 1,
                "attachment_id": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
                "session_id": "sid-1",
                "operation_token": "op-1",
                "filename": "hello.txt",
                "mime": "text/plain",
                "size": 5,
                "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
            }],
        }})
        error = bridge._response.call_args.kwargs["error"]
        self.assertIsInstance(error, BridgeHttpError)
        self.assertEqual(error.status, 503)
        self.assertEqual(error.data["code"], "attachment_capability_unavailable")
        self.assertFalse(error.data["delivery_uncertain"])

    def test_upload_dispatch_is_fail_closed_before_multipart_upload(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._multipart_request = Mock()
        bridge._response = Mock()
        bridge._dispatch({"id": "upload-1", "method": "file.attach", "params": {
            "session_id": "sid-1", "operation_token": "op-1", "name": "hello.txt",
            "data_url": "data:text/plain;base64,SGVsbG8=",
        }})
        error = bridge._response.call_args.kwargs["error"]
        self.assertEqual(error.data["code"], "attachment_capability_unavailable")
        self.assertFalse(error.data["delivery_uncertain"])
        bridge._multipart_request.assert_not_called()

    def test_upload_envelope_uses_decoded_bytes_for_exact_hash_and_size(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._attachment_capability_preflight = Mock(return_value={"supported": True})
        bridge._multipart_request = Mock(return_value={"path": "/uploads/hello.txt"})
        result = bridge._upload_attachment({
            "session_id": "sid-1", "operation_token": "op-1", "name": "hello.txt",
            "data_url": "data:text/plain;base64,SGVsbG8=",
        })
        self.assertEqual(result["size"], 5)
        self.assertEqual(result["sha256"], "185f8db32271fe25f561a6fc938b2e264306ec304eda518007d1764826381969")
        self.assertEqual(result["attachment_id"], result["sha256"])
        bridge._attachment_capability_preflight.assert_called_once_with("sid-1", "op-1", [result])
        bridge._multipart_request.assert_called_once_with(
            "/api/upload", "sid-1", "hello.txt", b"Hello", "text/plain",
        )

    def test_draft_readback_rejects_attachment_envelope_metadata_mismatch(self):
        attachment = {
            "schema_version": 1,
            "attachment_id": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
            "session_id": "sid-draft",
            "operation_token": "op-draft-attachment",
            "filename": "hello.txt",
            "mime": "text/plain",
            "size": 5,
            "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        }
        observed = dict(attachment, size=6)
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(side_effect=[
            {"operation_token": "op-draft-attachment", "files": [attachment]},
            {"session": {"composer_draft": {
                "operation_token": "op-draft-attachment", "files": [observed],
            }}},
        ])
        bridge._response = Mock()
        bridge._dispatch({"id": "draft-attachment", "method": "session.draft.save", "params": {
            "session_id": "sid-draft", "text": "see file", "files": [attachment],
            "operation_token": "op-draft-attachment",
        }})
        error = bridge._response.call_args.kwargs["error"]
        self.assertIsInstance(error, BridgeHttpError)
        self.assertEqual(error.status, 409)
        self.assertEqual(error.data["code"], "attachment_metadata_persistence_unconfirmed")
        self.assertFalse(error.data["delivery_uncertain"])

    def test_attachment_submit_runs_authoritative_capability_check_before_start(self):
        attachment = {
            "schema_version": 1,
            "attachment_id": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
            "session_id": "sid-1",
            "operation_token": "op-1",
            "filename": "hello.txt",
            "mime": "text/plain",
            "size": 5,
            "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        }
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(return_value={"session": {"session_id": "sid-1", "model": "test"}})
        with self.assertRaises(BridgeHttpError) as raised:
            bridge._submit({
                "session_id": "sid-1", "text": "see file", "operation_token": "op-1",
                "attachments": [attachment],
            })
        self.assertEqual(raised.exception.status, 503)
        self.assertEqual(raised.exception.data["code"], "attachment_capability_unavailable")
        self.assertFalse(raised.exception.data["delivery_uncertain"])
        self.assertEqual(bridge._request.call_count, 1)

    def test_attachment_capability_rejection_is_not_reclassified_as_uncertain_admission(self):
        attachment = {
            "schema_version": 1,
            "attachment_id": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
            "session_id": "sid-1", "operation_token": "op-1", "filename": "hello.txt",
            "mime": "text/plain", "size": 5,
            "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        }
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(return_value={"session": {"session_id": "sid-1", "model": "test"}})
        with self.assertRaises(BridgeHttpError) as raised:
            bridge._submit({"session_id": "sid-1", "text": "see file", "operation_token": "op-1", "attachments": [attachment]})
        self.assertFalse(raised.exception.data["delivery_uncertain"])

    def test_attachment_identity_is_bound_to_exact_session_and_operation(self):
        attachment = {
            "schema_version": 1,
            "attachment_id": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
            "session_id": "sid-other",
            "operation_token": "op-other",
            "filename": "hello.txt",
            "mime": "text/plain",
            "size": 5,
            "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        }
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(return_value={"session": {"session_id": "sid-1", "model": "test"}})
        with self.assertRaises(BridgeHttpError) as raised:
            bridge._submit({
                "session_id": "sid-1", "text": "see file", "operation_token": "op-1",
                "attachments": [attachment],
            })
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(raised.exception.data["code"], "attachment_binding_mismatch")
        self.assertFalse(raised.exception.data["delivery_uncertain"])
        self.assertEqual(bridge._request.call_count, 0)

    def test_attachment_active_stream_conflict_never_falls_back_to_text_only_steer(self):
        attachment = {
            "schema_version": 1,
            "attachment_id": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
            "session_id": "sid-1",
            "operation_token": "op-1",
            "filename": "hello.txt",
            "mime": "text/plain",
            "size": 5,
            "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        }
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._attachment_capability_preflight = Mock(return_value={"supported": True})
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1", "model": "test"}},
            BridgeHttpError(409, "session already has an active stream", {
                "error": "session already has an active stream", "active_stream_id": "stream-1",
            }),
        ])
        with self.assertRaises(BridgeHttpError):
            bridge._submit({
                "session_id": "sid-1", "text": "see file", "operation_token": "op-1",
                "attachments": [attachment],
            })
        self.assertEqual([item.args[1] for item in bridge._request.call_args_list], [
            "/api/session?session_id=sid-1&messages=0", "/api/chat/start",
        ])

    def test_duplicate_attachment_identity_is_rejected_before_admission(self):
        attachment = {
            "schema_version": 1,
            "attachment_id": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
            "session_id": "sid-1",
            "operation_token": "op-1",
            "filename": "hello.txt",
            "mime": "text/plain",
            "size": 5,
            "sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
        }
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock()
        with self.assertRaises(BridgeHttpError) as raised:
            bridge._submit({
                "session_id": "sid-1", "text": "see file", "operation_token": "op-1",
                "attachments": [attachment, dict(attachment)],
            })
        self.assertEqual(raised.exception.data["code"], "duplicate_attachment_identity")
        self.assertFalse(raised.exception.data["delivery_uncertain"])
        bridge._request.assert_not_called()

    def test_active_turn_is_steered_after_start_returns_conflict(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1", "model": "test"}},
            BridgeHttpError(409, "session already has an active stream", {
                "error": "session already has an active stream", "active_stream_id": "stream-1",
            }),
            {"accepted": True, "stream_id": "stream-1"},
        ])
        result = bridge._submit({"session_id": "sid-1", "text": "继续", "goal_continuation_id": "goal-1"})
        self.assertEqual(result, {"status": "steered", "stream_id": "stream-1"})
        self.assertEqual(bridge._request.call_args_list[2].args[1], "/api/chat/steer")
        self.assertEqual(bridge._request.call_args_list[2].args[2]["goal_continuation_id"], "goal-1")

    def test_session_create_and_close_own_the_persistent_session_stream(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-new", "messages": [], "message_count": 0}},
            {"ok": True},
        ])
        bridge._response = Mock()
        bridge._start_session_stream = Mock()
        bridge._stop_session_stream = Mock()
        bridge._dispatch({"id": "create", "method": "session.create", "params": {}})
        bridge._dispatch({"id": "close", "method": "session.close", "params": {"session_id": "sid-new"}})
        bridge._start_session_stream.assert_called_once_with("sid-new", known_count=0, request_id=1)
        bridge._stop_session_stream.assert_called_once_with("sid-new")

    def test_submit_preserves_explicit_empty_goal_continuation_for_ordinary_turns(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bodies = []
        def request(method, path, body=None):
            bodies.append((method, path, body))
            if path.startswith("/api/session?"):
                return {"session": {"session_id": "sid-1", "model": "test"}}
            return {"stream_id": "stream-empty"}
        bridge._request = request
        bridge._start_stream = Mock()
        result = bridge._submit({"session_id": "sid-1", "text": "ordinary", "goal_continuation_id": ""})
        self.assertEqual(result["status"], "streaming")
        start = next(body for method, path, body in bodies if path == "/api/chat/start")
        self.assertEqual(start["goal_continuation_id"], "")

    def test_submit_projects_pinned_stream_status_safe_owner_without_optional_tokens(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1", "model": "test"}},
            {"stream_id": "stream-1"},
            {"active": True, "stream_id": "stream-1", "journal": {
                "session_id": "sid-1", "run_id": "run-1",
                "terminal": False, "terminal_state": None,
            }},
        ])
        bridge._start_stream = Mock()
        result = bridge._submit({"session_id": "sid-1", "text": "hello"})
        self.assertEqual(result["stream_id"], "stream-1")
        self.assertEqual(result["journal_run_id"], "run-1")
        self.assertIsNone(result["journal_mirror_token"])
        self.assertIsNone(result["journal_execution_generation"])

    def test_submit_preserves_operation_token_with_exact_start_owner(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1", "model": "test"}},
            {"stream_id": "stream-1"},
            {"active": True, "stream_id": "stream-1", "journal": {
                "session_id": "sid-1", "run_id": "run-1",
                "terminal": False, "terminal_state": None,
            }},
        ])
        bridge._start_stream = Mock()
        result = bridge._submit({
            "session_id": "sid-1", "text": "hello", "operation_token": "op-1",
        })
        self.assertEqual(result["operation_token"], "op-1")
        self.assertEqual(result["journal_run_id"], "run-1")
        start = bridge._request.call_args_list[1].args[2]
        self.assertNotIn("operation_token", start)

    def test_steered_submit_preserves_operation_token_with_exact_owner(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1", "model": "test"}},
            BridgeHttpError(409, "session already has an active stream", {
                "error": "session already has an active stream", "active_stream_id": "stream-1",
            }),
            {"accepted": True, "stream_id": "stream-1"},
            {"active": True, "stream_id": "stream-1", "journal": {
                "session_id": "sid-1", "run_id": "run-1",
                "terminal": False, "terminal_state": None,
            }},
        ])
        result = bridge._submit({
            "session_id": "sid-1", "text": "hello", "operation_token": "op-1",
        })
        self.assertEqual(result["operation_token"], "op-1")
        self.assertEqual(result["stream_id"], "stream-1")
        self.assertEqual(result["journal_run_id"], "run-1")
        steer = bridge._request.call_args_list[2].args[2]
        self.assertNotIn("operation_token", steer)

    def test_uncertain_admission_rejects_missing_server_operation_token(self):
        session = {
            "active_stream_id": "stream-1",
            "pending_user_message": "same text",
            "runtime_journal": {
                "session_id": "sid-1", "run_id": "run-1", "stream_id": "stream-1",
            },
        }
        previous = {"session_id": "sid-1", "active_stream_id": None, "message_count": 0}
        self.assertFalse(_admission_matches_session(
            session,
            {"message": "same text", "goal_continuation_id": "", "operation_token": "op-1"},
            previous,
        ))

    def test_uncertain_admission_rejects_token_from_unrelated_nested_owner(self):
        session = {
            "active_stream_id": "stream-new",
            "pending_user_message": {
                "text": "same text", "operation_token": "op-1",
            },
            "runtime_journal": {
                "run_id": "new-run", "stream_id": "stream-new",
                "operation_token": "op-1",
            },
        }
        self.assertTrue(_admission_matches_session(session, {
            "message": "same text", "goal_continuation_id": "", "operation_token": "op-1",
        }))

        session = {
            "active_stream_id": "stream-new",
            "pending_user_message": {"text": "same text"},
            "runtime_journal": {"run_id": "new-run", "stream_id": "stream-new"},
            "composer_draft": {
                "text": "same text", "operation_token": "op-1",
                "runtime_journal": {"run_id": "old-run", "stream_id": "stream-old"},
            },
        }
        self.assertFalse(_admission_matches_session(session, {
            "message": "same text", "goal_continuation_id": "", "operation_token": "op-1",
        }))

    def test_uncertain_admission_rejects_token_under_a_deeper_nested_owner(self):
        session = {
            "active_stream_id": "stream-new",
            "pending_user_message": {"text": "same text"},
            "runtime_journal": {"run_id": "new-run", "stream_id": "stream-new"},
            "composer_draft": {
                "text": "same text", "operation_token": "op-1",
                "session": {"run_id": "old-run", "stream_id": "stream-old"},
            },
        }
        self.assertFalse(_admission_matches_session(session, {
            "message": "same text", "goal_continuation_id": "", "operation_token": "op-1",
        }))

    def test_submit_separates_local_journal_owner_from_gateway_prompt_owner(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1", "model": "test"}},
            {"stream_id": "stream-local"},
            {"active": True, "stream_id": "stream-local", "journal": {
                "session_id": "sid-1", "run_id": "journal-run-1",
                "terminal": False, "terminal_state": None,
            }},
        ])
        bridge._start_stream = Mock()
        result = bridge._submit({"session_id": "sid-1", "text": "hello"})
        self.assertEqual(result["stream_id"], "stream-local")
        self.assertEqual(result["journal_run_id"], "journal-run-1")
        self.assertNotIn("run_id", result)

        sent = []
        bridge._send = sent.append
        bridge._dispatch_sse(
            "approval",
            json.dumps({
                "session_id": "sid-1", "approval_id": "prompt-1",
                "run_id": "gateway-run-1", "_gateway_mirror_token": "gateway-mirror-1",
                "_gateway_execution_generation": 7, "command": "echo hi",
            }),
            "sid-1", "stream-local",
        )
        prompt = next(frame for frame in sent if frame.get("method") == "approval")
        self.assertEqual(prompt["params"]["run_id"], "gateway-run-1")
        self.assertEqual(prompt["params"]["mirror_token"], "gateway-mirror-1")
        self.assertEqual(prompt["params"]["stream_id"], "stream-local")

    def test_pinned_admission_recovery_accepts_stream_and_run_without_optional_tokens(self):
        session = {
            "active_stream_id": "stream-pinned",
            "pending_user_message": "possibly admitted",
            "runtime_journal": {
                "session_id": "sid-1",
                "run_id": "run-pinned",
                "stream_id": "stream-pinned",
            },
        }
        previous = {
            "session_id": "sid-1",
            "active_stream_id": None,
            "pending_user_message": None,
            "message_count": 0,
            "transcript_generation": 0,
            "composer_draft": {},
        }
        self.assertTrue(_admission_matches_session(session, {
            "message": "possibly admitted",
            "goal_continuation_id": "",
        }, previous))

    def test_admission_recovery_does_not_pair_a_run_only_journal_with_a_new_stream(self):
        session = {
            "session_id": "sid-1",
            "active_stream_id": "stream-new",
            "pending_user_message": "same text",
            "runtime_journal": {"run_id": "run-old", "terminal": False},
        }
        previous = {
            "session_id": "sid-1",
            "active_stream_id": None,
            "pending_user_message": None,
            "message_count": 2,
            "transcript_generation": 2,
            "composer_draft": {},
        }
        self.assertFalse(_admission_matches_session(session, {
            "message": "same text",
            "goal_continuation_id": "",
        }, previous))
        owner = _recovered_owner(session, "stream-new")
        self.assertNotEqual((owner.get("stream_id"), owner.get("run_id")),
                            ("stream-new", "run-old"))

    def test_submit_does_not_send_local_operation_token_to_pinned_start(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bodies = []

        def request(method, path, body=None):
            bodies.append((method, path, body))
            if path.startswith("/api/session?"):
                return {"session": {"session_id": "sid-1", "model": "test"}}
            return {"stream_id": "stream-local-token"}

        bridge._request = request
        bridge._start_stream = Mock()
        bridge._submit({"session_id": "sid-1", "text": "hello", "operation_token": "op-local"})
        start = next(body for method, path, body in bodies if path == "/api/chat/start")
        self.assertNotIn("operation_token", start)

    def test_gateway_prompt_conflicts_keep_correlation_for_retry_and_reconcile(self):
        for code in ("gateway_run_unavailable", "gateway_approval_in_progress"):
            with self.subTest(code=code):
                bridge = _GatewayBridge(types.SimpleNamespace(
                    server=types.SimpleNamespace(server_port=19123),
                    headers={"Cookie": "hermes_session=[REDACTED]"},
                ))
                events = []
                bridge._event = lambda event_type, session_id=None, payload=None: events.append(
                    (event_type, session_id, payload)
                )
                request_id = bridge._register_prompt(
                    "approval", {
                        "session_id": "sid-1", "approval_id": "approval-1",
                        "run_id": "run-1", "stream_id": "stream-1",
                    }
                )
                bridge._request = Mock(side_effect=BridgeHttpError(409, code, {
                    "code": code, "error": code,
                }))
                bridge._handle_server_response({"id": request_id, "result": {"choice": "once"}})
                self.assertIn(request_id, bridge.server_requests)
                self.assertEqual(events[-1][0], "prompt.error")
                self.assertTrue(events[-1][2]["retryable"])
                self.assertTrue(events[-1][2]["delivery_uncertain"])

    def test_stale_prompt_response_cancels_exact_stream_and_resolves_correlation(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        request_id = bridge._register_prompt("approval", {
            "session_id": "sid-1", "approval_id": "approval-old",
            "run_id": "run-old", "stream_id": "stream-old",
        })
        assert request_id is not None
        bridge._request = Mock(return_value={
            "ok": True, "cancelled": True, "stream_id": "stream-old",
        })
        bridge._handle_server_response({"id": request_id, "error": {
            "code": -32001, "message": "stale prompt owner",
        }})
        self.assertEqual(bridge._request.call_args.args[1], "/api/chat/cancel?stream_id=stream-old")
        self.assertNotIn(request_id, bridge.server_requests)
        self.assertEqual(events[-1][0], "prompt.resolved")
        self.assertEqual(events[-1][2]["cancel_state"], "cancelled")

    def test_stale_prompt_response_retains_retry_when_exact_cancel_is_uncertain(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        request_id = bridge._register_prompt("approval", {
            "session_id": "sid-1", "approval_id": "approval-old",
            "run_id": "run-old", "stream_id": "stream-old",
        })
        assert request_id is not None
        bridge._request = Mock(return_value={"ok": False, "cancelled": False})
        bridge._handle_server_response({"id": request_id, "error": {
            "code": -32001, "message": "stale prompt owner",
        }})
        self.assertIn(request_id, bridge.server_requests)
        self.assertNotIn(request_id, bridge.server_request_inflight)
        self.assertEqual(events[-1][0], "prompt.error")
        self.assertTrue(events[-1][2]["retryable"])
        self.assertTrue(events[-1][2]["delivery_uncertain"])
        self.assertEqual(events[-1][2]["cancel_state"], "unknown")

    def test_cancel_false_without_explicit_no_active_contract_is_delivery_uncertain(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(return_value={"ok": True, "cancelled": False})
        self.assertEqual(bridge._cancel_stream("stream-1"), "unknown")

    def test_cancel_stream_classifies_authoritative_fields_without_ok_wrapper(self):
        for reply, expected in (
            ({"cancelled": True}, "cancelled"),
            ({"status": "no_active_stream"}, "no_active"),
            ({"ok": False, "cancelled": True}, "cancelled"),
            ({"ok": False, "no_active_stream": True}, "no_active"),
        ):
            with self.subTest(reply=reply):
                bridge = _GatewayBridge(types.SimpleNamespace(
                    server=types.SimpleNamespace(server_port=19123), headers={}))
                bridge._request = Mock(return_value=reply)
                self.assertEqual(bridge._cancel_stream("stream-1"), expected)

    def test_session_projection_prefers_server_visible_message_count(self):
        result = _session_projection({"session": {
            "session_id": "sid-1", "messages": [{"role": "tool"}, {"role": "assistant"}],
            "message_count": 2, "visible_message_count": 1,
        }})
        self.assertEqual(result["message_count"], 1)

    def test_session_projection_keeps_canonical_identity_and_missing_field_semantics(self):
        projected = _session_projection({"session": {
            "session_id": "canonical-sid", "id": "legacy-id",
            "profile": "", "workspace": None,
        }})
        self.assertEqual(projected["session_id"], "canonical-sid")
        self.assertEqual(projected["stored_session_id"], "canonical-sid")
        self.assertEqual(projected["profile"], "")
        self.assertIsNone(projected["workspace"])

        explicit_null = _session_projection({"session": {
            "session_id": None, "id": "legacy-id", "profile": None,
        }})
        self.assertIsNone(explicit_null["session_id"])
        self.assertIsNone(explicit_null["stored_session_id"])
        self.assertIsNone(explicit_null["profile"])

        missing = _session_projection({"session": {"id": "fallback-id"}})
        self.assertEqual(missing["session_id"], "fallback-id")
        self.assertEqual(missing["stored_session_id"], "fallback-id")
        self.assertEqual(missing["profile"], "default")
        self.assertIsNone(missing["workspace"])

    def test_session_create_and_resume_fences_preserve_missing_authoritative_session_id(self):
        for method in ("session.create", "session.resume"):
            for observed_session_id in (None, "", "   "):
                with self.subTest(method=method, observed_session_id=observed_session_id):
                    bridge = _GatewayBridge(types.SimpleNamespace(
                        server=types.SimpleNamespace(server_port=19123),
                        headers={"Cookie": "hermes_session=[REDACTED]"},
                    ))
                    bridge._request = Mock(return_value={"session": {
                        "session_id": observed_session_id, "id": "legacy-id", "messages": [],
                    }})
                    bridge._response = Mock()
                    bridge._start_session_stream = Mock(return_value=False)
                    params = {"session_id": "requested-session"} if method == "session.resume" else {}

                    bridge._dispatch({"id": method, "method": method, "params": params})

                    result = bridge._response.call_args.args[1]
                    self.assertTrue(result["fenced"])
                    self.assertIs(result["session_id"], observed_session_id)
                    if method == "session.create":
                        self.assertIs(result["stored_session_id"], observed_session_id)
                        bridge._start_session_stream.assert_called_once_with(
                            observed_session_id, known_count=0, request_id=1,
                        )
                    else:
                        bridge._start_session_stream.assert_not_called()

    def test_session_create_forwards_explicit_empty_profile_and_workspace(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        bridge._request = Mock(return_value={"session": {
            "session_id": "created-session", "messages": [],
        }})
        bridge._start_session_stream = Mock(return_value=True)
        bridge._response = Mock()

        bridge._dispatch({
            "id": "create", "method": "session.create", "params": {
                "profile": None, "workspace": "", "prev_session_id": "previous-session",
            },
        })

        bridge._request.assert_called_once_with(
            "POST", "/api/session/new", {
                "worktree": False,
                "profile": None,
                "workspace": "",
                "prev_session_id": "previous-session",
            },
        )

    def test_nonterminal_journal_without_active_pointer_projects_running(self):
        for key in ("runtime_journal", "runtime_journal_snapshot"):
            with self.subTest(key=key):
                self.assertTrue(_session_projection({"session": {
                    "session_id": "sid-1", "active_stream_id": None,
                    "pending_user_message": None,
                    key: {"run_id": "old-run", "terminal": False},
                }})["running"])

    def test_nonterminal_journal_without_active_pointer_blocks_duplicate_submission(self):
        for key in ("runtime_journal", "runtime_journal_snapshot"):
            for journal in ({"run_id": "old-run", "terminal": False},
                            {"run_id": "old-run"},
                            {"identity": {"run_id": "old-run"},
                             "lifecycle": {"terminal": False}}):
                with self.subTest(key=key, journal=journal):
                    session = {"session_id": "sid-1", "active_stream_id": None,
                               "pending_user_message": None, key: journal}
                    bridge = _GatewayBridge(types.SimpleNamespace(
                        server=types.SimpleNamespace(server_port=19123), headers={}))
                    calls = []

                    def request(method, path, body=None):
                        calls.append((method, path, body))
                        if method == "GET" and path.startswith("/api/session?"):
                            return {"session": session}
                        return {"stream_id": "duplicate-stream"}

                    bridge._request = request
                    bridge._start_stream = Mock()
                    with self.assertRaises(BridgeHttpError) as raised:
                        bridge._submit({"session_id": "sid-1", "text": "do not duplicate"})
                    self.assertEqual(raised.exception.status, 409)
                    self.assertTrue(raised.exception.data["delivery_uncertain"])
                    self.assertEqual([method for method, _, _ in calls], ["GET"])
                    bridge._start_stream.assert_not_called()

    def test_terminal_journal_without_active_pointer_allows_a_new_submission(self):
        for key, journal in (
            ("runtime_journal", {"session_id": "sid-1", "run_id": "old-run",
                                 "terminal": True, "terminal_state": "completed"}),
            ("runtime_journal_snapshot", {"identity": {"run_id": "old-run"},
                                          "lifecycle": {"terminal": True}}),
        ):
            with self.subTest(key=key):
                session = {"session_id": "sid-1", "active_stream_id": None,
                           "pending_user_message": None, key: journal}
                self.assertFalse(_session_projection({"session": session})["running"])
                bridge = _GatewayBridge(types.SimpleNamespace(
                    server=types.SimpleNamespace(server_port=19123), headers={}))
                bridge._request = Mock(side_effect=[{"session": session},
                    {"stream_id": "fresh-stream"}, {"stream_id": "fresh-stream", "journal": {
                        "session_id": "sid-1", "run_id": "fresh-run", "terminal": False}}])
                bridge._start_stream = Mock()
                self.assertEqual(bridge._submit({"session_id": "sid-1", "text": "new attempt"})[
                    "stream_id"], "fresh-stream")
                self.assertEqual(bridge._request.call_args_list[1].args[:2],
                                 ("POST", "/api/chat/start"))
                bridge._start_stream.assert_called_once_with(
                    "sid-1", "fresh-stream", session_request_id=None,
                )

    def test_session_projection_keeps_terminal_journal_stream_identity(self):
        result = _session_projection({"session": {
            "session_id": "sid-1", "messages": [],
            "runtime_journal": {"run_id": "run-terminal", "terminal": True},
        }})
        self.assertEqual(result["runtime_journal"]["stream_id"], "run-terminal")

    def test_initial_admission_transport_loss_reattaches_or_preserves_uncertainty(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1", "model": "test"}},
            OSError("response socket closed after POST"),
            {"session": {"session_id": "sid-1", "active_stream_id": "stream-1",
                           "pending_user_message": {"text": "possibly admitted", "operation_token": "op-1"},
                           "runtime_journal": {"identity": {
                               "run_id": "run-1", "mirror_token": "mirror-1",
                               "stream_id": "stream-1", "execution_generation": "generation-1",
                           }}}},
        ])
        bridge._start_stream = Mock()
        result = bridge._submit({"session_id": "sid-1", "text": "possibly admitted", "operation_token": "op-1"})
        self.assertEqual(result["status"], "streaming")
        self.assertTrue(result["delivery_uncertain"])
        self.assertEqual(result["journal_run_id"], "run-1")
        self.assertEqual(result["journal_mirror_token"], "mirror-1")
        self.assertEqual(result["journal_execution_generation"], "generation-1")
        bridge._start_stream.assert_called_once_with(
            "sid-1", "stream-1", reset=True, session_request_id=None,
        )

        bridge = _GatewayBridge(handler)
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1", "model": "test"}},
            BridgeHttpError(503, "admission response unavailable"),
            {"session": {"session_id": "sid-1", "active_stream_id": "stream-2",
                           "pending_user_message": {"text": "possibly admitted", "operation_token": "op-2"},
                           "runtime_journal_snapshot": {"identity": {
                               "run_id": "run-2", "mirror_token": "mirror-2",
                               "stream_id": "stream-2", "execution_generation": "generation-2",
                           }}}},
        ])
        bridge._start_stream = Mock()
        result = bridge._submit({"session_id": "sid-1", "text": "possibly admitted", "operation_token": "op-2"})
        self.assertEqual(result["stream_id"], "stream-2")
        self.assertTrue(result["delivery_uncertain"])
        bridge._start_stream.assert_called_once_with(
            "sid-1", "stream-2", reset=True, session_request_id=None,
        )

        bridge = _GatewayBridge(handler)
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1", "model": "test"}},
            OSError("response socket closed before admission was known"),
            {"session": {"session_id": "sid-1", "messages": []}},
        ])
        with self.assertRaises(BridgeHttpError) as raised:
            bridge._submit({"session_id": "sid-1", "text": "retain me"})
        self.assertTrue(raised.exception.data["delivery_uncertain"])
        self.assertEqual(raised.exception.data["session_id"], "sid-1")

        bridge = _GatewayBridge(handler)
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1", "model": "test"}},
            OSError("response socket closed after admission"),
            {"session": {"session_id": "sid-1", "active_stream_id": "stream-other",
                           "pending_user_message": "different turn"}},
        ])
        bridge._start_stream = Mock()
        with self.assertRaises(BridgeHttpError) as raised:
            bridge._submit({"session_id": "sid-1", "text": "possibly admitted"})
        self.assertTrue(raised.exception.data["delivery_uncertain"])
        bridge._start_stream.assert_not_called()

    def test_uncertain_admission_uses_authoritative_pending_continuation(self):
        session = {
            "active_stream_id": "stream-1",
            "pending_user_message": {
                "text": "continue the goal",
                "goal_continuation_id": "goal-authoritative",
            },
            "composer_draft": {
                "text": "continue the goal",
                "goal_continuation_id": "stale-draft",
            },
            "runtime_journal_snapshot": {"identity": {
                "run_id": "run-1", "mirror_token": "mirror-1",
                "stream_id": "stream-1", "execution_generation": "generation-1",
            }},
        }
        self.assertTrue(_admission_matches_session(session, {
            "message": "continue the goal",
            "goal_continuation_id": "goal-authoritative",
            "run_id": "run-1", "mirror_token": "mirror-1",
            "stream_id": "stream-1", "execution_generation": "generation-1",
        }))
        self.assertFalse(_admission_matches_session(session, {
            "message": "continue the goal",
            "goal_continuation_id": "stale-draft",
            "run_id": "run-1", "mirror_token": "mirror-1",
            "stream_id": "stream-1", "execution_generation": "generation-1",
        }))

    def test_done_event_projects_nested_assistant_message(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        bridge._dispatch_sse(
            "done",
            json.dumps({"session": {"messages": [{"role": "assistant", "content": "nested answer"}]}}),
            "sid-1",
            "stream-1",
        )
        self.assertEqual(events[-1][2]["text"], "nested answer")

    def test_done_event_waits_for_stream_end_before_subscription_termination(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, payload)
        )
        self.assertFalse(bridge._dispatch_sse("done", '{"text":"done"}', "sid-1", "stream-1"))
        self.assertNotIn("stream_end", events[-1][1])
        self.assertNotIn("stream-1", bridge.stream_terminal)
        self.assertTrue(bridge._dispatch_sse("stream_end", '{"status":"complete"}', "sid-1", "stream-1"))
        self.assertEqual(events[-1][1]["stream_end"], True)

    def test_pending_steer_and_goal_continue_events_are_forwarded(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        self.assertFalse(bridge._dispatch_sse(
            "pending_steer_leftover", '{"text":"finish the correction"}', "sid-1", "stream-1"
        ))
        self.assertFalse(bridge._dispatch_sse(
            "goal_continue", '{"continuation_prompt":"continue","continuation_id":"goal-1"}', "sid-1", "stream-1"
        ))
        self.assertEqual([event[0] for event in events], ["pending_steer_leftover", "goal_continue"])
        self.assertEqual(events[0][2]["text"], "finish the correction")
        self.assertEqual(events[1][2]["continuation_id"], "goal-1")

    def test_lifecycle_sse_events_are_forwarded_without_loss(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        payloads = {
            "compressed": {
                "old_session_id": "sid-1", "new_session_id": "sid-next",
                "continuation_session_id": "sid-next", "message": "Compression finished",
            },
            "compressing": {"message": "Compressing context"},
            "context_status": {"prefill": {"status": "loaded", "label": "session recall"}},
            "runtime_model": {"model": "hermes-test", "provider": "test-provider"},
            "state_saved": {"kind": "memory", "action": "saved"},
            "server_turn_started": {"stream_id": "stream-1"},
            "session-updated": {"message_count": 3},
            "bg_task_complete": {"stream_id": "stream-1", "status": "succeeded"},
        }
        for event_name, payload in payloads.items():
            with self.subTest(event_name=event_name):
                self.assertFalse(bridge._dispatch_sse(
                    event_name, json.dumps(payload), "sid-1", "stream-1"
                ))
        self.assertEqual([event[0] for event in events], list(payloads))
        self.assertEqual(events[0][2]["new_session_id"], "sid-next")
        self.assertEqual(events[0][1], "sid-1")

    def test_cold_resume_uses_server_snapshot_cursor_for_active_stream(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(return_value={"session": {
            "session_id": "sid-1", "active_stream_id": "stream-1",
            "messages": [{"role": "assistant", "content": "already saved"}],
            "runtime_journal_snapshot": {"stream_id": "stream-1", "last_event_id": "stream-1:9"},
        }})
        bridge._response = Mock()
        bridge._start_stream = Mock()
        bridge._start_session_stream = Mock(return_value=True)
        bridge.session_stream_session_id = "sid-1"
        bridge.session_stream_installed_request_id = 1
        bridge._resume_pending_questions = Mock()
        bridge._dispatch({"id": "resume", "method": "session.resume", "params": {"session_id": "sid-1"}})
        token = _STREAM_EPOCHS["stream-1"]
        self.assertEqual(_STREAM_CURSORS["stream-1"], "stream-1:9")
        bridge._start_stream.assert_called_once_with(
            "sid-1", "stream-1", token=token, fresh=False, session_request_id=1,
        )
        bridge._start_session_stream.assert_called_once_with("sid-1", known_count=1, request_id=1)
        _STREAM_CURSORS.pop("stream-1", None)
        _STREAM_EPOCHS.pop("stream-1", None)
        _STREAM_OWNERS.pop("stream-1", None)

    def test_resume_recovers_pending_prompt_without_active_stream(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        bridge._request = Mock(return_value={"session": {"session_id": "sid-1", "messages": []}})
        bridge._response = Mock()
        bridge._start_stream = Mock()
        bridge._start_session_stream = Mock()
        bridge._resume_pending_questions = Mock()
        bridge.session_stream_session_id = "sid-1"
        bridge.session_stream_installed_request_id = 1
        bridge._dispatch({"id": "resume-1", "method": "session.resume", "params": {"session_id": "sid-1"}})
        bridge._resume_pending_questions.assert_called_once_with(
            "sid-1", None, None, session_request_id=1,
        )
        bridge._start_stream.assert_not_called()
        bridge._start_session_stream.assert_called_once_with("sid-1", known_count=0, request_id=1)

    def test_persistent_session_events_forward_server_turn_updates_and_background_completion(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        for event_name, payload in (
            ("server_turn_started", {"stream_id": "stream-a", "recovered": True}),
            ("session-updated", {"message_count": 4}),
            ("bg_task_complete", {"stream_id": "stream-a", "status": "succeeded"}),
        ):
            bridge._dispatch_session_sse(event_name, json.dumps(payload), "sid-a")
        self.assertEqual([row[0] for row in events], [
            "server_turn_started", "session-updated", "bg_task_complete",
        ])
        self.assertTrue(all(row[1] == "sid-a" for row in events))

    def test_terminal_prompt_error_dismisses_stale_prompt(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        request_id = bridge._register_prompt(
            "clarify", {"session_id": "sid-1", "clarify_id": "clarify-1"}
        )
        bridge._request = Mock(side_effect=BridgeHttpError(409, "expired"))
        bridge._handle_server_response({"id": request_id, "result": {"answer": "old"}})
        self.assertNotIn(request_id, bridge.server_requests)
        self.assertFalse(events[-1][2]["retryable"])

    def test_pending_prompt_recovery_retries_after_transient_failure(self):
        handler = types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        )
        bridge = _GatewayBridge(handler)
        sent = []
        setattr(bridge, "_send", sent.append)
        calls = {"approval": 0}
        pending = {"session_id": "sid-1", "approval_id": "approval-1"}

        def request(method, path, body=None):
            if path.startswith("/api/approval/pending"):
                calls["approval"] += 1
                if calls["approval"] == 1:
                    raise BridgeHttpError(503, "temporary")
                return {"pending": [pending]}
            if path.startswith("/api/clarify/pending"):
                return {"pending": []}
            raise AssertionError((method, path, body))

        class ImmediateTimer:
            def __init__(self, _delay, callback, args=()):
                self.callback = callback
                self.args = args
                self.daemon = False

            def start(self):
                self.callback(*self.args)

        bridge._request = request
        with patch("android_gateway_bridge.threading.Timer", ImmediateTimer):
            bridge._resume_pending_questions("sid-1")
        self.assertEqual(calls["approval"], 2)
        self.assertEqual(len([frame for frame in sent if frame.get("method") == "approval"]), 1)

    def test_pending_prompt_recovery_exhaustion_keeps_delivery_uncertain_and_retryable(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "hermes_session=[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        request_id = bridge._register_prompt(
            "approval", {"session_id": "sid-1", "approval_id": "approval-1"}
        )
        bridge._request = Mock(side_effect=BridgeHttpError(503, "unavailable"))
        bridge._resume_pending_kind("sid-1", "approval", "/api/approval/pending", 3)
        error = next(event[2] for event in events if event[0] == "prompt.error")
        self.assertEqual(error["request_id"], request_id)
        self.assertTrue(error["delivery_uncertain"])
        self.assertTrue(error["retryable"])
        self.assertIn(request_id, bridge.server_requests)

    def test_recovery_control_stops_subscription_without_cancelling_run(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        _STREAM_CURSORS["recovery-stream"] = "recovery-stream:1"
        body = b'event: apperror\ndata: {"type":"interrupted","recovery_control":true}\n\n'
        frames = []
        setattr(bridge, "_send", lambda frame: frames.append(frame))
        bridge._request = Mock(return_value={"ok": True})
        connection = Mock()
        connection.getresponse.side_effect = lambda: types.SimpleNamespace(
            status=200, readline=io.BytesIO(body).readline,
        )
        with patch("android_gateway_bridge.http.client.HTTPConnection", return_value=connection), \
                patch("android_gateway_bridge.time.sleep"):
            bridge._stream_worker("sid-1", "recovery-stream")
        self.assertEqual(connection.request.call_count, 1)
        self.assertEqual([frame["params"]["type"] for frame in frames], ["session.recovery"])
        bridge._request.assert_not_called()
        self.assertNotIn("recovery-stream", _STREAM_CURSORS)

    def test_failed_websocket_delivery_does_not_advance_cursor(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        _STREAM_CURSORS["unacked-stream"] = "unacked-stream:1"
        response = types.SimpleNamespace(status=200, readline=io.BytesIO(
            b'id: unacked-stream:2\nevent: token\ndata: {"text":"not delivered"}\n\n',
        ).readline)
        connection = Mock()
        connection.getresponse.return_value = response
        def failed_send(frame):
            bridge.closed.set()
            raise OSError("simulated half-open write")
        bridge._send = failed_send
        with patch("android_gateway_bridge.http.client.HTTPConnection", return_value=connection):
            bridge._stream_worker("sid-1", "unacked-stream")
        self.assertNotEqual(_STREAM_CURSORS.pop("unacked-stream", None), "unacked-stream:2")


    def test_send_treats_closed_buffer_value_error_as_disconnect(self):
        class ClosedBuffer:
            def write(self, _payload):
                return None

            def flush(self):
                raise ValueError("I/O operation on closed file")

        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123),
            headers={"Cookie": "[REDACTED]"},
            wfile=ClosedBuffer(),
        ))
        with self.assertRaises(ValueError):
            bridge._send({"jsonrpc": "2.0", "method": "event"})
        self.assertTrue(bridge.closed.is_set())

    def test_stream_worker_stops_cleanly_when_reconnect_notice_flush_closes(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        response = types.SimpleNamespace(status=200, readline=lambda: b"")
        connection = Mock()
        connection.getresponse.return_value = response
        bridge._event = Mock(side_effect=ValueError("I/O operation on closed file"))
        with patch("android_gateway_bridge.http.client.HTTPConnection", return_value=connection), \
                patch("android_gateway_bridge.time.sleep"):
            bridge._stream_worker("sid-1", "closed-notice-stream")
        self.assertNotIn("closed-notice-stream", bridge.stream_ids)


    def test_ack_can_arrive_during_delivery_after_pending_registration(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        token = bridge._claim_stream("ack-race-stream")
        self.addCleanup(_STREAM_OWNERS.pop, "ack-race-stream", None)
        self.addCleanup(_STREAM_EPOCHS.pop, "ack-race-stream", None)
        self.addCleanup(_STREAM_CURSORS.pop, "ack-race-stream", None)
        frames = []

        def send(frame):
            frames.append(frame)
            if frame.get("params", {}).get("type") == "message.delta":
                bridge._ack_stream({
                    "stream_id": "ack-race-stream",
                    "subscription_id": token,
                    "event_id": "ack-race-stream:1",
                })

        setattr(bridge, "_send", send)
        bridge._deliver_sse(
            "token", '{"text":"race"}', "sid-1", "ack-race-stream", token, "ack-race-stream:1",
        )
        self.assertEqual(_STREAM_CURSORS.get("ack-race-stream"), "ack-race-stream:1")

    def test_stream_operation_lock_registry_releases_after_last_user(self):
        with _stream_operation_lock("lock-lifecycle"):
            self.assertIn("lock-lifecycle", _STREAM_OPERATION_LOCKS)
        self.assertNotIn("lock-lifecycle", _STREAM_OPERATION_LOCKS)

    def test_cancel_failure_emits_recovery_not_false_terminal_completion(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        response = types.SimpleNamespace(status=200, readline=lambda: b"")
        connection = Mock()
        connection.getresponse.return_value = response
        bridge._request = Mock(side_effect=OSError("cancel unavailable"))
        with patch("android_gateway_bridge.http.client.HTTPConnection", return_value=connection), \
                patch("android_gateway_bridge.time.sleep"):
            bridge._stream_worker("sid-1", "uncertain-stream")
        self.assertEqual(events[-1][0], "session.recovery")
        self.assertTrue(events[-1][2]["delivery_uncertain"])
        self.assertFalse(any(event[0] == "message.complete" for event in events))

    def test_cancel_false_response_emits_recovery_not_false_terminal_completion(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        response = types.SimpleNamespace(status=200, readline=lambda: b"")
        connection = Mock()
        connection.getresponse.return_value = response
        bridge._request = Mock(return_value={"ok": True, "cancelled": False})
        with patch("android_gateway_bridge.http.client.HTTPConnection", return_value=connection), \
                patch("android_gateway_bridge.time.sleep"):
            bridge._stream_worker("sid-1", "cancel-false-stream")
        self.assertEqual(events[-1][0], "session.recovery")
        self.assertTrue(events[-1][2]["delivery_uncertain"])
        self.assertFalse(any(event[0] == "message.complete" for event in events))

    def test_confirmed_cancel_emits_an_explicit_terminal_completion(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        events = []
        bridge._event = lambda event_type, session_id=None, payload=None: events.append(
            (event_type, session_id, payload)
        )
        response = types.SimpleNamespace(status=200, readline=lambda: b"")
        connection = Mock()
        connection.getresponse.return_value = response
        bridge._request = Mock(return_value={"ok": True, "cancelled": True})
        with patch("android_gateway_bridge.http.client.HTTPConnection", return_value=connection), \
                patch("android_gateway_bridge.time.sleep"):
            bridge._stream_worker("sid-1", "cancelled-stream")
        self.assertEqual(events[-1][0], "message.complete")
        self.assertTrue(events[-1][2]["cancelled"])
        self.assertTrue(events[-1][2]["terminal"])
        self.assertTrue(events[-1][2]["stream_end"])
        self.assertEqual(events[-1][2]["status"], "interrupted")

    def test_non_active_conflicts_preserve_server_payload_and_never_steer(self):
        for payload in (
            {"error": "session rotated", "code": "session_rotated", "continuation_session_id": "next-sid"},
            {"error": "stale runtime", "code": "agent_runtime_stale", "retryable": True},
            {"error": "compression exhausted", "type": "compression_recovery_required"},
        ):
            with self.subTest(payload=payload):
                bridge = _GatewayBridge(types.SimpleNamespace(
                    server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
                ))
                bridge._csrf_token = Mock(return_value="csrf")
                replies = [
                    types.SimpleNamespace(status=200, read=lambda: b'{"session":{"session_id":"sid-1"}}'),
                    types.SimpleNamespace(status=409, read=lambda: json.dumps(payload).encode()),
                ]
                connection = Mock()
                connection.getresponse.side_effect = lambda: replies.pop(0) if len(replies) > 1 else replies[0]
                with patch("android_gateway_bridge.http.client.HTTPConnection", return_value=connection):
                    with self.assertRaises(BridgeHttpError) as raised:
                        bridge._submit({"session_id": "sid-1", "text": "keep draft"})
                self.assertEqual(raised.exception.data, payload)
                self.assertEqual(connection.request.call_count, 2)
                frames = []
                setattr(bridge, "_send", frames.append)
                bridge._response("submit-1", error=raised.exception)
                self.assertEqual(frames[-1]["error"]["data"], payload)

    def test_uncertain_steer_reports_delivery_and_active_stream_without_retry(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        conflict = BridgeHttpError(409, "session already has an active stream")
        conflict.data = {"error": str(conflict), "active_stream_id": "stream-1"}
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1"}}, conflict,
            {"accepted": False, "fallback": "gateway_steer_uncertain", "stream_id": "stream-1"},
        ])
        with self.assertRaises(BridgeHttpError) as raised:
            bridge._submit({"session_id": "sid-1", "text": "only once"})
        self.assertEqual(raised.exception.data["active_stream_id"], "stream-1")
        self.assertTrue(raised.exception.data["delivery_uncertain"])
        self.assertEqual(bridge._request.call_count, 3)

    def test_cursor_advances_only_for_a_delivered_current_owner_ack(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        sent = []
        setattr(bridge, "_send", sent.append)
        token = bridge._claim_stream("ack-stream", reset=True)
        self.addCleanup(_STREAM_OWNERS.pop, "ack-stream", None)
        self.addCleanup(_STREAM_EPOCHS.pop, "ack-stream", None)
        self.addCleanup(_STREAM_CURSORS.pop, "ack-stream", None)
        bridge._deliver_sse("token", '{"text":"one"}', "sid-1", "ack-stream", token, "ack-stream:1")
        self.assertNotIn("ack-stream", _STREAM_CURSORS)
        bridge._ack_stream({"stream_id": "ack-stream", "subscription_id": "foreign", "event_id": "ack-stream:1"})
        bridge._ack_stream({"stream_id": "ack-stream", "subscription_id": token, "event_id": "ack-stream:999"})
        self.assertNotIn("ack-stream", _STREAM_CURSORS)
        bridge._dispatch({"method": "stream.ack", "params": {
            "stream_id": "ack-stream", "subscription_id": token, "event_id": "ack-stream:1",
        }})
        self.assertEqual(_STREAM_CURSORS["ack-stream"], "ack-stream:1")

    def test_takeover_fences_old_delivery_ack_cancel_and_cleanup(self):
        for reuse_bridge in (False, True):
            with self.subTest(reuse_bridge=reuse_bridge):
                old = _GatewayBridge(types.SimpleNamespace(
                    server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
                ))
                new = old if reuse_bridge else _GatewayBridge(old.handler)
                old._event = Mock()
                new._event = Mock()
                old._request = Mock()
                first_token = old._claim_stream("takeover-stream", reset=True)
                old._deliver_sse("token", '{"text":"unacked"}', "sid-1", "takeover-stream", first_token, "takeover-stream:1")
                second_token = new._claim_stream("takeover-stream")
                new._event.reset_mock()
                self.assertTrue(old._deliver_sse("done", '{}', "sid-1", "takeover-stream", first_token, "takeover-stream:2"))
                old._ack_stream({"stream_id": "takeover-stream", "subscription_id": first_token, "event_id": "takeover-stream:1"})
                self.assertNotIn("takeover-stream", _STREAM_CURSORS)
                old._stream_worker("sid-1", "takeover-stream", first_token)
                self.assertEqual(_STREAM_OWNERS["takeover-stream"], (new, second_token))
                self.assertIn("takeover-stream", new.stream_ids)
                old._request.assert_not_called()
                new._event.assert_not_called()
                new._deliver_sse("token", '{"text":"replayed"}', "sid-1", "takeover-stream", second_token, "takeover-stream:1")
                new._ack_stream({"stream_id": "takeover-stream", "subscription_id": second_token, "event_id": "takeover-stream:1"})
                self.assertEqual(_STREAM_CURSORS["takeover-stream"], "takeover-stream:1")
                _STREAM_OWNERS.pop("takeover-stream", None)
                _STREAM_EPOCHS.pop("takeover-stream", None)
                _STREAM_CURSORS.pop("takeover-stream", None)

    def test_recovery_resumes_from_new_snapshot_not_unreplayable_cursor(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        bridge._request = Mock(return_value={"session": {
            "session_id": "sid-1", "active_stream_id": "stream-1", "messages": [],
            "runtime_journal_snapshot": {"stream_id": "stream-1", "last_event_id": "stream-1:50", "last_assistant_text": "saved"},
        }})
        bridge._response = Mock()
        bridge._start_stream = Mock()
        bridge._resume_pending_questions = Mock()
        bridge._dispatch({"id": "resume", "method": "session.resume", "params": {
            "session_id": "sid-1", "stream_id": "stream-1", "after_event_id": "stream-1:1", "recover_stream_id": "stream-1",
        }})
        token = _STREAM_EPOCHS["stream-1"]
        bridge._start_stream.assert_called_once_with(
            "sid-1", "stream-1", token=token, fresh=False, session_request_id=1,
        )
        self.assertEqual(_STREAM_CURSORS["stream-1"], "stream-1:50")
        _STREAM_CURSORS.pop("stream-1", None)
        _STREAM_EPOCHS.pop("stream-1", None)
        _STREAM_OWNERS.pop("stream-1", None)

    def test_gateway_queue_fallback_is_not_a_confirmed_delivery(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        conflict = BridgeHttpError(409, "busy", {
            "error": "session already has an active stream", "active_stream_id": "stream-1",
        })
        bridge._request = Mock(side_effect=[
            {"session": {"session_id": "sid-1"}}, conflict,
            {"accepted": False, "fallback": "gateway_steer_queued", "stream_id": "stream-1"},
        ])
        with self.assertRaises(BridgeHttpError) as raised:
            bridge._submit({"session_id": "sid-1", "text": "not yet queued"})
        self.assertEqual(raised.exception.data["fallback"], "gateway_steer_queued")
        self.assertFalse(raised.exception.data["delivery_uncertain"])

    def test_resume_retires_previous_worker_before_publishing_snapshot(self):
        bridge = _GatewayBridge(types.SimpleNamespace(
            server=types.SimpleNamespace(server_port=19123), headers={"Cookie": "[REDACTED]"},
        ))
        first = bridge._claim_stream("resume-order-stream")
        bridge._request = Mock(return_value={"session": {
            "session_id": "sid-1", "active_stream_id": "resume-order-stream", "messages": [],
        }})
        bridge._start_stream = Mock()
        bridge._resume_pending_questions = Mock()
        def response(request_id, result=None, error=None):
            self.assertFalse(bridge._owns_stream("resume-order-stream", first))
        bridge._response = response
        bridge._dispatch({"id": "r", "method": "session.resume", "params": {"session_id": "sid-1"}})
        bridge._start_stream.assert_called_once()
        _STREAM_OWNERS.pop("resume-order-stream", None)
        _STREAM_EPOCHS.pop("resume-order-stream", None)

    def test_sse_worker_has_close_timeout_cursor_and_reconnect_guards(self):
        source = Path(__file__).resolve().parents[1] / "scripts" / "android_gateway_bridge.py"
        text = source.read_text(encoding="utf-8")
        self.assertIn("max_reconnects = 3", text)
        self.assertIn("socket.timeout", text)
        self.assertIn("settimeout(15.0)", text)
        self.assertIn("/api/chat/cancel?stream_id=", text)
        self.assertIn('"cancelled": True', text)
        self.assertIn("self.handler.connection.settimeout(30.0)", text)
        self.assertIn("delivery_uncertain", text)
        self.assertIn('"type": "transport_uncertain"', text)
        self.assertIn('"session.recovery"', text)
        self.assertIn('stream_headers["Last-Event-ID"]', text)
        self.assertIn("_STREAM_CURSORS", text)
        self.assertIn("with _stream_operation_lock(stream_id):", text)
        self.assertIn("cancel_result.get(\"cancelled\") is True", text)
        self.assertNotIn("with _STREAM_CURSOR_LOCK:\n                            if not self._owns_stream(stream_id, token):\n                                return\n                            cancel_result = self._request", text)
        notice = text[text.index("                reconnects += 1"):text.index("                time.sleep", text.index("                reconnects += 1"))]
        self.assertLess(notice.index("notice_guard"), notice.index("_stream_operation_lock(stream_id)"))
        self.assertLess(notice.index("_stream_operation_lock(stream_id)"), notice.index("_STREAM_CURSOR_LOCK"))
        self.assertLess(notice.index("_STREAM_CURSOR_LOCK"), notice.index("_fenced_session_event"))

    def test_ui_keeps_prompt_cards_until_bridge_resolution(self):
        ui_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "android",
            "app",
            "src",
            "main",
            "assets",
            "ui",
            "app.js",
        )
        source = Path(ui_path).read_text(encoding="utf-8")
        self.assertNotIn("/api/ws?token=", source)
        self.assertIn("case 'prompt.resolved':", source)
        self.assertIn("case 'prompt.error':", source)
        self.assertIn("card.dataset.submitting = '';", source)
        self.assertIn("case 'session.recovery':", source)
        self.assertIn("recoverSessionFromStream", source)
        self.assertIn("path: dashboardReportedPath || pendingConsolePath || null", source)
        self.assertIn("/api/settings", source)
        self.assertIn("method: 'POST'", source)
        self.assertNotIn("/api/dashboard/themes", source)
        self.assertNotIn("/api/dashboard/theme", source)
        main_activity = Path(__file__).resolve().parents[1] / "android/app/src/main/java/io/github/hermesandroid/MainActivity.kt"
        activity_source = main_activity.read_text(encoding="utf-8")
        self.assertIn("sharedTextLock", activity_source)
        self.assertGreaterEqual(activity_source.count("synchronized(sharedTextLock)"), 3)
        start = source.index("function finishAsk")
        end = source.index("const APPROVAL_LABELS", start)
        self.assertNotIn("asks.delete(req.id)", source[start:end])


if __name__ == "__main__":
    unittest.main()
