"""Compatibility WebSocket for the Android shell over the pinned REST/SSE WebUI.

The Android shell deliberately uses a small JSON-RPC client so it can render a
native-friendly chat surface. The pinned WebUI itself exposes REST plus SSE,
not /api/ws. This module adds only the narrow adapter needed by that shell; it
does not replace or bypass the upstream WebUI routes.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager, nullcontext
import hashlib
import http.client
import json
import re
import socket
import struct
import threading
import time
import urllib.parse
import uuid
from typing import Any, cast


_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_SHELL_ORIGIN = "http://hermes.localhost:19123"
_CSRF_RE = re.compile(r"csrfToken\s*:\s*[\"']([^\"']+)[\"']")
_STREAM_CURSOR_LOCK = threading.RLock()
_STREAM_CURSORS: dict[str, str] = {}
_STREAM_OWNERS: dict[str, tuple[Any, str]] = {}
_STREAM_EPOCHS: dict[str, str] = {}
_STREAM_OPERATION_LOCKS: dict[str, tuple[threading.Lock, int]] = {}
_STREAM_HISTORY_LIMIT = 256
_OWNER_KEYS = ("run_id", "mirror_token", "stream_id", "execution_generation")
_SAFE_OWNER_KEYS = ("run_id", "stream_id")
_RETRYABLE_PROMPT_409_CODES = frozenset({
    "gateway_run_unavailable",
    "gateway_approval_in_progress",
})
_PROVIDER_AUTH_FAILURE_CODE = "provider_auth_terminal"
_PROVIDER_AUTH_FAILURE_MESSAGE = (
    "服务商认证失败（HTTP 401），已停止重试。请打开服务商设置检查配置后再试。"
)
_PROVIDER_AUTH_CODES = frozenset({
    "401", "auth_error", "authentication_error", "authentication_failed",
    "credential_error", "invalid_api_key", "invalid_api_token",
    "invalid_credentials", "provider_auth_terminal", "unauthorized",
    "unauthorised",
})
_PROVIDER_AUTH_ERROR_TEXT_RE = re.compile(
    r"(?:\bHTTP\s*401\b.*\b(?:authenticat|unauthori[sz]ed|api\s*key|credential|invalid\s+(?:api\s*)?(?:key|token))"
    r"|\b401\s+(?:unauthori[sz]ed)\b)",
    re.IGNORECASE,
)
_PROVIDER_AUTH_HTTP_401_RE = re.compile(
    r"(?:\bHTTP\s*401\b|\bunauthori[sz]ed\b.*\bHTTP\s*401\b)",
    re.IGNORECASE,
)
_PROVIDER_AUTH_AUXILIARY_EVENTS = frozenset({"title", "title_status"})
_PROVIDER_AUTH_PRIMARY_EVENTS = frozenset({"error", "apperror", "stream_end"})
_PROVIDER_AUTH_EVENTS = _PROVIDER_AUTH_AUXILIARY_EVENTS | _PROVIDER_AUTH_PRIMARY_EVENTS
_ATTACHMENT_SCHEMA_VERSION = 1
_ATTACHMENT_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _attachment_error(code: str, message: str, **details: Any) -> BridgeHttpError:
    details.update({"code": code, "delivery_uncertain": False})
    return BridgeHttpError(409, message, details)


def _canonical_attachment_envelope(
    attachment: dict[str, Any], *, session_id: str | None = None,
    operation_token: str | None = None,
) -> dict[str, Any]:
    if not isinstance(attachment, dict):
        raise _attachment_error("attachment_envelope_invalid", "attachment envelope is invalid")
    sid = str(session_id if session_id is not None else attachment.get("session_id") or "").strip()
    token = str(operation_token if operation_token is not None else attachment.get("operation_token") or "").strip()
    if not sid:
        raise _attachment_error("attachment_binding_invalid", "session_id is required")
    if not token:
        raise _attachment_error("attachment_binding_invalid", "operation_token is required")
    schema_version = attachment.get("schema_version")
    if type(schema_version) is not int or schema_version != _ATTACHMENT_SCHEMA_VERSION:
        raise _attachment_error("attachment_envelope_invalid", "unsupported attachment schema")
    filename = str(attachment.get("filename") or attachment.get("name") or "").strip()
    mime = str(attachment.get("mime") or "application/octet-stream").strip()
    sha256 = str(attachment.get("sha256") or "")
    attachment_id = str(attachment.get("attachment_id") or "")
    size = attachment.get("size")
    if not filename or not _ATTACHMENT_SHA256_RE.fullmatch(sha256) or attachment_id != sha256:
        raise _attachment_error("attachment_envelope_invalid", "attachment identity is invalid")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise _attachment_error("attachment_envelope_invalid", "attachment size is invalid")
    if str(attachment.get("session_id") or "").strip() != sid:
        raise _attachment_error("attachment_binding_mismatch", "attachment session binding mismatch")
    if str(attachment.get("operation_token") or "").strip() != token:
        raise _attachment_error("attachment_binding_mismatch", "attachment operation binding mismatch")
    return {
        "schema_version": _ATTACHMENT_SCHEMA_VERSION,
        "attachment_id": attachment_id,
        "session_id": sid,
        "operation_token": token,
        "filename": filename,
        "mime": mime,
        "size": size,
        "sha256": sha256,
    }


def _attachment_envelopes_equal(expected: list[Any], observed: list[Any], *, session_id: str, operation_token: str) -> bool:
    try:
        expected_canonical = [
            _canonical_attachment_envelope(item, session_id=session_id, operation_token=operation_token)
            for item in expected
        ]
        observed_canonical = [
            _canonical_attachment_envelope(item, session_id=session_id, operation_token=operation_token)
            for item in observed
        ]
    except (BridgeHttpError, ValueError):
        return False
    return expected_canonical == observed_canonical


class BridgeHttpError(RuntimeError):
    def __init__(self, status: int, message: str, data: Any = None):
        super().__init__(message)
        self.status = status
        self.data = data if isinstance(data, dict) else {}


def _http_status(payload: dict[str, Any]) -> int | None:
    for key in ("http_status", "status_code", "status"):
        value = payload.get(key)
        if isinstance(value, bool):
            continue
        try:
            status = int(value)
        except (TypeError, ValueError):
            continue
        if 100 <= status <= 599:
            return status
    for key in ("error", "failure", "exception"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            status = _http_status(nested)
            if status is not None:
                return status
    return None


def _is_provider_auth_failure(payload: dict[str, Any], event_name: str | None = None) -> bool:
    if _http_status(payload) == 401:
        return True
    for key in ("status", "code", "error_code", "failure_code", "reason_code"):
        value = payload.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value == 401:
            return True
        if isinstance(value, str):
            normalized = re.sub(r"[\s-]+", "_", value.strip().lower())
            if normalized in _PROVIDER_AUTH_CODES:
                return True
    for key in ("error", "failure", "exception"):
        value = payload.get(key)
        if isinstance(value, str):
            if _PROVIDER_AUTH_ERROR_TEXT_RE.search(value):
                return True
            if event_name in _PROVIDER_AUTH_PRIMARY_EVENTS and _PROVIDER_AUTH_HTTP_401_RE.search(value):
                return True
        if (
            event_name in _PROVIDER_AUTH_AUXILIARY_EVENTS
            and isinstance(value, str)
            and re.search(r"\bHTTP\s*401\b", value, re.IGNORECASE)
        ):
            return True
        if isinstance(value, dict):
            if _http_status(value) == 401:
                return True
            for nested_key in ("status", "code", "error_code", "failure_code", "reason_code"):
                nested = value.get(nested_key)
                if isinstance(nested, bool):
                    continue
                if isinstance(nested, int) and nested == 401:
                    return True
                if isinstance(nested, str):
                    normalized = re.sub(r"[\s-]+", "_", nested.strip().lower())
                    if normalized in _PROVIDER_AUTH_CODES:
                        return True
            for nested_key in ("error", "failure", "exception", "message"):
                nested = value.get(nested_key)
                if isinstance(nested, str):
                    if _PROVIDER_AUTH_ERROR_TEXT_RE.search(nested):
                        return True
                    if event_name in _PROVIDER_AUTH_PRIMARY_EVENTS and _PROVIDER_AUTH_HTTP_401_RE.search(nested):
                        return True
    message = payload.get("message")
    if (
        event_name in _PROVIDER_AUTH_PRIMARY_EVENTS
        and isinstance(message, str)
        and (
            _PROVIDER_AUTH_ERROR_TEXT_RE.search(message)
            or _PROVIDER_AUTH_HTTP_401_RE.search(message)
        )
    ):
        return True
    return False


def _provider_auth_scope(event_name: str, payload: dict[str, Any]) -> str:
    if event_name in _PROVIDER_AUTH_AUXILIARY_EVENTS:
        return "auxiliary_title"
    for key in ("scope", "source", "kind", "operation"):
        value = str(payload.get(key) or "").strip().lower()
        if value in {"title", "title_generation", "auxiliary_title", "auxiliary"}:
            return "auxiliary_title"
    return "primary"


def _provider_auth_event_payload(scope: str, *, suppressed: bool = False) -> dict[str, Any]:
    return {
        "code": _PROVIDER_AUTH_FAILURE_CODE,
        "http_status": 401,
        "provider_auth_failure": True,
        "terminal": True,
        "retryable": False,
        "setup_required": True,
        "status": "error",
        "stream_end": True,
        "scope": scope,
        "suppressed": suppressed,
        "message": _PROVIDER_AUTH_FAILURE_MESSAGE,
    }


class _StaleStreamDelivery(RuntimeError):
    """Raised when a replaced stream owner tries to write an SSE event."""


@contextmanager
def _stream_operation_lock(stream_id: str):
    with _STREAM_CURSOR_LOCK:
        entry = _STREAM_OPERATION_LOCKS.get(stream_id)
        lock = entry[0] if entry else threading.Lock()
        _STREAM_OPERATION_LOCKS[stream_id] = (lock, (entry[1] if entry else 0) + 1)
    try:
        with lock:
            yield
    finally:
        with _STREAM_CURSOR_LOCK:
            current = _STREAM_OPERATION_LOCKS.get(stream_id)
            if current and current[0] is lock:
                refs = current[1] - 1
                if refs <= 0:
                    _STREAM_OPERATION_LOCKS.pop(stream_id, None)
                else:
                    _STREAM_OPERATION_LOCKS[stream_id] = (lock, refs)


def _stream_owner_is_active_locked(stream_id: str) -> bool:
    owner = _STREAM_OWNERS.get(stream_id)
    if owner is None:
        return False
    closed = getattr(owner[0], "closed", None)
    return not (closed is not None and closed.is_set())


def _trim_inactive_stream_history_locked() -> None:
    while len(_STREAM_EPOCHS) > _STREAM_HISTORY_LIMIT:
        oldest = next((sid for sid in _STREAM_EPOCHS if not _stream_owner_is_active_locked(sid)), None)
        if oldest is None:
            break
        _STREAM_EPOCHS.pop(oldest, None)
        _STREAM_CURSORS.pop(oldest, None)
        _STREAM_OWNERS.pop(oldest, None)
    while len(_STREAM_CURSORS) > _STREAM_HISTORY_LIMIT:
        oldest = next((sid for sid in _STREAM_CURSORS if not _stream_owner_is_active_locked(sid)), None)
        if oldest is None:
            break
        _STREAM_CURSORS.pop(oldest, None)


def _json_body(body: bytes) -> Any:
    if not body:
        return {}
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"text": body.decode("utf-8", "replace")}


def _session_projection(raw: Any) -> dict[str, Any]:
    session = raw.get("session", raw) if isinstance(raw, dict) else {}
    if not isinstance(session, dict):
        session = {}
    messages = session.get("messages") or []
    visible_count = session.get("visible_message_count")
    if not isinstance(visible_count, int) or isinstance(visible_count, bool):
        visible_count = session.get("message_count")
    if not isinstance(visible_count, int) or isinstance(visible_count, bool):
        visible_count = len(messages)
    sid = session.get("session_id") if "session_id" in session else session.get("id")
    profile = session.get("profile") if "profile" in session else "default"
    info = {
        "model": session.get("model") or "",
        "provider": session.get("model_provider") or session.get("provider") or "",
        "title": session.get("title") or "",
    }
    runtime_snapshot = session.get("runtime_journal_snapshot")
    runtime_journal = session.get("runtime_journal")
    if isinstance(runtime_journal, dict):
        runtime_journal = dict(runtime_journal)
        if runtime_journal.get("run_id") and not runtime_journal.get("stream_id"):
            # The pinned journal uses run_id as the stream filename/identity;
            # retain it after active_stream_id has been cleared.
            runtime_journal["stream_id"] = runtime_journal["run_id"]
    else:
        runtime_journal = None
    if isinstance(runtime_snapshot, dict):
        runtime_snapshot = dict(runtime_snapshot)
        if runtime_snapshot.get("run_id") and not runtime_snapshot.get("stream_id"):
            runtime_snapshot["stream_id"] = runtime_snapshot["run_id"]
    continuation_session_id = session.get("continuation_session_id")
    if not continuation_session_id and isinstance(runtime_snapshot, dict):
        continuation_session_id = runtime_snapshot.get("continuation_session_id")
    if not continuation_session_id and isinstance(raw, dict):
        continuation_session_id = raw.get("continuation_session_id")
    return {
        "session_id": sid,
        "stored_session_id": sid,
        "message_count": visible_count,
        "messages": messages,
        "info": info,
        "title": session.get("title") or "",
        "model": session.get("model") or "",
        "model_provider": session.get("model_provider") or "",
        "workspace": session.get("workspace"),
        "profile": profile,
        "running": not _session_was_idle(session),
        "active_stream_id": session.get("active_stream_id"),
        "pending_user_message": session.get("pending_user_message"),
        "composer_draft": dict(session.get("composer_draft") or {})
        if isinstance(session.get("composer_draft"), dict) else {},
        "continuation_session_id": continuation_session_id,
        "runtime_journal": runtime_journal,
        "runtime_journal_snapshot": runtime_snapshot,
    }


def _authoritative_session_id(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value


def _session_has_nonterminal_journal(session: dict[str, Any] | None) -> bool:
    if not isinstance(session, dict):
        return False
    for key in ("runtime_journal", "runtime_journal_snapshot"):
        journal = session.get(key)
        if not isinstance(journal, dict):
            continue
        lifecycle = journal.get("lifecycle")
        terminal = journal.get("terminal")
        if terminal is not True and not (
            terminal is None and isinstance(lifecycle, dict) and lifecycle.get("terminal") is True
        ):
            return True
    return False


def _session_was_idle(session: dict[str, Any] | None) -> bool:
    if not isinstance(session, dict):
        return False
    if session.get("active_stream_id") not in (None, ""):
        return False
    if session.get("pending_user_message") not in (None, ""):
        return False
    if session.get("busy") is True:
        return False
    if _session_has_nonterminal_journal(session):
        return False
    return True


def _admission_matches_session(
    session: dict[str, Any],
    body: dict[str, Any],
    previous_session: dict[str, Any] | None = None,
) -> bool:
    pending = session.get("pending_user_message")
    pending_text = (
        pending.get("text") or pending.get("message")
        if isinstance(pending, dict) else pending
    )
    pending_goal = pending.get("goal_continuation_id") if isinstance(pending, dict) else None
    if pending_text != body.get("message"):
        return False
    draft = session.get("composer_draft")
    if pending_goal is None and isinstance(draft, dict) and draft.get("text") == body.get("message"):
        pending_goal = draft.get("goal_continuation_id")
    expected_goal = body.get("goal_continuation_id", "")
    if str(pending_goal or "") != str(expected_goal or ""):
        return False
    active = session.get("active_stream_id")
    if active in (None, ""):
        return False
    operation_token = _operation_token(body)
    if operation_token is not None:
        observed_token, token_source = _admission_operation_token(session)
        # A cancellation-capable UI handoff cannot recover from prompt text,
        # continuation and session ownership alone. The pinned server omits
        # this Android-local token, so absence is an ambiguity, not a match.
        if observed_token is None or token_source is None:
            return False
        if token_source is not pending and token_source is not draft:
            return False
        owner = _recovered_owner(session, str(active))
        token_owner = _prompt_owner_tuple(token_source)
        if token_owner["stream_id"] not in (None, "", str(active)):
            return False
        if not _operation_token_source_matches_stream(token_source, str(active)):
            return False
        if any(
            token_owner[key] not in (None, "") and owner[key] not in (None, "")
            and str(token_owner[key]) != str(owner[key])
            for key in ("run_id", "mirror_token", "execution_generation")
        ):
            return False
        return observed_token == operation_token and _owner_is_safe(owner)
    observed = _recovered_owner(session, str(active))
    expected = _prompt_owner_tuple(body)
    if _owner_is_safe(expected):
        return _owner_matches(expected, observed)
    return _session_was_idle(previous_session) and _owner_is_safe(observed)


def _owner_is_safe(owner: dict[str, Any]) -> bool:
    """The pinned endpoint guarantees stream_id + run_id, not extensions."""
    return all(owner.get(key) not in (None, "") for key in _SAFE_OWNER_KEYS)


def _owner_is_complete(owner: dict[str, Any]) -> bool:
    return all(owner.get(key) not in (None, "") for key in _OWNER_KEYS)


def _owner_matches(expected: dict[str, Any], observed: dict[str, Any]) -> bool:
    if not _owner_is_safe(expected) or not _owner_is_safe(observed):
        return False
    if any(str(expected[key]) != str(observed[key]) for key in _SAFE_OWNER_KEYS):
        return False
    # Optional owner extensions strengthen the comparison when both sides
    # expose them, but are absent from the pinned journal status projection.
    return all(
        expected[key] in (None, "")
        or observed[key] in (None, "")
        or str(expected[key]) == str(observed[key])
        for key in ("mirror_token", "execution_generation")
    )


def _remote_owner_fields(owner: dict[str, Any]) -> dict[str, Any]:
    """Return only the pinned approval/clarify relay owner pair."""
    if owner["run_id"] in (None, "") or owner["mirror_token"] in (None, ""):
        return {}
    return {"run_id": owner["run_id"], "mirror_token": owner["mirror_token"]}


def _operation_token(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    for key in ("operation_token", "operationToken", "_gateway_operation_token"):
        value = payload.get(key)
        if value is not None:
            token = str(value).strip()
            if token:
                return token
    return None


def _admission_operation_token(session: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    pending = session.get("pending_user_message")
    draft = session.get("composer_draft")
    for source in (pending, draft):
        if not isinstance(source, dict):
            continue
        token = _operation_token(source)
        if token is not None:
            return token, source
    return None, None


def _operation_token_source_matches_stream(source: dict[str, Any], stream_id: str) -> bool:
    # Every owner source nested anywhere under the token's own record must agree
    # with the active stream. Reusing the recovery traversal keeps this check and
    # _recovered_owner on the same key set, so a foreign owner cannot survive in a
    # nested record that the narrower list did not name.
    for nested in _owner_sources(source):
        owner = _prompt_owner_tuple(nested)
        if owner["stream_id"] not in (None, "", str(stream_id)):
            return False
    return True


def _owner_sources(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    sources: list[dict[str, Any]] = [payload]
    index = 0
    while index < len(sources):
        source = sources[index]
        index += 1
        for key in (
            "runtime_journal", "runtime_journal_snapshot", "journal",
            "identity", "owner", "run_identity", "runIdentity",
            "anchor_activity_scene", "lifecycle", "draft", "composer_draft", "session",
        ):
            nested = source.get(key)
            if isinstance(nested, dict) and nested not in sources:
                sources.append(nested)
    return sources


def _operation_token_from_sources(payload: Any) -> str | None:
    for source in _owner_sources(payload):
        token = _operation_token(source)
        if token is not None:
            return token
    return None


def _recovered_owner(session: dict[str, Any], stream_id: str) -> dict[str, Any]:
    recovered = {"stream_id": str(stream_id)}
    partial = dict(recovered)
    root_stream_id = _prompt_owner_tuple(session).get("stream_id")
    for source in _owner_sources(session):
        # A pinned run-journal summary may expose only run_id; its journal
        # filename is the stream identity. A top-level stream_id from a stream
        # status response is authoritative and may pair with its nested run_id.
        owner = _prompt_owner_tuple(source)
        if owner["stream_id"] in (None, "") and owner["run_id"] not in (None, ""):
            owner["stream_id"] = str(stream_id) if root_stream_id == str(stream_id) else owner["run_id"]
        if owner["stream_id"] not in (None, "", str(stream_id)):
            continue
        if _owner_is_safe(owner):
            result = dict(owner)
            token = _operation_token(source)
            if token is not None:
                result["operation_token"] = token
            return result
        for key in _OWNER_KEYS:
            if partial.get(key) in (None, "") and owner.get(key) not in (None, ""):
                partial[key] = owner[key]
    token = _operation_token(session.get("pending_user_message")) \
        or _operation_token(session.get("composer_draft")) \
        or _operation_token(session)
    if token is not None:
        partial["operation_token"] = token
    return partial


def _ws_frame(payload: bytes, opcode: int = 1) -> bytes:
    first = 0x80 | (opcode & 0x0F)
    length = len(payload)
    if length < 126:
        return bytes((first, length)) + payload
    if length < 65536:
        return bytes((first, 126)) + struct.pack(">H", length) + payload
    return bytes((first, 127)) + struct.pack(">Q", length) + payload


def _read_exact(stream, count: int) -> bytes:
    data = bytearray()
    while len(data) < count:
        chunk = stream.read(count - len(data))
        if not chunk:
            raise ConnectionError("websocket closed")
        data.extend(chunk)
    return bytes(data)


def _read_ws_frame(stream) -> tuple[bool, int, bytes]:
    first, second = _read_exact(stream, 2)
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    length = second & 0x7F
    if length == 126:
        length = struct.unpack(">H", _read_exact(stream, 2))[0]
    elif length == 127:
        length = struct.unpack(">Q", _read_exact(stream, 8))[0]
    mask = _read_exact(stream, 4) if second & 0x80 else b"\0\0\0\0"
    data = bytearray(_read_exact(stream, length))
    for index in range(length):
        data[index] ^= mask[index % 4]
    return fin, opcode, bytes(data)


def _write_response(handler, status: int, text: str) -> None:
    body = text.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def _prompt_owner_tuple(payload: dict[str, Any], stream_id: str | None = None) -> dict[str, Any]:
    """Return the server-owned run tuple used for prompt correlation.

    Approval/clarification IDs are only unique inside one gateway run.  Keep the
    complete owner tuple in the correlation material and response payload so a
    late response cannot settle a newer run that reused the same stable ID.
    """
    run_id = payload.get("run_id") or payload.get("runId") or payload.get("_gateway_run_id")
    mirror_token = (
        payload.get("mirror_token")
        or payload.get("_gateway_mirror_token")
        or payload.get("mirrorToken")
    )
    owner_stream_id = payload.get("stream_id") or payload.get("streamId") or stream_id
    generation = payload.get("execution_generation")
    if generation is None:
        generation = payload.get("_gateway_execution_generation")
    if generation is None:
        generation = payload.get("generation")
    return {
        "run_id": str(run_id) if run_id not in (None, "") else None,
        "mirror_token": str(mirror_token) if mirror_token not in (None, "") else None,
        "stream_id": str(owner_stream_id) if owner_stream_id not in (None, "") else None,
        "execution_generation": generation,
    }


def _normalize_prompt_owner(payload: dict[str, Any], stream_id: str | None = None) -> dict[str, Any]:
    normalized = dict(payload)
    owner = _prompt_owner_tuple(normalized, stream_id)
    for key in _OWNER_KEYS:
        value = owner[key]
        if value not in (None, ""):
            normalized[key] = value
        else:
            # Keep the pinned local prompt shape intact.  A missing run_id is
            # not an invitation to manufacture one from stream_id.
            normalized.pop(key, None)
    return normalized


def _is_stream_scoped_prompt(kind: str, payload: dict[str, Any]) -> bool:
    owner = _prompt_owner_tuple(payload)
    return (
        kind in {"approval", "clarify"}
        and owner["stream_id"] not in (None, "")
        and owner["run_id"] in (None, "")
        and owner["mirror_token"] in (None, "")
    )


def _prompt_identity(kind: str, payload: dict[str, Any], stream_id: str | None = None) -> str:
    """Return a stable identity bound to one server-owned run tuple."""
    session_id = str(payload.get("session_id") or "")
    owner = _prompt_owner_tuple(payload, stream_id)
    stable_id = (
        payload.get("approval_id")
        or payload.get("clarify_id")
        or payload.get("prompt_id")
        or payload.get("request_id")
        or payload.get("id")
    )
    if stable_id:
        material: dict[str, Any] = {"kind": kind, "session_id": session_id, "id": str(stable_id)}
    else:
        material = {
            "kind": kind,
            "session_id": session_id,
            "question": payload.get("question"),
            "description": payload.get("description"),
            "questions": payload.get("questions"),
            "choices": payload.get("choices") or payload.get("choices_offered"),
            "multi_select": payload.get("multi_select"),
            "run_id": owner["run_id"],
        }
    material["owner"] = owner
    canonical = json.dumps(material, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _clarify_answer(result: dict[str, Any]) -> str:
    """Convert the Android JSON-RPC clarify result to the REST string contract."""
    answers = result.get("answers")
    if isinstance(answers, dict):
        payload = {"answers": answers, "outcome": result.get("outcome") or "submitted"}
        if result.get("notice"):
            payload["notice"] = str(result["notice"])
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    answer = result.get("answer")
    if answer is None:
        answer = result.get("response")
    if isinstance(answer, (dict, list)):
        answer = json.dumps(answer, ensure_ascii=False, separators=(",", ":"))
    return str(answer or "").strip() or "跳过"


def _validate_prompt_owner(requester, payload: dict[str, Any], kind: str) -> None:
    """Reject a prompt answer when the current server owner changed."""
    if kind not in {"approval", "clarify"}:
        raise ValueError(f"unsupported prompt kind: {kind}")
    owner = _prompt_owner_tuple(payload)
    session_id = str(payload.get("session_id") or "")
    prompt_id = str(payload.get(f"{kind}_id") or payload.get("id") or "")
    if not session_id or not prompt_id:
        raise BridgeHttpError(409, f"{kind} owner is incomplete", {"stale_owner": True})
    stream_scoped = payload.get("_gateway_stream_scoped_prompt") is True
    if not _owner_is_safe(owner) and not (
        stream_scoped and owner["stream_id"] not in (None, "") and owner["run_id"] in (None, "")
    ):
        raise BridgeHttpError(409, f"{kind} owner is incomplete", {"stale_owner": True})
    session_data = requester._request(
        "GET", "/api/session?session_id=" + urllib.parse.quote(session_id) + "&messages=0",
    )
    session = session_data.get("session", session_data) if isinstance(session_data, dict) else {}
    if not isinstance(session, dict):
        return
    active_stream = str(session.get("active_stream_id") or "")
    if owner["stream_id"] and active_stream and active_stream != owner["stream_id"]:
        raise BridgeHttpError(409, f"{kind} owner changed", {"stale_owner": True})

    pending = requester._request(
        "GET", f"/api/{kind}/pending?session_id=" + urllib.parse.quote(session_id),
    )
    if not isinstance(pending, dict) or "pending" not in pending:
        if stream_scoped:
            raise BridgeHttpError(409, f"{kind} owner is incomplete", {"stale_owner": True})
        return
    rows = pending.get("pending")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        rows = []
    matches = [
        row for row in rows
        if isinstance(row, dict)
        and str(row.get(f"{kind}_id") or row.get("id") or "") == prompt_id
    ]
    if not matches:
        raise BridgeHttpError(409, f"{kind} is no longer pending", {"stale_owner": True})
    observed = _prompt_owner_tuple(matches[0])
    if stream_scoped:
        if observed["run_id"] not in (None, "") or observed["mirror_token"] not in (None, ""):
            raise BridgeHttpError(409, f"{kind} owner changed", {"stale_owner": True})
        if observed["stream_id"] != owner["stream_id"]:
            raise BridgeHttpError(409, f"{kind} owner changed", {"stale_owner": True})
        return
    for key in _SAFE_OWNER_KEYS:
        expected = owner[key]
        actual = observed[key]
        if actual in (None, "") or str(expected) != str(actual):
            raise BridgeHttpError(409, f"{kind} owner changed", {"stale_owner": True})
    for key in ("mirror_token", "execution_generation"):
        expected = owner[key]
        actual = observed[key]
        if expected not in (None, "") and actual not in (None, "") and str(expected) != str(actual):
            raise BridgeHttpError(409, f"{kind} owner changed", {"stale_owner": True})


def _validate_clarify_owner(requester, payload: dict[str, Any]) -> None:
    _validate_prompt_owner(requester, payload, "clarify")


def _done_text(payload: dict[str, Any]) -> str:
    """Project the pinned server's nested completion/session shape to Android text."""
    for key in ("text", "final_response", "response"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    session = payload.get("session")
    messages = session.get("messages") if isinstance(session, dict) else None
    if isinstance(messages, list):
        for message in reversed(messages):
            if not isinstance(message, dict):
                continue
            if str(message.get("role") or "").lower() not in {"assistant", "gpt", "model"}:
                continue
            value = message.get("content") or message.get("text") or message.get("message")
            if isinstance(value, str) and value.strip():
                return value
            if isinstance(value, list):
                parts = []
                for item in value:
                    if isinstance(item, str):
                        parts.append(item)
                    elif isinstance(item, dict):
                        part = item.get("text") or item.get("content") or item.get("value")
                        if isinstance(part, str):
                            parts.append(part)
                text = "".join(parts).strip()
                if text:
                    return text
    return ""


class _GatewayBridge:
    def __init__(self, handler):
        self.handler = handler
        self.port = int(handler.server.server_port)
        self.cookie = handler.headers.get("Cookie", "")
        self.send_lock = threading.Lock()
        self.closed = threading.Event()
        self.csrf: str | None = None
        self.server_requests: dict[str, tuple[str, dict[str, Any], str]] = {}
        self.server_request_inflight: set[str] = set()
        self.server_request_lock = threading.Lock()
        self.stream_ids: set[str] = set()
        self.stream_terminal: set[str] = set()
        self.stream_lock = threading.Lock()
        self.early_server_responses: dict[str, dict[str, Any]] = {}
        self.prompt_keys: dict[str, str] = {}
        self.stream_tokens: dict[str, str] = {}
        self.stream_pending: dict[str, list[str]] = {}
        self.stream_connections: dict[str, http.client.HTTPConnection] = {}
        # Per-turn owners claimed while a session request is current. Session
        # replacement retires these exact fenced owners before installing the
        # successor, so an old request cannot leave a live worker behind.
        self.stream_session_fences: dict[str, tuple[str, int]] = {}
        self.stream_delivery = threading.local()
        self.session_stream_lock = threading.RLock()
        self.session_stream_tokens: dict[str, str] = {}
        self.session_stream_owner_generations: dict[str, int] = {}
        self.session_stream_generation = 0
        self.session_stream_request_id = 0
        self.session_stream_installed_request_id = 0
        self.session_stream_connections: dict[str, http.client.HTTPConnection] = {}
        self.session_stream_session_id: str | None = None
        self.provider_auth_lock = threading.Lock()
        self.provider_auth_events: set[tuple[str, str, str]] = set()

    def _provider_auth_event_is_new(
        self, session_id: str, scope: str, stream_id: str | None = None,
    ) -> bool:
        if not stream_id:
            return True
        key = (str(session_id), scope, str(stream_id))
        with self.provider_auth_lock:
            if key in self.provider_auth_events:
                return False
            self.provider_auth_events.add(key)
            return True

    def _provider_auth_error(self, scope: str = "primary") -> BridgeHttpError:
        return BridgeHttpError(
            401,
            _PROVIDER_AUTH_FAILURE_MESSAGE,
            _provider_auth_event_payload(scope),
        )

    def _emit_provider_auth_event(
        self, session_id: str, scope: str, *, stream_id: str | None = None,
        session_request_id: int | None = None, suppressed: bool = False,
        completion: bool = False,
    ) -> bool:
        if not self._provider_auth_event_is_new(session_id, scope, stream_id):
            return False
        payload = _provider_auth_event_payload(scope, suppressed=suppressed)
        if stream_id:
            payload["stream_id"] = stream_id
        self._fenced_session_event(
            "provider.auth", session_id, payload, session_request_id,
        )
        if completion and scope == "primary" and not suppressed:
            completion_payload = _provider_auth_event_payload("primary")
            if stream_id:
                completion_payload["stream_id"] = stream_id
            self._fenced_session_event(
                "message.complete", session_id, completion_payload, session_request_id,
            )
        return True

    def _send(self, frame: dict[str, Any]) -> None:
        delivery = getattr(self.stream_delivery, "metadata", None)
        if delivery:
            with _STREAM_CURSOR_LOCK:
                if not self._owns_stream(delivery["stream_id"], delivery["subscription_id"]):
                    raise _StaleStreamDelivery("stream owner was replaced")
            frame = dict(frame, stream=delivery)
        payload = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with self.send_lock:
            try:
                self.handler.wfile.write(_ws_frame(payload))
                self.handler.wfile.flush()
            except (OSError, ValueError):
                self.closed.set()
                raise

    def _event(self, event_type: str, session_id: str | None = None, payload: Any = None) -> None:
        params: dict[str, Any] = {"type": event_type}
        if session_id:
            params["session_id"] = session_id
        if payload is not None:
            params["payload"] = payload
            if isinstance(payload, dict) and payload.get("stream_id"):
                params["stream_id"] = payload["stream_id"]
        self._send({"jsonrpc": "2.0", "method": "event", "params": params})

    def _headers(self, csrf: bool = False, content_type: bool = False) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Cookie": self.cookie,
            "Origin": _SHELL_ORIGIN,
            "Referer": f"http://hermes.localhost:{self.port}/",
        }
        if content_type:
            headers["Content-Type"] = "application/json"
        if csrf:
            headers["X-Hermes-CSRF-Token"] = self._csrf_token()
        return headers

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        payload = None
        mutating = method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=120)
        try:
            connection.request(
                method,
                path,
                body=payload,
                headers=self._headers(csrf=mutating, content_type=body is not None),
            )
            response = connection.getresponse()
            raw = response.read()
            data = _json_body(raw)
            if response.status >= 400:
                message = data.get("error") if isinstance(data, dict) else None
                raise BridgeHttpError(response.status, str(message or f"HTTP {response.status}"), data)
            return data
        finally:
            connection.close()

    def _multipart_request(self, path: str, session_id: str, filename: str, content: bytes, mime: str = "application/octet-stream") -> Any:
        if len(content) > 20 * 1024 * 1024 - 8192:
            raise ValueError("attachment exceeds Android gateway limit")
        boundary = "----HermesAndroid" + uuid.uuid4().hex
        crlf = bytes((13, 10)).decode("ascii")
        safe_name = filename.replace(chr(13), "").replace(chr(10), "") or "attachment"
        body = (
            f"--{boundary}{crlf}"
            f"Content-Disposition: form-data; name=\"session_id\"{crlf}{crlf}{session_id}{crlf}"
            f"--{boundary}{crlf}"
            f"Content-Disposition: form-data; name=\"file\"; filename=\"{safe_name}\"{crlf}"
            f"Content-Type: {mime}{crlf}{crlf}"
        ).encode("utf-8") + content + f"{crlf}--{boundary}--{crlf}".encode("ascii")
        headers = self._headers(csrf=True)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=120)
        try:
            connection.request("POST", path, body=body, headers=headers)
            response = connection.getresponse()
            data = _json_body(response.read())
            if response.status >= 400:
                message = data.get("error") if isinstance(data, dict) else None
                raise BridgeHttpError(response.status, str(message or f"HTTP {response.status}"), data)
            return data
        finally:
            connection.close()

    def _csrf_token(self) -> str:
        if self.csrf:
            return self.csrf
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request("GET", "/", headers=self._headers())
            response = connection.getresponse()
            html = response.read().decode("utf-8", "replace")
        finally:
            connection.close()
        match = _CSRF_RE.search(html)
        self.csrf = match.group(1) if match else ""
        return self.csrf or ""

    def _register_prompt(self, kind: str, payload: dict[str, Any], force: bool = False) -> str | None:
        payload = dict(payload)
        prompt_key = _prompt_identity(kind, payload, payload.get("stream_id"))
        early_response: dict[str, Any] | None = None
        with self.server_request_lock:
            existing = self.prompt_keys.get(prompt_key)
            if existing and existing in self.server_requests:
                if force:
                    # Re-emit the UI request without replacing the correlation
                    # record or its in-flight payload.  A late duplicate card
                    # must not retarget the response to a newer mirror.
                    return existing
                return None
            request_id = f"android-prompt-{prompt_key}"
            self.server_requests[request_id] = (kind, payload, prompt_key)
            self.prompt_keys[prompt_key] = request_id
            early_response = self.early_server_responses.pop(request_id, None)
        if early_response is not None:
            threading.Thread(
                target=self._handle_server_response,
                args=(early_response,),
                name="android-prompt-recovery",
                daemon=True,
            ).start()
        return request_id

    def _emit_prompt(
        self,
        kind: str,
        payload: dict[str, Any],
        force: bool = False,
        stream_id: str | None = None,
        session_id: str | None = None,
        session_request_id: int | None = None,
    ) -> bool:
        if session_request_id is not None and not session_id:
            return False
        session_guard = self.session_stream_lock if session_request_id is not None else nullcontext()
        with session_guard:
            if session_request_id is not None and not self._session_request_is_current_locked(
                str(session_id), session_request_id,
            ):
                return False
            payload = _normalize_prompt_owner(payload, stream_id)
            if stream_id:
                payload.setdefault("stream_id", stream_id)
            if _is_stream_scoped_prompt(kind, payload):
                payload["_gateway_stream_scoped_prompt"] = True
            else:
                payload.pop("_gateway_stream_scoped_prompt", None)
            if session_request_id is not None:
                payload["_gateway_session_request_id"] = str(session_request_id)
            prompt_key = _prompt_identity(kind, payload, stream_id)
            with self.server_request_lock:
                existing_request = self.prompt_keys.get(prompt_key)
                existing_pending = bool(existing_request and existing_request in self.server_requests)
            request_id = self._register_prompt(kind, payload, force=force)
            if request_id is not None:
                with self.server_request_lock:
                    in_flight = request_id in self.server_request_inflight
                if in_flight:
                    payload["_gateway_inflight"] = True
                else:
                    payload.pop("_gateway_inflight", None)
                send_payload = dict(payload)
                send_payload.pop("_gateway_session_request_id", None)
                self._send({"jsonrpc": "2.0", "id": request_id, "method": kind, "params": send_payload})
            return True

    def _response(self, request_id: Any, result: Any = None, error: Exception | None = None) -> None:
        if error is None:
            self._send({"jsonrpc": "2.0", "id": request_id, "result": result})
            return
        code = getattr(error, "status", -32000)
        self._send({
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": str(error), "data": getattr(error, "data", {})},
        })

    def _upload_attachment(self, params: dict[str, Any]) -> Any:
        session_id = str(params.get("session_id") or "").strip()
        operation_token = str(params.get("operation_token") or params.get("operationToken") or "").strip()
        if not session_id:
            raise _attachment_error("attachment_binding_invalid", "session_id is required")
        if not operation_token:
            raise _attachment_error("attachment_binding_invalid", "operation_token is required")
        filename = str(params.get("filename") or params.get("name") or "attachment")
        encoded = params.get("content_base64")
        if encoded is None:
            data_url = str(params.get("data_url") or "")
            if "," in data_url:
                metadata, encoded = data_url.split(",", 1)
                if ";" in metadata and metadata.startswith("data:"):
                    params = dict(params)
                    params["mime"] = metadata[5:].split(";", 1)[0] or params.get("mime")
            else:
                encoded = data_url
        try:
            content = base64.b64decode(str(encoded), validate=True)
        except (ValueError, TypeError):
            raise ValueError("invalid attachment data")
        mime = str(params.get("mime") or "application/octet-stream")
        digest = hashlib.sha256(content).hexdigest()
        envelope = {
            "schema_version": _ATTACHMENT_SCHEMA_VERSION,
            "attachment_id": digest,
            "session_id": session_id,
            "operation_token": operation_token,
            "filename": filename,
            "mime": mime,
            "size": len(content),
            "sha256": digest,
        }
        self._attachment_capability_preflight(session_id, operation_token, [envelope])
        result = self._multipart_request("/api/upload", session_id, filename, content, mime)
        if not isinstance(result, dict):
            result = {}
        path = result.get("path") or result.get("filename") or filename
        envelope["upload"] = dict(result)
        if not mime.startswith("image/") and not result.get("ref_text"):
            envelope["ref_text"] = f"附件路径：{path}"
        return envelope

    def _attachment_capability_preflight(
        self, session_id: str, operation_token: str, attachments: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Fail closed because the pinned WebUI has no attachment capability contract.

        The exact upstream capability/upload response is intentionally not
        inferred from the legacy /api/upload response.  A future contract can
        replace this local guard without weakening the envelope checks.
        """
        raise BridgeHttpError(503, "attachment capability is unavailable", {
            "code": "attachment_capability_unavailable",
            "session_id": session_id,
            "operation_token": operation_token,
            "attachments": attachments,
            "delivery_uncertain": False,
        })

    def _validate_attachment_submission(self, params: dict[str, Any], session_id: str) -> list[dict[str, Any]]:
        raw = params.get("attachments")
        if not isinstance(raw, list) or not raw:
            return []
        operation_token = str(_operation_token(params) or "").strip()
        if not operation_token:
            raise ValueError("operation_token is required")
        canonical = [
            _canonical_attachment_envelope(item, session_id=session_id, operation_token=operation_token)
            for item in raw
        ]
        identity = [(item["session_id"], item["operation_token"], item["attachment_id"]) for item in canonical]
        if len(identity) != len(set(identity)):
            raise _attachment_error("duplicate_attachment_identity", "attachment identity was reused")
        return canonical

    def _authoritative_attachment_check(
        self, session_id: str, operation_token: str, attachments: list[dict[str, Any]],
    ) -> None:
        self._attachment_capability_preflight(session_id, operation_token, attachments)

    def _dispatch(self, request: dict[str, Any]) -> None:
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}
        if not method:
            return
        try:
            if method == "gateway.ping":
                self._response(request_id, {"ok": True})
            elif method == "setup.status":
                providers = self._request("GET", "/api/providers")
                rows = providers.get("providers", providers) if isinstance(providers, dict) else providers
                configured = any(
                    isinstance(row, dict) and (
                        row.get("has_key") is True
                        or row.get("configured") is True
                        or row.get("api_key_configured") is True
                    )
                    for row in (rows if isinstance(rows, list) else [])
                )
                self._response(request_id, {"provider_configured": configured})
            elif method == "session.list":
                data = self._request("GET", "/api/sessions")
                rows = data.get("sessions", []) if isinstance(data, dict) else []
                normalized = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    sid = row.get("id") or row.get("session_id") or ""
                    display_title = row.get("display_title") or row.get("title") or ""
                    preview = (
                        row.get("preview")
                        or row.get("last_message")
                        or row.get("last_message_preview")
                        or ""
                    )
                    last_message_at = (
                        row.get("last_message_at")
                        or row.get("last_active")
                        or row.get("updated_at")
                        or row.get("created_at")
                    )
                    normalized.append({
                        "id": sid,
                        "title": display_title,
                        "display_title": display_title,
                        "preview": preview,
                        "last_message": preview,
                        "started_at": row.get("started_at") or row.get("created_at"),
                        "last_message_at": last_message_at,
                        "last_active": last_message_at,
                    })
                self._response(request_id, {"sessions": normalized})
            elif method == "session.create":
                stream_request_id = self._reserve_session_stream_request()
                body = {"worktree": False}
                if "profile" in params:
                    body["profile"] = params["profile"]
                if params.get("prev_session_id"):
                    body["prev_session_id"] = params["prev_session_id"]
                if "workspace" in params:
                    body["workspace"] = params["workspace"]
                if params.get("workspace_inherited_from_prev_session") is True:
                    body["workspace_inherited_from_prev_session"] = True
                created = _session_projection(self._request("POST", "/api/session/new", body))
                # Install the session SSE owner before the response: a prompt the
                # client submits immediately after creating the session must be
                # fenced to this request, not start an unfenced per-turn stream.
                installed = self._start_session_stream(
                    created.get("session_id"),
                    known_count=created.get("message_count"),
                    request_id=stream_request_id,
                )
                if not installed:
                    # A newer request already owns the session stream. Return the
                    # created session with the same explicit fence session.resume
                    # uses, so an unfenced session is never reported as ready.
                    fenced = dict(created) if isinstance(created, dict) else {}
                    fenced.update(self._fenced_session_result(
                        created.get("session_id"), None,
                    ))
                    self._response(request_id, fenced)
                    return
                self._response(request_id, created)
            elif method == "session.draft.save":
                sid = str(params.get("session_id") or "")
                if not sid:
                    raise ValueError("session_id is required")
                operation_token = _operation_token(params)
                files = params.get("files") if isinstance(params.get("files"), list) else []
                if files:
                    if operation_token is None or not str(operation_token).strip():
                        raise ValueError("operation_token is required")
                    files = [
                        _canonical_attachment_envelope(
                            item, session_id=sid, operation_token=str(operation_token).strip(),
                        )
                        for item in files
                    ]
                draft_body = {
                    "session_id": sid,
                    "text": str(params.get("text") or ""),
                    "files": files,
                }
                if "goal_continuation_id" in params:
                    draft_body["goal_continuation_id"] = str(params.get("goal_continuation_id") or "").strip()
                if operation_token is not None:
                    draft_body["operation_token"] = operation_token
                saved = self._request("POST", "/api/session/draft", draft_body)
                if operation_token is not None:
                    persisted_token = _operation_token_from_sources(saved)
                    readback = self._request(
                        "GET", "/api/session?session_id=" + urllib.parse.quote(sid) + "&messages=0",
                    )
                    readback_session = readback.get("session", readback) if isinstance(readback, dict) else {}
                    readback_token = _operation_token_from_sources(readback_session)
                    if persisted_token != operation_token or readback_token != operation_token:
                        raise BridgeHttpError(409, "operation token persistence unconfirmed", {
                            "code": "operation_token_persistence_unconfirmed",
                            "session_id": sid,
                            "operation_token_persistence_unconfirmed": True,
                            "delivery_uncertain": False,
                        })
                    readback_draft = readback_session.get("composer_draft") if isinstance(readback_session, dict) else {}
                    readback_files = readback_draft.get("files") if isinstance(readback_draft, dict) else []
                    if files and not _attachment_envelopes_equal(
                        files, readback_files if isinstance(readback_files, list) else [],
                        session_id=sid, operation_token=str(operation_token).strip(),
                    ):
                        raise BridgeHttpError(409, "attachment metadata persistence unconfirmed", {
                            "code": "attachment_metadata_persistence_unconfirmed",
                            "session_id": sid,
                            "operation_token": operation_token,
                            "delivery_uncertain": False,
                        })
                    if isinstance(saved, dict):
                        saved = dict(saved)
                        saved["operation_token_persisted"] = True
                self._response(request_id, saved)
            elif method == "session.draft.clear":
                sid = str(params.get("session_id") or "")
                operation_token = _operation_token(params)
                if not sid:
                    raise ValueError("session_id is required")
                if operation_token is None:
                    raise ValueError("operation_token is required")
                current = self._request(
                    "GET", "/api/session?session_id=" + urllib.parse.quote(sid) + "&messages=0",
                )
                current_session = current.get("session", current) if isinstance(current, dict) else {}
                current_draft = (
                    current_session.get("composer_draft")
                    if isinstance(current_session, dict) and isinstance(current_session.get("composer_draft"), dict)
                    else {}
                )
                if not isinstance(current_draft, dict):
                    current_draft = {}
                current_token = _operation_token_from_sources(current_session)
                if current_token != operation_token:
                    raise BridgeHttpError(409, "operation token cleanup mismatch", {
                        "code": "operation_token_cleanup_mismatch",
                        "session_id": sid,
                        "operation_token_cleanup_mismatch": True,
                        "expected_operation_token": operation_token,
                        "observed_operation_token": current_token,
                        "delivery_uncertain": False,
                    })
                expected_text = str(current_draft.get("text") or "")
                expected_files = current_draft.get("files") if isinstance(current_draft.get("files"), list) else []
                cleared = self._request("POST", "/api/session/draft", {
                    "session_id": sid,
                    "text": "",
                    "files": [],
                    "goal_continuation_id": "",
                    "operation_token": "",
                    "if_operation_token": operation_token,
                    "if_text": expected_text,
                    "if_files": expected_files,
                })
                if isinstance(cleared, dict) and cleared.get("mismatch") is True:
                    raise BridgeHttpError(409, "operation token cleanup mismatch", {
                        "code": "operation_token_cleanup_mismatch",
                        "session_id": sid,
                        "operation_token_cleanup_mismatch": True,
                        "delivery_uncertain": True,
                    })
                readback = self._request(
                    "GET", "/api/session?session_id=" + urllib.parse.quote(sid) + "&messages=0",
                )
                readback_session = readback.get("session", readback) if isinstance(readback, dict) else {}
                readback_draft = (
                    readback_session.get("composer_draft")
                    if isinstance(readback_session, dict) and isinstance(readback_session.get("composer_draft"), dict)
                    else {}
                )
                readback_token = _operation_token_from_sources(readback_session)
                readback_text = str(readback_draft.get("text") or "")
                readback_files = readback_draft.get("files") if isinstance(readback_draft.get("files"), list) else []
                readback_goal = str(readback_draft.get("goal_continuation_id") or "")
                if readback_token is not None or readback_text or readback_files or readback_goal:
                    raise BridgeHttpError(409, "operation token cleanup unconfirmed", {
                        "code": "operation_token_cleanup_unconfirmed",
                        "session_id": sid,
                        "operation_token_cleanup_unconfirmed": True,
                        "observed_operation_token": readback_token,
                        "delivery_uncertain": True,
                    })
                result = dict(cleared) if isinstance(cleared, dict) else {}
                result.update({
                    "cleared": True,
                    "cleanup_verified": True,
                    "draft_cleared": True,
                    "session_id": sid,
                })
                self._response(request_id, result=result)
            elif method == "session.resume":
                sid = str(params.get("session_id") or "")
                stream_request_id = self._reserve_session_stream_request()
                data = self._request("GET", "/api/session?session_id=" + urllib.parse.quote(sid) + "&messages=1")
                result = _session_projection(data)
                active_stream = result.get("active_stream_id")
                authoritative_sid = _authoritative_session_id(result.get("session_id"))
                if authoritative_sid is None:
                    self._response(request_id, self._fenced_session_result(
                        result.get("session_id"), str(active_stream) if active_stream else None,
                    ))
                    return
                sid = authoritative_sid
                recovering = params.get("recover_stream_id") == active_stream and bool(active_stream)
                snapshot = result.get("runtime_journal_snapshot") or {}
                cursor = params.get("after_event_id") if params.get("stream_id") == active_stream else None
                if not cursor and active_stream and snapshot.get("stream_id") == active_stream:
                    cursor = snapshot.get("last_event_id")
                if recovering:
                    cursor = snapshot.get("last_event_id") if snapshot.get("stream_id") == active_stream else None
                installed = self._start_session_stream(
                    sid,
                    known_count=result.get("message_count"),
                    request_id=stream_request_id,
                )
                if not installed:
                    self._response(request_id, self._fenced_session_result(
                        result.get("session_id"), str(active_stream) if active_stream else None,
                    ))
                    return
                token = self._claim_stream(
                    str(active_stream),
                    cursor,
                    reset=True,
                    session_id=sid,
                    session_request_id=stream_request_id,
                ) if active_stream else None
                if active_stream and token is None:
                    self._response(request_id, self._fenced_session_result(
                        result.get("session_id"), str(active_stream),
                    ))
                    return
                # Claim, worker start and the RPC response share the same
                # request-generation fence. A newer replacement can therefore
                # either wait for this valid response/worker handoff or make
                # this request return an explicit fenced result; it cannot leave
                # an old per-turn owner running in the background.
                with self.session_stream_lock:
                    if not self._session_request_is_current_locked(sid, stream_request_id):
                        self._response(request_id, self._fenced_session_result(
                            result.get("session_id"), str(active_stream) if active_stream else None,
                        ))
                        return
                    if active_stream and not self._start_stream(
                        sid,
                        str(active_stream),
                        token=token,
                        fresh=recovering and not cursor,
                        session_request_id=stream_request_id,
                    ):
                        self._response(request_id, self._fenced_session_result(
                            result.get("session_id"), str(active_stream),
                        ))
                        return
                    self._response(request_id, result)
                self._resume_pending_questions(
                    sid,
                    params.get("pending_prompts"),
                    str(active_stream) if active_stream else None,
                    session_request_id=stream_request_id,
                )
            elif method == "stream.ack":
                self._ack_stream(params)
            elif method == "session.close":
                close_sid = str(params.get("session_id") or "")
                self._stop_session_stream(close_sid)
                self._response(request_id, self._request("POST", "/api/session/delete", {"session_id": close_sid}))
            elif method == "session.interrupt":
                result = self._interrupt(str(params.get("session_id") or ""), str(params.get("stream_id") or ""))
                self._response(request_id, result)
            elif method == "prompt.submit":
                result = self._submit(params)
                self._response(request_id, result)
            elif method in {"image.attach_bytes", "pdf.attach", "file.attach"}:
                self._response(request_id, self._upload_attachment(params))
            elif method == "attachment.preflight":
                sid = str(params.get("session_id") or "").strip()
                token = str(_operation_token(params) or "").strip()
                if not sid:
                    raise ValueError("session_id is required")
                if not token:
                    raise ValueError("operation_token is required")
                attachments = self._validate_attachment_submission(params, sid)
                self._response(request_id, self._attachment_capability_preflight(sid, token, attachments))
            else:
                self._response(request_id, error=RuntimeError(f"Unsupported Android gateway method: {method}"))
        except Exception as exc:
            self._response(request_id, error=exc)

    def _session_request_is_current_locked(self, session_id: str, request_id: int) -> bool:
        return (
            not self.closed.is_set()
            and self.session_stream_session_id == session_id
            and self.session_stream_installed_request_id == request_id
        )

    def _session_request_is_current(self, session_id: str, request_id: int) -> bool:
        with self.session_stream_lock:
            return self._session_request_is_current_locked(session_id, request_id)

    @staticmethod
    def _fenced_session_result(session_id: str | None, stream_id: str | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": "fenced",
            "fenced": True,
            "delivery_uncertain": True,
            "session_id": session_id,
        }
        if stream_id:
            result["stream_id"] = stream_id
        return result

    def _retire_session_turn_owners_locked(
        self, session_id: str | None, before_request_id: int,
    ) -> list[http.client.HTTPConnection]:
        """Retire this bridge's per-turn owners from an older session request.

        The caller holds ``session_stream_lock``.  The owner map is changed
        under ``_STREAM_CURSOR_LOCK`` so workers cannot pass an old token after
        the replacement transaction has installed its new session owner.
        """
        if not session_id:
            return []
        connections: list[http.client.HTTPConnection] = []
        with _STREAM_CURSOR_LOCK:
            for stream_id, fence in list(self.stream_session_fences.items()):
                fenced_session, fenced_request = fence
                if fenced_session != session_id or fenced_request >= before_request_id:
                    continue
                owner = _STREAM_OWNERS.get(stream_id)
                self.stream_session_fences.pop(stream_id, None)
                if not owner or owner[0] is not self:
                    continue
                token = owner[1]
                _STREAM_OWNERS.pop(stream_id, None)
                _STREAM_EPOCHS.pop(stream_id, None)
                _STREAM_CURSORS.pop(stream_id, None)
                if self.stream_tokens.get(stream_id) == token:
                    self.stream_tokens.pop(stream_id, None)
                    self.stream_pending.pop(stream_id, None)
                    self.stream_ids.discard(stream_id)
                    self.stream_terminal.discard(stream_id)
                connection = self.stream_connections.pop(token, None)
                if connection is not None:
                    connections.append(connection)
        return connections

    def _close_connections(self, connections: list[http.client.HTTPConnection]) -> None:
        for connection in connections:
            try:
                if connection.sock is not None:
                    connection.sock.shutdown(socket.SHUT_RDWR)
                connection.close()
            except OSError:
                pass

    def _prompt_session_request_id(self, payload: dict[str, Any]) -> int | None:
        request_id = payload.get("_gateway_session_request_id")
        if request_id is not None:
            try:
                return int(request_id)
            except (TypeError, ValueError):
                return None
        return None

    def _fenced_session_event(
        self,
        event_type: str,
        session_id: str,
        payload: Any,
        request_id: int | None,
    ) -> bool:
        if request_id is None:
            self._event(event_type, session_id, payload)
            return True
        with self.session_stream_lock:
            if not self._session_request_is_current_locked(session_id, request_id):
                return False
            self._event(event_type, session_id, payload)
            return True

    def _interrupt(self, session_id: str, stream_id: str = "") -> dict[str, Any]:
        if not session_id:
            return {"status": "no_session", "cancelled": False}
        uncertain = {"status": "uncertain", "cancelled": False, "delivery_uncertain": True,
                     "stream_id": stream_id or None}
        with _stream_operation_lock("session:" + session_id):
            try:
                data = self._request(
                    "GET", "/api/session?session_id=" + urllib.parse.quote(session_id) + "&messages=0")
            except (OSError, http.client.HTTPException, BridgeHttpError):
                return uncertain
            session = data.get("session", data) if isinstance(data, dict) else {}
            active = session.get("active_stream_id") if isinstance(session, dict) else None
            if not active or (stream_id and str(active) != stream_id):
                # A cleared or replaced pointer is not proof of terminality. The
                # durable journal can still own a live/uncertain remote turn.
                if isinstance(session, dict) and (
                    _session_has_nonterminal_journal(session) or (
                        not active and not _session_was_idle(session)
                    )
                ):
                    return uncertain
                return {"status": "no_active_stream", "cancelled": False, "stream_id": stream_id or None}
            # Missing client identity must be recovered, never borrowed from a
            # later session lookup which may already belong to the next turn.
            if not stream_id:
                return {**uncertain, "stream_id": str(active)}
            with _stream_operation_lock(stream_id):
                try:
                    latest = self._request(
                        "GET", "/api/session?session_id=" + urllib.parse.quote(session_id) + "&messages=0")
                    latest_session = latest.get("session", latest) if isinstance(latest, dict) else {}
                    if not isinstance(latest_session, dict) or str(latest_session.get("active_stream_id") or "") != stream_id:
                        # The second read can observe a cleared/replaced pointer
                        # after the first read. A nonterminal journal still keeps
                        # the captured stream in uncertain custody.
                        if isinstance(latest_session, dict) and (
                            _session_has_nonterminal_journal(latest_session) or (
                                not latest_session.get("active_stream_id") and not _session_was_idle(latest_session)
                            )
                        ):
                            return uncertain
                        return {"status": "no_active_stream", "cancelled": False, "stream_id": stream_id}
                    result = self._request(
                        "GET", "/api/chat/cancel?stream_id=" + urllib.parse.quote(stream_id))
                except (OSError, http.client.HTTPException, BridgeHttpError):
                    return uncertain
                if isinstance(result, dict) and result.get("cancelled") is True:
                    return {**result, "status": "cancelled", "cancelled": True, "stream_id": stream_id}
                if isinstance(result, dict) and (
                    result.get("no_active_stream") is True or result.get("status") == "no_active_stream"
                ):
                    return {"status": "no_active_stream", "cancelled": False, "stream_id": stream_id}
                return uncertain

    def _claim_stream(
        self,
        stream_id: str,
        cursor: str | None = None,
        reset: bool = False,
        *,
        session_id: str | None = None,
        session_request_id: int | None = None,
    ) -> str | None:
        # A session resume owns two namespaces: the session-wide SSE worker and
        # the per-turn stream worker. When a newer session request has already
        # installed its worker, the older request must be rejected before it
        # mutates _STREAM_OWNERS. Hold the session fence across that mutation so
        # replacement cannot win between validation and the per-turn claim.
        def claim(owner_fence: tuple[str, int] | None = None) -> str:
            with _stream_operation_lock(stream_id):
                with _STREAM_CURSOR_LOCK:
                    previous = _STREAM_OWNERS.get(stream_id)
                    token = uuid.uuid4().hex
                    _STREAM_OWNERS[stream_id] = (self, token)
                    _STREAM_EPOCHS[stream_id] = token
                    self.stream_session_fences.pop(stream_id, None)
                    if owner_fence is not None:
                        self.stream_session_fences[stream_id] = owner_fence
                    _trim_inactive_stream_history_locked()
                    self.stream_tokens[stream_id] = token
                    self.stream_pending[stream_id] = []
                    self.stream_ids.add(stream_id)
                    self.stream_terminal.discard(stream_id)
                    if reset:
                        _STREAM_CURSORS.pop(stream_id, None)
                    if cursor:
                        _STREAM_CURSORS[stream_id] = str(cursor)
                    old_connection = previous[0].stream_connections.get(previous[1]) if previous else None
            if old_connection is not None:
                try:
                    if old_connection.sock is not None:
                        old_connection.sock.shutdown(socket.SHUT_RDWR)
                    old_connection.close()
                except OSError:
                    pass
            return token

        if session_request_id is not None:
            if session_id in (None, ""):
                return None
            with self.session_stream_lock:
                if (
                    self.closed.is_set()
                    or self.session_stream_session_id != session_id
                    or self.session_stream_installed_request_id != session_request_id
                ):
                    return None
                return claim((session_id, session_request_id))
        return claim()

    def _owns_stream(self, stream_id: str, token: str) -> bool:
        return not self.closed.is_set() and _STREAM_OWNERS.get(stream_id) == (self, token)

    def _ack_stream(self, params: dict[str, Any]) -> None:
        sid = str(params.get("stream_id") or "")
        token = str(params.get("subscription_id") or "")
        event_id = str(params.get("event_id") or "")
        with _STREAM_CURSOR_LOCK:
            owner = _STREAM_OWNERS.get(sid)
            if (self.closed.is_set() or self.stream_tokens.get(sid) != token
                    or _STREAM_EPOCHS.get(sid) != token or (owner and owner != (self, token))):
                return
            pending = self.stream_pending.get(sid, [])
            if event_id not in pending:
                return
            del pending[:pending.index(event_id) + 1]
            current = _STREAM_CURSORS.get(sid, "")
            prefix = sid + ":"
            if current.startswith(prefix) and event_id.startswith(prefix):
                before, after = current[len(prefix):], event_id[len(prefix):]
                if before.isdigit() and after.isdigit() and int(after) <= int(before):
                    return
            _STREAM_CURSORS[sid] = event_id
            # Checkpoints contain opaque IDs only, not prompts or event bodies.
            _trim_inactive_stream_history_locked()

    def _deliver_sse(
        self,
        event: str,
        raw: str,
        session_id: str,
        stream_id: str,
        token: str,
        event_id: str | None,
        session_request_id: int | None = None,
    ) -> bool:
        session_guard = self.session_stream_lock if session_request_id is not None else nullcontext()
        with session_guard:
            with _stream_operation_lock(stream_id):
                with _STREAM_CURSOR_LOCK:
                    if not self._owns_stream(stream_id, token):
                        return True
                    if session_request_id is not None and (
                        not self._session_request_is_current_locked(session_id, session_request_id)
                        or self.stream_session_fences.get(stream_id) != (session_id, session_request_id)
                    ):
                        return True
                    if event_id:
                        pending = self.stream_pending[stream_id]
                        pending.append(event_id)
                        del pending[:-4096]
                    self.stream_delivery.metadata = {
                        "stream_id": stream_id, "event_id": event_id, "subscription_id": token,
                    }
                try:
                    terminal = self._dispatch_sse(
                        event, raw, session_id, stream_id, session_request_id,
                    )
                except _StaleStreamDelivery:
                    return True
                except Exception:
                    if event_id:
                        with _STREAM_CURSOR_LOCK:
                            if self._owns_stream(stream_id, token):
                                pending = self.stream_pending.get(stream_id, [])
                                if event_id in pending:
                                    pending.remove(event_id)
                    raise
                finally:
                    self.stream_delivery.metadata = None
                return bool(terminal)

    def _current_session_request_id(self, session_id: str) -> int | None:
        with self.session_stream_lock:
            if self.session_stream_session_id != session_id:
                return None
            return self.session_stream_installed_request_id

    def _session_stream_owned(
        self, session_id: str, token: str, generation: int | None = None,
    ) -> bool:
        with self.session_stream_lock:
            return (
                not self.closed.is_set()
                and self.session_stream_tokens.get(session_id) == token
                and (
                    generation is None
                    or self.session_stream_owner_generations.get(session_id) == generation
                )
            )

    def _dispatch_session_sse(
        self, event_name: str, raw: str, session_id: str, token: str | None = None,
        generation: int | None = None,
        session_request_id: int | None = None,
    ) -> bool:
        if event_name == "initial":
            return True
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {"text": raw}
        if not isinstance(payload, dict):
            payload = {"value": payload}
        else:
            payload = dict(payload)
        payload.setdefault("session_id", session_id)
        if session_request_id is not None:
            payload["_gateway_session_request_id"] = str(session_request_id)
        provider_auth = (
            event_name in _PROVIDER_AUTH_EVENTS
            and _is_provider_auth_failure(payload, event_name)
        )
        provider_scope = _provider_auth_scope(event_name, payload) if provider_auth else None
        # Keep the owner check and UI emission in one critical section. A
        # replacement may wait for this event, but it cannot retire the token
        # between the check and _event (including server_turn_started recovery).
        with self.session_stream_lock:
            if token is not None and (
                self.closed.is_set() or self.session_stream_tokens.get(session_id) != token
            ):
                return False
            if token is not None and generation is not None and (
                self.session_stream_owner_generations.get(session_id) != generation
            ):
                return False
            if provider_auth:
                self._emit_provider_auth_event(
                    session_id,
                    str(provider_scope or "primary"),
                    stream_id=str(payload.get("stream_id") or "") or None,
                    session_request_id=session_request_id,
                    suppressed=provider_scope == "auxiliary_title",
                    completion=provider_scope == "primary",
                )
                return True
            # The persistent channel owns the session-wide event namespace.
            self._event(event_name, session_id, payload)
        return True

    def _stop_session_stream(self, session_id: str | None = None) -> None:
        with self.session_stream_lock:
            self.session_stream_request_id += 1
            self.session_stream_installed_request_id = self.session_stream_request_id
            target = session_id or self.session_stream_session_id
            if not target:
                return
            self.session_stream_tokens.pop(target, None)
            self.session_stream_owner_generations.pop(target, None)
            connection = self.session_stream_connections.pop(target, None)
            if self.session_stream_session_id == target:
                self.session_stream_session_id = None
        if connection is not None:
            try:
                if connection.sock is not None:
                    connection.sock.shutdown(socket.SHUT_RDWR)
                connection.close()
            except OSError:
                pass

    def _reserve_session_stream_request(self) -> int:
        with self.session_stream_lock:
            self.session_stream_request_id += 1
            return self.session_stream_request_id

    def _start_session_stream(
        self,
        session_id: str | None,
        known_count: int | None = None,
        request_id: int | None = None,
    ) -> bool:
        if not session_id or self.closed.is_set():
            return False
        if request_id is None:
            request_id = self._reserve_session_stream_request()
        token = uuid.uuid4().hex
        with self.session_stream_lock:
            if self.closed.is_set():
                return False
            self.session_stream_request_id = max(self.session_stream_request_id, request_id)
            # A slower response from an older create/resume must not replace a
            # stream installed by a newer successful request. Failed newer
            # requests never advance installed_request_id, so an older success
            # can still keep the existing stream alive.
            if request_id < self.session_stream_installed_request_id:
                return False
            self.session_stream_installed_request_id = request_id
            self.session_stream_generation += 1
            generation = self.session_stream_generation
            # Session replacement is one ownership transaction. In particular,
            # do not read the previous session, release the lock, and install a
            # token later: concurrent create/resume calls would then retain an
            # older worker in session_stream_tokens. Retire every per-turn owner
            # belonging to the superseded request before publishing the new
            # session-wide owner.
            old_connections = list(self.session_stream_connections.values())
            old_connections.extend(self._retire_session_turn_owners_locked(
                self.session_stream_session_id, request_id,
            ))
            self.session_stream_connections.clear()
            self.session_stream_tokens.clear()
            self.session_stream_owner_generations.clear()
            self.session_stream_tokens[session_id] = token
            self.session_stream_owner_generations[session_id] = generation
            self.session_stream_session_id = session_id
        self._close_connections(old_connections)
        thread = threading.Thread(
            target=self._session_stream_worker,
            args=(session_id, token, known_count, generation),
            name="android-gateway-session-sse",
            daemon=True,
        )
        thread.start()
        return True

    def _session_stream_worker(
        self, session_id: str, token: str, known_count: int | None = None,
        generation: int | None = None,
    ) -> None:
        delay = 0.5
        try:
            while self._session_stream_owned(session_id, token, generation):
                connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
                with self.session_stream_lock:
                    if not self._session_stream_owned(session_id, token, generation):
                        connection.close()
                        return
                    self.session_stream_connections[session_id] = connection
                try:
                    query = {"session_id": session_id}
                    if known_count is not None:
                        query["known_count"] = str(max(0, int(known_count)))
                    path = "/api/session/stream?" + urllib.parse.urlencode(query)
                    headers = self._headers()
                    headers["Accept"] = "text/event-stream"
                    connection.request("GET", path, headers=headers)
                    response = connection.getresponse()
                    if response.status >= 400:
                        raise BridgeHttpError(response.status, f"session SSE HTTP {response.status}")
                    delay = 0.5
                    if connection.sock is not None:
                        connection.sock.settimeout(15.0)
                    event_name = "message"
                    data_lines: list[str] = []
                    while self._session_stream_owned(session_id, token, generation):
                        try:
                            line = response.readline()
                        except socket.timeout:
                            break
                        if not line:
                            break
                        text = line.decode("utf-8", "replace").rstrip("\r\n")
                        if text.startswith("event:"):
                            event_name = text[6:].strip()
                        elif text.startswith("data:"):
                            data_lines.append(text[5:].lstrip())
                        elif text == "":
                            if data_lines:
                                if not self._session_stream_owned(session_id, token, generation):
                                    return
                                if generation is None:
                                    self._dispatch_session_sse(
                                        event_name, "\n".join(data_lines), session_id, token,
                                    )
                                else:
                                    self._dispatch_session_sse(
                                        event_name, "\n".join(data_lines), session_id, token,
                                        generation, self._current_session_request_id(session_id),
                                    )
                            event_name = "message"
                            data_lines = []
                    if data_lines:
                        if not self._session_stream_owned(session_id, token, generation):
                            return
                        if generation is None:
                            self._dispatch_session_sse(
                                event_name, "\n".join(data_lines), session_id, token,
                            )
                        else:
                            self._dispatch_session_sse(
                                event_name, "\n".join(data_lines), session_id, token,
                                generation, self._current_session_request_id(session_id),
                            )
                except (OSError, http.client.HTTPException, BridgeHttpError, ValueError):
                    pass
                finally:
                    connection.close()
                    with self.session_stream_lock:
                        if self.session_stream_connections.get(session_id) is connection:
                            self.session_stream_connections.pop(session_id, None)
                if self._session_stream_owned(session_id, token, generation):
                    time.sleep(delay)
                    delay = min(delay * 2, 4.0)
        finally:
            with self.session_stream_lock:
                if (
                    self.session_stream_tokens.get(session_id) == token
                    and (
                        generation is None
                        or self.session_stream_owner_generations.get(session_id) == generation
                    )
                ):
                    self.session_stream_tokens.pop(session_id, None)
                    self.session_stream_owner_generations.pop(session_id, None)
                    self.session_stream_connections.pop(session_id, None)

    def _start_stream(
        self,
        session_id: str,
        stream_id: str,
        cursor: str | None = None,
        reset: bool = False,
        fresh: bool = False,
        token: str | None = None,
        session_request_id: int | None = None,
    ) -> bool:
        session_guard = self.session_stream_lock if session_request_id is not None else nullcontext()
        with session_guard:
            if session_request_id is not None and not self._session_request_is_current_locked(
                session_id, session_request_id,
            ):
                return False
            if token is not None:
                with _STREAM_CURSOR_LOCK:
                    if not self._owns_stream(stream_id, token):
                        return False
                    if session_request_id is not None and self.stream_session_fences.get(stream_id) != (
                        session_id, session_request_id,
                    ):
                        return False
            else:
                with _STREAM_CURSOR_LOCK:
                    owner = _STREAM_OWNERS.get(stream_id)
                    if not reset and owner and owner[0] is self and stream_id in self.stream_ids:
                        return False
                token = self._claim_stream(
                    stream_id,
                    cursor,
                    reset,
                    session_id=session_id if session_request_id is not None else None,
                    session_request_id=session_request_id,
                )
                if token is None:
                    return False
            if session_request_id is not None and not self._session_request_is_current_locked(
                session_id, session_request_id,
            ):
                return False
            thread = threading.Thread(
                target=self._stream_worker,
                args=(session_id, stream_id, token, fresh, session_request_id),
                name="android-gateway-sse",
                daemon=True,
            )
            thread.start()
            return True

    def _resume_pending_questions(
        self,
        session_id: str,
        known_prompts: Any = None,
        stream_id: str | None = None,
        session_request_id: int | None = None,
    ) -> None:
        known_by_kind: dict[str, list[str]] = {"approval": [], "clarify": []}
        if isinstance(known_prompts, list):
            for prompt in known_prompts:
                if not isinstance(prompt, dict):
                    continue
                kind = str(prompt.get("kind") or "")
                request_id = str(prompt.get("id") or "")
                if kind in known_by_kind and request_id and request_id not in known_by_kind[kind]:
                    known_by_kind[kind].append(request_id)
        for kind, endpoint in (("approval", "/api/approval/pending"), ("clarify", "/api/clarify/pending")):
            self._resume_pending_kind(
                session_id,
                kind,
                endpoint,
                0,
                known_by_kind[kind],
                stream_id,
                session_request_id,
            )

    def _resume_pending_kind(
        self,
        session_id: str,
        kind: str,
        endpoint: str,
        attempt: int,
        known_ids: list[str] | set[str] | None = None,
        stream_id: str | None = None,
        session_request_id: int | None = None,
    ) -> None:
        if self.closed.is_set():
            return
        if session_request_id is not None and not self._session_request_is_current(
            session_id, session_request_id,
        ):
            return
        # A GET snapshot cannot invalidate correlations created after it started.
        # Keep object identity as well as request id so replacements cannot be
        # deleted by an older recovery response.
        with self.server_request_lock:
            observed: dict[str, tuple[str, dict[str, Any], str] | None] = {
                request_id: pending for request_id, pending in self.server_requests.items()
                if pending[0] == kind and str(pending[1].get("session_id") or "") == session_id
            }
            for request_id in known_ids or []:
                observed.setdefault(request_id, None)
        try:
            data = self._request("GET", endpoint + "?session_id=" + urllib.parse.quote(session_id))
        except Exception:
            if attempt < 3 and not self.closed.is_set():
                delay = min(0.5 * (2 ** attempt), 4.0)
                retry = threading.Timer(
                    delay,
                    self._resume_pending_kind,
                    args=(session_id, kind, endpoint, attempt + 1, known_ids, stream_id, session_request_id),
                )
                retry.daemon = True
                retry.start()
            elif not self.closed.is_set():
                for request_id, pending in observed.items():
                    self._fenced_session_event("prompt.error", session_id, {
                        "request_id": request_id,
                        "kind": kind,
                        "message": "待处理问题恢复结果尚未确认，请重新检查。",
                        "retryable": True,
                        "delivery_uncertain": True,
                    }, session_request_id)
                self._fenced_session_event("notice", session_id, {
                    "message": "暂时无法恢复待处理问题，请保持连接后重试。",
                    "prompt_kind": kind,
                }, session_request_id)
            return
        if session_request_id is not None and not self._session_request_is_current(
            session_id, session_request_id,
        ):
            return
        pending_count = data.get("pending_count") if isinstance(data, dict) else None
        rows = data.get("pending", data) if isinstance(data, dict) else data
        if rows is None:
            rows = []
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            return
        current_request_ids: set[str] = set()
        for payload in rows:
            if isinstance(payload, dict):
                prompt_payload = {
                    **payload, "session_id": payload.get("session_id") or session_id,
                }
                if stream_id:
                    prompt_payload.setdefault("stream_id", stream_id)
                prompt_key = _prompt_identity(kind, prompt_payload, stream_id)
                current_request_ids.add("android-prompt-" + prompt_key)
        try:
            pending_value = data.get("pending") if isinstance(data, dict) else None
            complete_snapshot = (
                isinstance(rows, list) and (kind == "clarify" and pending_value is None)
            )
            if kind == "approval":
                complete_snapshot = isinstance(data, dict) and (
                    isinstance(data.get("pending"), list)
                    or pending_count is None
                    or int(pending_count) <= 1
                )
        except (TypeError, ValueError):
            complete_snapshot = False
        # The clarify endpoint returns only the FIFO head when work remains;
        # unlike approval it has no pending_count.  If the head is a later
        # known card, the earlier known cards have already settled server-side
        # and must not remain stuck in server_requests/submitting.
        if kind == "clarify" and not complete_snapshot and current_request_ids \
                and isinstance(known_ids, list):
            head_request_id = next(iter(current_request_ids))
            if head_request_id in known_ids:
                head_index = known_ids.index(head_request_id)
                advanced_requests: list[tuple[str, str]] = []
                with self.server_request_lock:
                    for request_id in known_ids[:head_index]:
                        pending = self.server_requests.get(request_id)
                        if not pending or pending[0] != kind \
                                or str(pending[1].get("session_id") or "") != session_id:
                            continue
                        if observed.get(request_id) is not pending:
                            continue
                        prompt_key = pending[2]
                        advanced_requests.append((request_id, prompt_key))
                        self.server_requests.pop(request_id, None)
                        self.server_request_inflight.discard(request_id)
                        if self.prompt_keys.get(prompt_key) == request_id:
                            self.prompt_keys.pop(prompt_key, None)
                for request_id, _prompt_key in advanced_requests:
                    self._fenced_session_event("prompt.resolved", session_id, {
                        "request_id": request_id, "kind": kind, "recovered_advanced": True,
                    }, session_request_id)
        if complete_snapshot:
            stale_requests: list[tuple[str, str]] = []
            with self.server_request_lock:
                for request_id, before in observed.items():
                    if request_id in current_request_ids:
                        continue
                    pending = self.server_requests.get(request_id)
                    if pending is not before:
                        continue
                    prompt_key = pending[2] if pending else ""
                    stale_requests.append((request_id, prompt_key))
                    self.server_requests.pop(request_id, None)
                    self.server_request_inflight.discard(request_id)
                    if prompt_key and self.prompt_keys.get(prompt_key) == request_id:
                        self.prompt_keys.pop(prompt_key, None)
            for request_id, _prompt_key in stale_requests:
                self._fenced_session_event("prompt.resolved", session_id, {
                    "request_id": request_id, "kind": kind, "recovered_missing": True,
                }, session_request_id)
        for payload in rows:
            if isinstance(payload, dict):
                payload = dict(payload)
                payload.setdefault("session_id", session_id)
                payload["_gateway_recovery"] = True
                if session_request_id is not None:
                    payload["_gateway_session_request_id"] = str(session_request_id)
                self._emit_prompt(
                    kind,
                    payload,
                    force=True,
                    stream_id=stream_id,
                    session_id=session_id,
                    session_request_id=session_request_id,
                )

    def _recover_uncertain_admission(
        self,
        session_id: str,
        body: dict[str, Any],
        error: Exception,
        previous_session: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Reconcile an admission whose HTTP response was not authoritative."""
        try:
            recovered = self._request(
                "GET", "/api/session?session_id=" + urllib.parse.quote(session_id) + "&messages=1",
            )
            recovered_session = recovered.get("session", recovered) if isinstance(recovered, dict) else {}
            active = recovered_session.get("active_stream_id") if isinstance(recovered_session, dict) else None
            if active and isinstance(recovered_session, dict) \
                    and _admission_matches_session(recovered_session, body, previous_session):
                owner = _recovered_owner(recovered_session, str(active))
                if _owner_is_safe(owner):
                    self._start_stream(
                        session_id,
                        str(active),
                        reset=True,
                        session_request_id=self._current_session_request_id(session_id),
                    )
                    recovered_result = {
                        "status": "streaming", "stream_id": str(active),
                        "delivery_uncertain": True, "recovered": True,
                    }
                    operation_token = _operation_token(body)
                    if operation_token is not None:
                        recovered_result["operation_token"] = operation_token
                    recovered_result.update({
                        "journal_run_id": owner.get("run_id"),
                        "journal_mirror_token": owner.get("mirror_token"),
                        "journal_execution_generation": owner.get("execution_generation"),
                    })
                    return recovered_result
        except Exception:
            pass
        details: dict[str, Any] = {"session_id": session_id, "delivery_uncertain": True}
        if isinstance(error, BridgeHttpError):
            details["admission_status"] = error.status
            if error.data.get("code") == "attachment_capability_unavailable":
                details["delivery_uncertain"] = False
        raise BridgeHttpError(502, "chat admission unconfirmed", details) from error

    def _submit(self, params: dict[str, Any]) -> dict[str, Any]:
        sid = str(params.get("session_id") or "")
        if not sid:
            raise ValueError("session_id is required")
        attachments = self._validate_attachment_submission(params, sid)
        session_data = self._request("GET", "/api/session?session_id=" + urllib.parse.quote(sid) + "&messages=0")
        session = session_data.get("session", session_data) if isinstance(session_data, dict) else {}
        if not isinstance(session, dict) or (
            not session.get("active_stream_id") and not _session_was_idle(session)
        ):
            # A lost active pointer is not proof that the journal's run ended.
            # Keep local admission custody; neither start nor steer an unknown run.
            raise BridgeHttpError(409, "session admission is unresolved", {
                "code": "session_admission_uncertain", "session_id": sid, "delivery_uncertain": True,
            })
        body: dict[str, Any] = {
            "session_id": sid,
            "message": params.get("text", ""),
            "workspace": params.get("workspace") or session.get("workspace"),
            "model": params.get("model") or session.get("model"),
            "model_provider": params.get("model_provider") or session.get("model_provider"),
            "profile": params.get("profile") or session.get("profile") or "default",
        }
        if "goal_continuation_id" in params:
            body["goal_continuation_id"] = str(params.get("goal_continuation_id") or "").strip()
        if _operation_token(params) is not None:
            body["operation_token"] = _operation_token(params)
        if params.get("attachments"):
            body["attachments"] = attachments
            self._authoritative_attachment_check(sid, str(_operation_token(params)).strip(), attachments)
        try:
            # The pinned start/steer contracts do not accept the Android-local
            # operation token. It is persisted through the draft endpoint and
            # must be recovered from that server-visible exact proof instead
            # of being guessed from prompt text.
            start_body = dict(body)
            start_body.pop("operation_token", None)
            result = self._request("POST", "/api/chat/start", start_body)
        except (OSError, http.client.HTTPException) as error:
            return self._recover_uncertain_admission(sid, body, error, session)
        except BridgeHttpError as exc:
            if exc.status >= 500:
                return self._recover_uncertain_admission(sid, body, exc, session)
            active = exc.data.get("active_stream_id")
            if (exc.status != 409 or not active or params.get("attachments")
                    or exc.data.get("error") != "session already has an active stream"
                    or exc.data.get("code") or exc.data.get("type")):
                raise
            try:
                steer = self._request(
                    "POST", "/api/chat/steer",
                    {
                        "session_id": sid,
                        "text": str(body["message"]),
                        **({"goal_continuation_id": body["goal_continuation_id"]}
                           if "goal_continuation_id" in body else {}),
                    },
                )
            except BridgeHttpError as error:
                error.data.setdefault("active_stream_id", active)
                error.data.setdefault("delivery_uncertain", error.status >= 500)
                raise
            except (OSError, http.client.HTTPException) as error:
                raise BridgeHttpError(502, "steer delivery unconfirmed", {
                    "active_stream_id": active, "delivery_uncertain": True,
                }) from error
            if isinstance(steer, dict) and steer.get("accepted") is True:
                stream_id = steer.get("stream_id") or active
                steered: dict[str, Any] = {"status": "steered", "stream_id": stream_id}
                operation_token = _operation_token(body)
                if operation_token is not None:
                    steered["operation_token"] = operation_token
                    for key, target in (
                        ("run_id", "journal_run_id"),
                        ("mirror_token", "journal_mirror_token"),
                        ("execution_generation", "journal_execution_generation"),
                        ("generation", "journal_execution_generation"),
                    ):
                        if steer.get(key) not in (None, ""):
                            steered[target] = steer[key]
                    if stream_id:
                        try:
                            status_payload = self._request(
                                "GET", "/api/chat/stream/status?stream_id=" + urllib.parse.quote(str(stream_id)),
                            )
                            journal_owner = _recovered_owner(status_payload, str(stream_id))
                            steered.update({
                                "journal_run_id": journal_owner.get("run_id"),
                                "journal_mirror_token": journal_owner.get("mirror_token"),
                                "journal_execution_generation": journal_owner.get("execution_generation"),
                            })
                        except Exception:
                            pass
                return steered
            fallback = steer.get("fallback") if isinstance(steer, dict) else None
            raise BridgeHttpError(409, str(fallback or "active turn cannot accept message"), {
                "active_stream_id": active,
                "fallback": fallback,
                "delivery_uncertain": fallback == "gateway_steer_uncertain",
            })
        stream_id = result.get("stream_id") if isinstance(result, dict) else None
        stream_attached = True
        if stream_id:
            stream_attached = self._start_stream(
                sid,
                str(stream_id),
                session_request_id=self._current_session_request_id(sid),
            )
        status = result.get("status") if isinstance(result, dict) else None
        projected = {
            "status": str(status or "streaming"),
            "stream_id": stream_id,
            # These are the local WebUI stream journal's owner fields. They are
            # deliberately not exposed as prompt `run_id`/`mirror_token`: a
            # gateway-backed turn can publish a different remote run owner for
            # its approval/clarify request.
            "journal_run_id": None,
            "journal_mirror_token": None,
            "journal_execution_generation": None,
        }
        if not stream_attached:
            # The admission crossed the gateway but no per-turn worker owns the
            # stream, so no SSE events can reach this client. Report uncertain
            # custody instead of a clean streaming attachment.
            projected["delivery_uncertain"] = True
            projected["stream_attached"] = False
        operation_token = _operation_token(body)
        if operation_token is not None:
            # The token is local admission custody. Echo it only to the caller
            # that supplied it; it is never sent to the pinned REST endpoint.
            projected["operation_token"] = operation_token
        if isinstance(result, dict):
            for key in ("run_id", "mirror_token", "execution_generation", "generation"):
                if result.get(key) not in (None, ""):
                    target = {
                        "run_id": "journal_run_id",
                        "mirror_token": "journal_mirror_token",
                        "execution_generation": "journal_execution_generation",
                        "generation": "journal_execution_generation",
                    }[key]
                    projected[target] = result[key]
        if stream_id:
            try:
                status_payload = self._request(
                    "GET", "/api/chat/stream/status?stream_id=" + urllib.parse.quote(str(stream_id)),
                )
                journal_owner = _recovered_owner(status_payload, str(stream_id))
                projected.update({
                    "journal_run_id": journal_owner.get("run_id"),
                    "journal_mirror_token": journal_owner.get("mirror_token"),
                    "journal_execution_generation": journal_owner.get("execution_generation"),
                })
            except Exception:
                # Admission remains usable with stream_id; the durable native
                # worker retries the exact journal lookup before a new attempt.
                pass
        return projected

    def _stream_worker(
        self,
        session_id: str,
        stream_id: str,
        token: str | None = None,
        fresh: bool = False,
        session_request_id: int | None = None,
    ) -> None:
        max_reconnects = 3
        reconnects = 0
        token = token or self._claim_stream(
            stream_id,
            session_id=session_id if session_request_id is not None else None,
            session_request_id=session_request_id,
        )
        if token is None:
            return

        def stream_owned() -> bool:
            return self._owns_stream(stream_id, token) and (
                session_request_id is None
                or self._session_request_is_current(session_id, session_request_id)
            )

        try:
            while stream_owned():
                connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
                terminal = False
                try:
                    path = "/api/chat/stream?stream_id=" + urllib.parse.quote(stream_id)
                    stream_headers = self._headers()
                    stream_headers["Accept"] = "text/event-stream"
                    session_guard = self.session_stream_lock if session_request_id is not None else nullcontext()
                    with session_guard:
                        with _STREAM_CURSOR_LOCK:
                            if not self._owns_stream(stream_id, token) or (
                                session_request_id is not None
                                and not self._session_request_is_current_locked(session_id, session_request_id)
                            ):
                                return
                            self.stream_connections[token] = connection
                            cursor = _STREAM_CURSORS.get(stream_id)
                    if cursor:
                        stream_headers["Last-Event-ID"] = cursor
                    elif not fresh:
                        path += "&replay=1"
                    connection.request("GET", path, headers=stream_headers)
                    response = connection.getresponse()
                    if response.status >= 400:
                        raise BridgeHttpError(response.status, f"SSE HTTP {response.status}")
                    fresh = False
                    if connection.sock is not None:
                        connection.sock.settimeout(15.0)
                    event_name = "message"
                    event_id: str | None = None
                    data_lines: list[str] = []
                    while stream_owned():
                        try:
                            line = response.readline()
                        except socket.timeout:
                            break
                        if not line:
                            break
                        text = line.decode("utf-8", "replace").rstrip("\r\n")
                        if text.startswith("event:"):
                            event_name = text[6:].strip()
                        elif text.startswith("id:"):
                            event_id = text[3:].strip()
                        elif text.startswith("data:"):
                            data_lines.append(text[5:].lstrip())
                        elif text == "":
                            if data_lines:
                                if self._deliver_sse(
                                    event_name, "\n".join(data_lines), session_id, stream_id,
                                    token, event_id, session_request_id,
                                ):
                                    return
                            event_name = "message"
                            event_id = None
                            data_lines = []
                    if data_lines:
                        if self._deliver_sse(
                            event_name, "\n".join(data_lines), session_id, stream_id,
                            token, event_id, session_request_id,
                        ):
                            return
                    with self.stream_lock:
                        terminal = stream_id in self.stream_terminal
                    if terminal or not stream_owned():
                        return
                    reason = "SSE stream ended before completion"
                except Exception as exc:
                    if not stream_owned():
                        return
                    reason = str(exc)
                finally:
                    connection.close()
                    with _STREAM_CURSOR_LOCK:
                        self.stream_connections.pop(token, None)
                if reconnects >= max_reconnects:
                    session_guard = self.session_stream_lock if session_request_id is not None else nullcontext()
                    with session_guard:
                        with _stream_operation_lock(stream_id):
                            with _STREAM_CURSOR_LOCK:
                                if not stream_owned():
                                    return
                            cancelled = False
                            try:
                                cancel_result = self._request(
                                    "GET",
                                    "/api/chat/cancel?stream_id=" + urllib.parse.quote(stream_id),
                                )
                                cancelled = (
                                    isinstance(cancel_result, dict)
                                    and cancel_result.get("cancelled") is True
                                )
                            except Exception:
                                pass
                            with _STREAM_CURSOR_LOCK:
                                owns_after_cancel = stream_owned()
                            if not owns_after_cancel:
                                return
                            if cancelled:
                                try:
                                    self._fenced_session_event("message.complete", session_id, {
                                        "status": "interrupted", "error": reason,
                                        "cancelled": True, "terminal": True,
                                        "stream_end": True, "stream_id": stream_id,
                                    }, session_request_id)
                                except (OSError, ValueError, _StaleStreamDelivery):
                                    return
                            else:
                                # Do not tell the UI that the turn is finished while
                                # the server-side cancellation is unknown. Let
                                # recovery reattach or prove that the run ended.
                                try:
                                    self._fenced_session_event("session.recovery", session_id, {
                                        "type": "transport_uncertain",
                                        "recovery_control": True,
                                        "delivery_uncertain": True,
                                        "stream_id": stream_id,
                                        "message": "无法确认服务端流状态，正在恢复会话记录。",
                                    }, session_request_id)
                                except (OSError, ValueError, _StaleStreamDelivery):
                                    return
                    return
                reconnects += 1
                notice_guard = self.session_stream_lock if session_request_id is not None else nullcontext()
                with notice_guard:
                    with _stream_operation_lock(stream_id):
                        with _STREAM_CURSOR_LOCK:
                            owns_for_notice = stream_owned()
                        if not owns_for_notice:
                            return
                        try:
                            self._fenced_session_event("notice", session_id, {
                                "message": f"流式连接中断，正在重连（{reconnects}/{max_reconnects}）",
                                "stream_id": stream_id,
                            }, session_request_id)
                        except (OSError, ValueError, _StaleStreamDelivery):
                            return
                time.sleep(min(0.5 * (2 ** (reconnects - 1)), 4.0))

        finally:
            with _STREAM_CURSOR_LOCK:
                if _STREAM_OWNERS.get(stream_id) == (self, token):
                    _STREAM_OWNERS.pop(stream_id, None)
                    _STREAM_EPOCHS.pop(stream_id, None)
                    _STREAM_CURSORS.pop(stream_id, None)
                if self.stream_tokens.get(stream_id) == token:
                    self.stream_ids.discard(stream_id)
                    self.stream_terminal.discard(stream_id)
                    self.stream_tokens.pop(stream_id, None)
                    self.stream_pending.pop(stream_id, None)
                if self.stream_session_fences.get(stream_id) == (session_id, session_request_id):
                    self.stream_session_fences.pop(stream_id, None)

    def _cancel_stream(self, stream_id: str | None) -> str:
        """Cancel one server stream and classify whether the terminal edge is known."""
        if not stream_id:
            return "unknown"
        try:
            result = self._request(
                "GET", "/api/chat/cancel?stream_id=" + urllib.parse.quote(str(stream_id)),
            )
        except Exception:
            return "unknown"
        if not isinstance(result, dict):
            return "unknown"
        # The pinned endpoint's cancellation fields are authoritative even when
        # the optional generic `ok` wrapper is absent or false.
        if result.get("cancelled") is True:
            return "cancelled"
        if result.get("no_active_stream") is True or result.get("status") == "no_active_stream":
            return "no_active"
        return "unknown"

    def _dispatch_sse(
        self,
        event_name: str,
        raw: str,
        session_id: str,
        stream_id: str | None = None,
        session_request_id: int | None = None,
    ) -> bool:
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            payload = {"text": raw}
        if not isinstance(payload, dict):
            payload = {"value": payload}
        else:
            payload = dict(payload)
        payload = cast(dict[str, Any], payload)
        if event_name == "done" and not payload.get("text"):
            text = _done_text(payload)
            if text:
                payload["text"] = text
        provider_auth = (
            event_name in _PROVIDER_AUTH_EVENTS
            and _is_provider_auth_failure(payload, event_name)
        )
        provider_scope = _provider_auth_scope(event_name, payload) if provider_auth else None
        provider_auxiliary = provider_auth and provider_scope == "auxiliary_title"
        mapping = {
            "token": "message.delta",
            "interim_assistant": "message.interim",
            "reasoning": "reasoning.delta",
            "tool": "tool.start",
            "tool_complete": "tool.complete",
            "done": "message.complete",
            "stream_end": "message.complete",
            "cancel": "message.complete",
            "error": "message.complete",
            "apperror": "message.complete",
            "warning": "notice",
            "title": "session.title",
            "status": "status.update",
            "todo_state": "todo_state",
            "title_status": "title_status",
            "context_status": "context_status",
            "compressing": "compressing",
            "compressed": "compressed",
            "metering": "metering",
            "runtime_model": "runtime_model",
            "memory_status": "memory_status",
            "state_saved": "state_saved",
            "goal": "goal",
            "goal_continue": "goal_continue",
            "pending_steer_leftover": "pending_steer_leftover",
            "server_turn_started": "server_turn_started",
            "session-updated": "session-updated",
            "bg_task_complete": "bg_task_complete",
        }
        if event_name == "stream_end":
            payload["stream_end"] = True
        elif event_name in {"cancel", "error", "apperror"}:
            payload["terminal"] = True
        recovery_control = event_name == "apperror" and payload.get("recovery_control") is True
        if provider_auxiliary and not recovery_control:
            self._emit_provider_auth_event(
                session_id, "auxiliary_title", stream_id=stream_id,
                session_request_id=session_request_id, suppressed=True,
                completion=False,
            )
            return False
        if stream_id and event_name in {"stream_end", "cancel", "error", "apperror"} and not recovery_control:
            with self.stream_lock:
                if stream_id in self.stream_terminal:
                    return True
                self.stream_terminal.add(stream_id)
        if recovery_control:
            with _STREAM_CURSOR_LOCK:
                if stream_id:
                    _STREAM_CURSORS.pop(stream_id, None)
                    owner = _STREAM_OWNERS.get(stream_id)
                    if owner and owner[0] is self:
                        _STREAM_OWNERS.pop(stream_id, None)
                        _STREAM_EPOCHS.pop(stream_id, None)
                        self.stream_ids.discard(stream_id)
                        self.stream_tokens.pop(stream_id, None)
                        self.stream_pending.pop(stream_id, None)
                payload.setdefault("stream_id", stream_id)
            # The recovery notification is the one event that must survive
            # retirement of the old stream owner.  Do not let the stale-owner
            # delivery metadata suppress the notification itself.
            self.stream_delivery.metadata = None
            self._fenced_session_event("session.recovery", session_id, payload, session_request_id)
            return True
        if event_name in {"secret", "vault.unlock_prompt", "vault.code", "vault.save_login"}:
            payload.setdefault("session_id", session_id)
            request_id = "android-prompt-" + _prompt_identity(event_name, payload, stream_id)
            cancel_state = self._cancel_stream(stream_id)
            self._fenced_session_event("prompt.error", session_id, {
                "request_id": request_id,
                "kind": event_name,
                "retryable": False,
                "unsupported": True,
                "cancel_state": cancel_state,
                "delivery_uncertain": cancel_state == "unknown",
                "message": "Android gateway 不支持此类凭据提示，已拒绝显示或保存敏感信息。",
            }, session_request_id)
            self._fenced_session_event("notice", session_id, {
                "message": "服务端请求了 Android 尚不支持的凭据提示，已拒绝该提示。",
                "stream_id": stream_id,
            }, session_request_id)
            if cancel_state in {"cancelled", "no_active"}:
                self._fenced_session_event("message.complete", session_id, {
                    "status": "error",
                    "error": "Android gateway 不支持此类凭据提示。",
                    "unsupported": True,
                    "terminal": True,
                    "stream_end": True,
                    "stream_id": stream_id,
                }, session_request_id)
            else:
                self._fenced_session_event("session.recovery", session_id, {
                    "stream_id": stream_id,
                    "delivery_uncertain": True,
                    "reason": "unsupported credential prompt cancellation is unconfirmed",
                }, session_request_id)
            return True
        if event_name in {"approval", "clarify"}:
            payload.setdefault("session_id", session_id)
            self._emit_prompt(
                event_name,
                payload,
                stream_id=stream_id,
                session_id=session_id,
                session_request_id=session_request_id,
            )
            return False
        if provider_auth:
            self._emit_provider_auth_event(
                session_id, str(provider_scope or "primary"), stream_id=stream_id,
                session_request_id=session_request_id, suppressed=False,
                completion=True,
            )
            return True
        mapped = mapping.get(event_name)
        if mapped:
            if event_name == "tool" and "tool_id" not in payload and payload.get("tid") is not None:
                payload["tool_id"] = payload["tid"]
            if event_name == "tool_complete":
                if "tool_id" not in payload and payload.get("tid") is not None:
                    payload["tool_id"] = payload["tid"]
                if "result_text" not in payload and payload.get("preview") is not None:
                    payload["result_text"] = payload["preview"]
                if "summary" not in payload and payload.get("preview") is not None:
                    payload["summary"] = payload["preview"]
                if payload.get("is_error") and not payload.get("result"):
                    payload["result"] = {"error": payload.get("preview") or payload.get("summary") or "工具执行失败"}
            if event_name == "cancel":
                if payload.get("status") in {"cancelled", "canceled"} or not payload.get("status"):
                    payload["status"] = "interrupted"
            elif event_name == "stream_end":
                if payload.get("status") in {"failed", "error"} or payload.get("failed") or payload.get("error"):
                    payload["status"] = "error"
                    payload.setdefault("error", payload.get("error") or "本轮对话失败")
                elif payload.get("status") in {"cancelled", "canceled", "interrupted"}:
                    payload["status"] = "interrupted"
                else:
                    payload.setdefault("status", "complete")
            elif event_name in {"error", "apperror"}:
                payload.setdefault("status", "error")
                payload.setdefault("error", payload.get("message") or payload.get("text") or "本轮对话出错")
            self._fenced_session_event(mapped, session_id, payload, session_request_id)
        return event_name in {"stream_end", "cancel", "error", "apperror"}

    def _handle_server_response(self, frame: dict[str, Any]) -> None:
        request_id = str(frame.get("id") or "")
        with self.server_request_lock:
            pending = self.server_requests.get(request_id)
            if not pending:
                if request_id.startswith("android-prompt-"):
                    if len(self.early_server_responses) >= 64:
                        self.early_server_responses.pop(next(iter(self.early_server_responses)))
                    self.early_server_responses[request_id] = dict(frame)
                return
            if request_id in self.server_request_inflight:
                return
            self.server_request_inflight.add(request_id)
        kind, payload, prompt_key = pending
        try:
            if frame.get("error"):
                error_payload = frame["error"] if isinstance(frame["error"], dict) else {}
                if error_payload.get("code") == -32001:
                    cancel_state = self._cancel_stream(
                        _prompt_owner_tuple(payload).get("stream_id")
                    )
                    raise BridgeHttpError(409, str(
                        error_payload.get("message") or "Android prompt owner changed"
                    ), {
                        "stale_owner": True,
                        "cancel_state": cancel_state,
                        "delivery_uncertain": cancel_state == "unknown",
                    })
                raise RuntimeError(str(error_payload.get("message") or "Android prompt response failed"))
            result = frame.get("result") or {}
            if not isinstance(result, dict):
                result = {}
            if kind == "approval":
                owner = _prompt_owner_tuple(payload)
                _validate_prompt_owner(self, payload, "approval")
                body = {
                    "session_id": payload.get("session_id"),
                    "approval_id": payload.get("approval_id") or payload.get("id") or "",
                    "choice": result.get("choice", "deny"),
                }
                body.update(_remote_owner_fields(owner))
                response = self._request("POST", "/api/approval/respond", body)
            elif kind == "clarify":
                answer = _clarify_answer(result)
                owner = _prompt_owner_tuple(payload)
                _validate_clarify_owner(self, payload)
                body = {
                    "session_id": payload.get("session_id"),
                    "clarify_id": payload.get("clarify_id") or payload.get("id") or "",
                    "answer": answer,
                    "response": answer,
                }
                body.update(_remote_owner_fields(owner))
                response = self._request("POST", "/api/clarify/respond", body)
            else:
                raise RuntimeError(f"Unsupported prompt type: {kind}")
            if isinstance(response, dict) and response.get("ok") is False:
                raise BridgeHttpError(409, str(response.get("error") or "Prompt was not accepted"))
        except Exception as exc:
            error_data = getattr(exc, "data", {}) if isinstance(exc, BridgeHttpError) else {}
            stale_cancel_state = error_data.get("cancel_state")
            retryable_gateway_conflict = (
                isinstance(exc, BridgeHttpError)
                and exc.status == 409
                and error_data.get("code") in _RETRYABLE_PROMPT_409_CODES
            )
            terminal = isinstance(exc, BridgeHttpError) and exc.status == 409 \
                and stale_cancel_state != "unknown" \
                and not retryable_gateway_conflict
            with self.server_request_lock:
                self.server_request_inflight.discard(request_id)
                if terminal:
                    current = self.server_requests.get(request_id)
                    if current == pending:
                        self.server_requests.pop(request_id, None)
                        if self.prompt_keys.get(prompt_key) == request_id:
                            self.prompt_keys.pop(prompt_key, None)
            if error_data.get("stale_owner") and stale_cancel_state in {"cancelled", "no_active"}:
                self._fenced_session_event("prompt.resolved", payload.get("session_id") or "", {
                    "request_id": request_id,
                    "kind": kind,
                    "stale_owner": True,
                    "cancel_state": stale_cancel_state,
                }, self._prompt_session_request_id(payload))
                return
            self._fenced_session_event("prompt.error", payload.get("session_id") or "", {
                "request_id": request_id,
                "kind": kind,
                "message": str(exc),
                "retryable": not terminal,
                "stale_owner": bool(error_data.get("stale_owner")),
                "cancel_state": stale_cancel_state,
                "delivery_uncertain": bool(error_data.get("delivery_uncertain"))
                or (False if terminal else True),
            }, self._prompt_session_request_id(payload))
            return
        with self.server_request_lock:
            current = self.server_requests.get(request_id)
            if current == pending:
                self.server_requests.pop(request_id, None)
                if self.prompt_keys.get(prompt_key) == request_id:
                    self.prompt_keys.pop(prompt_key, None)
            self.server_request_inflight.discard(request_id)
        self._fenced_session_event("prompt.resolved", payload.get("session_id") or "", {
            "request_id": request_id,
            "kind": kind,
        }, self._prompt_session_request_id(payload))

    def run(self) -> None:
        key = self.handler.headers.get("Sec-WebSocket-Key")
        if not key:
            _write_response(self.handler, 400, "missing websocket key")
            return
        accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
        self.handler.send_response(101, "Switching Protocols")
        self.handler.send_header("Upgrade", "websocket")
        self.handler.send_header("Connection", "Upgrade")
        self.handler.send_header("Sec-WebSocket-Accept", accept)
        self.handler.end_headers()
        self.handler.wfile.flush()
        self._event("gateway.ready", payload={"heartbeat": True, "change_events": True})
        try:
            # A browser can disappear without sending a close frame (radio
            # loss, process kill, or a half-open TCP connection).  Bound the
            # blocking frame read so the bridge can mark the session closed and
            # let its SSE workers stop instead of leaking forever.
            self.handler.connection.settimeout(30.0)
            fragment_opcode = None
            fragment_parts: list[bytes] = []
            while True:
                fin, opcode, raw = _read_ws_frame(self.handler.rfile)
                if opcode == 8:
                    break
                if opcode == 9:
                    with self.send_lock:
                        self.handler.wfile.write(_ws_frame(raw, opcode=10))
                        self.handler.wfile.flush()
                    continue
                if opcode == 0:
                    if fragment_opcode is None:
                        continue
                    fragment_parts.append(raw)
                    if not fin:
                        continue
                    opcode = fragment_opcode
                    raw = b"".join(fragment_parts)
                    fragment_opcode = None
                    fragment_parts = []
                elif opcode in {1, 2}:
                    if not fin:
                        fragment_opcode = opcode
                        fragment_parts = [raw]
                        continue
                else:
                    continue
                if opcode != 1:
                    continue
                frame = json.loads(raw.decode("utf-8"))
                if frame.get("method") == "stream.ack":
                    # ACK order is the WebSocket receive order, not RPC-thread scheduling.
                    self._ack_stream(frame.get("params") or {})
                elif "method" not in frame and frame.get("id") is not None:
                    self._handle_server_response(frame)
                else:
                    threading.Thread(target=self._dispatch, args=(frame,), daemon=True).start()
        except (ConnectionError, OSError, ValueError, json.JSONDecodeError):
            pass
        finally:
            self.closed.set()
            self.handler.close_connection = True
            with _STREAM_CURSOR_LOCK:
                connections = list(self.stream_connections.values())
                for sid, token in self.stream_tokens.items():
                    if _STREAM_OWNERS.get(sid) == (self, token):
                        _STREAM_OWNERS.pop(sid, None)
            for connection in connections:
                try:
                    if connection.sock is not None:
                        connection.sock.shutdown(socket.SHUT_RDWR)
                    connection.close()
                except OSError:
                    pass
            with self.session_stream_lock:
                session_connections = list(self.session_stream_connections.values())
                self.session_stream_tokens.clear()
                self.session_stream_connections.clear()
                self.session_stream_session_id = None
            for connection in session_connections:
                try:
                    if connection.sock is not None:
                        connection.sock.shutdown(socket.SHUT_RDWR)
                    connection.close()
                except OSError:
                    pass


def install(server_module) -> None:
    """Install the adapter on the pinned WebUI request handler."""
    original = server_module.Handler.do_GET
    auth_check = getattr(server_module, "check_auth_or_close", None)
    reset_auth = getattr(server_module, "reset_trusted_auth_request_state", None)
    if not callable(auth_check) or not callable(reset_auth):
        raise RuntimeError("Android gateway requires the WebUI authentication guard")

    def do_get(handler):
        parsed = urllib.parse.urlsplit(handler.path)
        upgrade = handler.headers.get("Upgrade", "").lower()
        if parsed.path == "/api/ws" and upgrade == "websocket":
            if handler.headers.get("Origin", "") != _SHELL_ORIGIN:
                _write_response(handler, 403, "invalid websocket origin")
                return
            # The pinned dispatcher normally resets per-request trusted-session
            # caches before auth. This upgrade intercept must preserve that step.
            reset_auth(handler)
            if not auth_check(handler, parsed):
                return
            if not handler.headers.get("Cookie", ""):
                _write_response(handler, 401, "authenticated WebUI cookie required")
                return
            _GatewayBridge(handler).run()
            return
        return original(handler)

    server_module.Handler.do_GET = do_get
