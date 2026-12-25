"""Focused source contract for the Issue #121 native Compose Sessions route.

The legacy-chat route is the Activity's showConsoleRoute/WebView surface. The Sessions
control must bind to the native Compose host and only reveal its in-host panel.
"""
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "android/app/src/main/java/io/github/hermesandroid"
ACTIVITY = MAIN / "MainActivity.kt"
HOST = MAIN / "ui/chat/HermesChatHost.kt"
SHELL = MAIN / "ui/chat/HermesChatShell.kt"
ENTRY = MAIN / "ui/chat/HermesSessionActions.kt"


def code(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)
    return " ".join(text.split())


def require(text: str, marker: str, label: str) -> None:
    if marker not in text:
        raise AssertionError(f"missing {label}: {marker}")


def method(text: str, name: str) -> str:
    start = text.index(f"fun {name}(")
    return text[start:text.index("\n    }", start)]


def main() -> int:
    activity = ACTIVITY.read_text(encoding="utf-8")
    host = code(HOST)
    shell = code(SHELL)
    entry = code(ENTRY)

    # Production callback: Sessions is wired to a native route, never to the console.
    create = method(activity, "onCreate")
    normalized_create = " ".join(create.split())
    require(
        normalized_create,
        "HermesConnectedChatHost( connectionHost = connection, onOpenConsole = ::showConsoleRoute,",
        "production Sessions callback",
    )
    require(
        normalized_create,
        "onOpenSessions = ::showSessionsRoute,",
        "production Sessions callback",
    )
    sessions_route = " ".join(method(activity, "showSessionsRoute").split())
    require(sessions_route, "fun showSessionsRoute() { showChatRoute()", "native Sessions route")
    for legacy in ("showConsoleRoute", "consoleVisible", "web.visibility", "chatView.visibility"):
        if legacy in sessions_route:
            raise AssertionError(f"Sessions route must not touch legacy chat/WebView state: {legacy}")
    chat_route = " ".join(method(activity, "showChatRoute").split())
    for marker in ("consoleVisible = false", "chatView.visibility = View.VISIBLE", "web.visibility = View.GONE"):
        require(chat_route, marker, "native chat visibility route")

    # Callback reaches the Sessions control through the typed Compose host seam.
    connected = " ".join(host[host.index("fun HermesConnectedChatHost("):].split())
    require(connected, "onOpenSessions: () -> Unit = {}", "connected Sessions callback input")
    require(connected, "onOpenSessions = onOpenSessions,", "connected host callback forwarding")
    chat = " ".join(host[host.index("fun HermesChatHost("):host.index("fun HermesConnectedChatHost(")].split())
    require(chat, "onOpenSessions: () -> Unit = {}", "host Sessions callback input")
    require(chat, "onOpenSessions = onOpenSessions,", "host callback forwarding")
    require(shell, "sessionActions: HermesSessionActions? = null, onOpenSessions: () -> Unit = {},", "shell Sessions callback")
    require(shell, "onOpenConsole = onOpenConsole, sessionActions = sessionActions, onOpenSessions = onOpenSessions, )", "header forwarding")
    require(shell, "if (sessionActions != null) SessionEntry(sessionActions, surface, onOpenSessions)", "SessionEntry binding")

    # The Sessions control restores the native route before presenting the Compose panel.
    click = entry[entry.index('label = stringResource(R.string.sessions_button)'):entry.index("if (!open || input.stopped) return")]
    require(click, "onOpenSessions()", "native Sessions route before opening panel")
    require(click, "open = true", "native Sessions panel visibility")
    if click.index("onOpenSessions()") > click.index("open = true"):
        raise AssertionError("Sessions must restore the native route before opening the panel")
    for legacy in ("onOpenConsole", "showConsoleRoute", "consoleVisible", "WebView", "web.visibility"):
        if legacy in entry:
            raise AssertionError(f"Sessions control must not reach the legacy chat route: {legacy}")

    # The panel stays visible in Compose and preserves list/create/close actions and data.
    require(entry, "Dialog(onDismissRequest = { open = false })", "native Compose Sessions dialog")
    for key in ("sessions_close", "sessions_refresh", "sessions_new"):
        require(entry, f"SessionButton(stringResource(R.string.{key})", f"Sessions panel control {key}")
    require(entry, "itemsIndexed(input.catalog.rows", "existing session list rendering")
    require(entry, "input.dispatch(Intent.Select(row.id))", "session switching through owner intent")
    if re.search(r"replaceSession\(|deleteSession\(|removeSession\(", entry):
        raise AssertionError("Sessions panel must not delete or replace session data")

    print("ISSUE121_STATIC_OK sessions_route=native_compose legacy_route=unreachable panel=list_create_close")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as error:
        print(f"ISSUE121_STATIC_FAILED {error}", file=sys.stderr)
        raise SystemExit(1)
