#!/usr/bin/env python3
"""Production-source contracts for Issue #38's native Compose chat shell."""

from __future__ import annotations

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "android/app/src/main"
JAVA = APP / "java/io/github/hermesandroid"
CHAT = JAVA / "ui/chat"
MAIN_ACTIVITY = JAVA / "MainActivity.kt"


def require(text: str, needle: str, label: str) -> None:
    if needle not in text:
        raise AssertionError(f"{label}: missing {needle!r}")


def main() -> int:
    host_path = CHAT / "HermesChatHost.kt"
    shell_path = CHAT / "HermesChatShell.kt"
    host = host_path.read_text(encoding="utf-8")
    shell = shell_path.read_text(encoding="utf-8")
    activity = MAIN_ACTIVITY.read_text(encoding="utf-8")
    chat_source = f"{host}\n{shell}"

    require(host, "interface HermesChatStateHolder", "chat host")
    require(host, "class DeferredHermesChatHost", "deferred host")
    require(host, "HermesUiState", "typed state contract")
    require(host, "HermesFeaturePort?", "typed feature port boundary")
    require(host, "HermesUiRepository?", "typed repository boundary")
    require(host, "SendMessageIntent", "typed send boundary")
    require(host, "StopIntent", "typed stop boundary")
    require(host, "DEFERRED", "deferred action result")
    require(host, "no transport, platform, or runtime behavior", "action boundary")

    for needle in (
        "@Composable\nfun HermesChatShell(",
        "LazyColumn(",
        "items = state.messages",
        "key = { message -> message.id }",
        "session?.title",
        "SessionStatus.LOADING",
        "ConnectionStatus.CONNECTING",
        "ConnectionStatus.DISCONNECTED",
        "ConnectionStatus.ERROR",
        "BasicTextField(",
        'tag = "hermes-chat-send"',
        'tag = "hermes-chat-stop"',
        'tag = "hermes-chat-console"',
        'testTag("hermes-chat-messages")',
        'testTag("hermes-chat-error")',
        "contentDescription = description",
        "val transcriptDescription = stringResource(R.string.transcript_description)",
        ".semantics { contentDescription = transcriptDescription }",
        "LocalHermesTokens.current",
        "LocalHermesReducedTransparency.current",
        "tokens.motion.fadeIn",
        "tokens.surfaces.surfaceFor(reducedTransparency)",
        "SendMessageIntent(",
        "StopIntent(",
    ):
        require(shell, needle, "Compose chat shell")

    for needle in (
        "ComposeView",
        "HermesTheme {"):
        require(activity, needle, "native primary surface")
    require(activity, "HermesConnectedChatHost(", "native chat host wiring")
    require(activity, "private var consoleVisible = false", "secondary console route")
    require(activity, "private fun showConsoleRoute()", "secondary console entry")
    require(activity, "private fun showChatRoute()", "native chat entry")
    require(activity, "window.hermesOpenConsole", "official dashboard console route")
    require(activity, "CookieManager.getInstance().setCookie", "official dashboard cookie boundary")
    require(activity, "installDashboardHistoryScript", "dashboard history preservation")
    require(activity, "event.origin !== parentOrigin", "dashboard message origin boundary")
    require(activity, "event.source !== window.parent", "dashboard message source boundary")
    require(activity, "AssetServer.handle", "AssetServer boundary")
    require(activity, "web.canGoBack()", "dashboard back behavior")
    require(activity, "NativeChatConnection.bind()", "live production connection")
    if "DeferredHermesChatHost" in activity:
        raise AssertionError("production launcher must not use the deferred host")

    forbidden_chat_patterns = (
        r"HermesRuntime",
        r"\bWebView\b",
        r"AssetServer",
        r"\b(?:OkHttp|Retrofit|HttpURLConnection|URLConnection|Socket)\b",
        r"\b(?:ContentResolver|FileInputStream|FileOutputStream|java\.io\.File)\b",
        r"AttachmentCapabilityAdapter",
        r"android\.net\.",
        r"android\.webkit\.",
    )
    for pattern in forbidden_chat_patterns:
        if re.search(pattern, chat_source):
            raise AssertionError(f"chat Compose boundary contains forbidden API: {pattern}")

    if "InMemoryHermesUiRepository" in activity:
        raise AssertionError("production entry must not install the contract-test repository")
    if re.search(r"connection\s*=\s*ConnectionState\([^)]*CONNECTED", host, re.DOTALL):
        raise AssertionError("deferred host must not present a fake connected state")
    require(shell, "HermesSessionInfoSidebarHost(", "session information host connection")
    if re.search(r"(model picker|attachment picker|attachment upload|upload transport)", chat_source, re.IGNORECASE):
        raise AssertionError("Issue #39/#41 features must remain outside the chat shell")

    print("ISSUE38_STATIC_OK native_compose_chat_shell=connected console_route=preserved")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
