#!/usr/bin/env python3
"""Focused production-reachability contract for Issue #111 native model controls wiring.

Source/static checks only. No Kotlin/Gradle/JUnit, APK, CI, ADB or device execution.
"""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "android/app/src/main/java/io/github/hermesandroid"
CHAT = MAIN / "ui/chat"
ACTIVITY = MAIN / "MainActivity.kt"
CONNECTION = MAIN / "NativeChatConnection.kt"
HOLDER = MAIN / "NativeChatStateHolder.kt"
HOST = CHAT / "HermesChatHost.kt"
CONTROLS = CHAT / "HermesModelControls.kt"
CONNECTION_TEST = ROOT / "android/app/src/test/java/io/github/hermesandroid/NativeChatConnectionTest.kt"
HOLDER_TEST = ROOT / "android/app/src/test/java/io/github/hermesandroid/NativeChatStateHolderTest.kt"


def require(text, marker, label):
    if marker not in text:
        raise AssertionError(f"missing {label}: {marker}")


def method(text, name):
    start = text.index(f"fun {name}(")
    return " ".join(text[start:text.index("\n    }", start)].split())


def main():
    activity = ACTIVITY.read_text(encoding="utf-8")
    connection = CONNECTION.read_text(encoding="utf-8")
    holder = HOLDER.read_text(encoding="utf-8")
    host = HOST.read_text(encoding="utf-8")
    controls = CONTROLS.read_text(encoding="utf-8")
    connection_test = CONNECTION_TEST.read_text(encoding="utf-8")
    holder_test = HOLDER_TEST.read_text(encoding="utf-8")

    # 1. Production MainActivity owns one admitted connection on the main thread.
    require(activity, "import io.github.hermesandroid.ui.chat.HermesConnectedChatHost", "typed connection host import")
    require(activity, "private var chatConnection: NativeChatConnection? = null", "activity-scoped connection owner")
    if "DeferredHermesChatHost" in activity:
        raise AssertionError("production launcher must not use the deferred host")
    create = method(activity, "onCreate")
    require(create, "val connection = NativeChatConnection.bind().also { it.start() }", "main-thread connection start")
    require(create, "chatConnection = connection", "activity retains the connection")
    require(
        create,
        "HermesConnectedChatHost( connectionHost = connection, onOpenConsole = ::showConsoleRoute, "
        "attachmentHost = chatAttachmentHost, onOpenSessions = ::showSessionsRoute, )",
        "typed attach/detach host",
    )
    if "HermesChatHost(" in activity:
        raise AssertionError("MainActivity must route through HermesConnectedChatHost, not HermesChatHost directly")
    destroy = method(activity, "onDestroy")
    require(destroy, "chatConnection?.close()", "connection close on Activity destruction")
    if not destroy.index("chatConnection?.close()") < destroy.index("super.onDestroy()"):
        raise AssertionError("connection must close before Activity teardown completes")

    # 2. Production identity, single repository and required teardown order stay intact (#118).
    for marker, label in (
        ("NativeModelControlBinding.bind(admitted, repository, { false })", "live model binding factory"),
        ("NativeSessionActions.bind(repository)", "real session owner binding"),
        ("InMemoryHermesUiRepository", "single shared repository"),
        ("NativeChatRuntimeIdentity.admit(snapshot)", "runtime generation admission"),
    ):
        require(connection, marker, label)
    close_order = ["model.close()", "sessions.close()", "holder.retire()"]
    positions = [connection.find(item) for item in close_order]
    if any(position < 0 for position in positions) or positions != sorted(positions):
        raise AssertionError("generation close order must stay model, session, holder")
    require(connection, "class NativeChatConnection", "connection class")
    require(connection, "override fun attach(observer: (HermesChatStateHolder?) -> Unit): AutoCloseable", "typed attach")
    require(connection, "requireMain()", "main-thread enforcement")

    # 3. Typed session-selection exposure through the connection/host seam only.
    require(connection, "val sessionActions: HermesSessionActions? get() = null", "typed session surface seam")
    require(connection, "override val sessionActions: HermesSessionActions get() = actions.state", "production session snapshot")
    require(connection, "opened.sessionActions?.let(generation.holder::publishSessionActions)", "session snapshot publication")
    require(holder, "override var sessionActions: HermesSessionActions? by mutableStateOf(null)", "observable typed session snapshot")
    require(holder, "internal fun publishSessionActions(actions: HermesSessionActions)", "holder session publication")
    require(holder, "NativeChatStateHolder.publishSessionActions must run on the main thread", "session publication owner thread")
    require(holder, "override val featurePort: HermesFeaturePort? = null", "deferred synchronous feature port preserved")
    retire = holder[holder.index("internal fun retire()"):]
    if "sessionActions = null" not in retire or "modelBinding = null" not in retire:
        raise AssertionError("retire must clear the model binding and typed session snapshot")

    # 4. Typed state holder and binding reach HermesChatHost -> HermesModelControls.
    require(host, "val sessionActions: HermesSessionActions? get() = null", "typed session holder input")
    connected = " ".join(host[host.index("fun HermesConnectedChatHost("):].split())
    require(connected, "connectionHost.attach { holder = it }", "typed attach")
    require(connected, "onDispose { attachment.close() }", "typed detach")
    require(
        connected,
        "HermesChatHost( stateHolder = current, onOpenConsole = onOpenConsole, "
        "attachmentHost = attachmentHost ?: current.attachments, sessionActions = current.sessionActions, "
        "onOpenSessions = onOpenSessions, )",
        "host seam forwards holder, attachment and typed session surface",
    )
    chat = " ".join(host[host.index("fun HermesChatHost("):host.index("fun HermesConnectedChatHost(")].split())
    require(chat, "val binding = stateHolder.modelBinding", "holder model binding consumed")
    require(chat, "HermesChatActionDispatcher(stateHolder.repository, stateHolder.featurePort, binding, stateHolder.submitText)", "live binding passed to dispatcher")
    require(chat, "HermesModelControls( state = state, actions = actions, surface = surface,", "model controls receive dispatched state")
    require(chat, "else binding::nextToken", "live binding token source")
    require(host, "internal val modelBinding: HermesModelControlPort? = null,", "dispatcher model binding boundary")
    require(controls, "val binding = actions.modelBinding", "rendered controls read live model binding")
    require(controls, "binding.submit(intent, current)", "controls submit through live binding")
    require(controls, "binding.refresh(session.fence, current)", "controls refresh through live binding")
    require(controls, "val session = state.session ?: return", "controls require an admitted session")
    require(
        controls,
        "binding != null && actions.sameRepository && actions.isCurrent(session.fence) && state.modelReady()",
        "controls require shared repository and READY session",
    )

    # 5. Composables stay typed-only; binding construction stays below the Compose seam.
    composables = host + "\n" + controls
    for forbidden in (
        "NativeChatConnection", "NativeChatStateHolder", "NativeModelControlBinding", "NativeModelActions",
        "NativeSessionActions", "HermesRuntime", "WebView", "CookieManager", "InMemoryHermesUiRepository",
    ):
        if forbidden in composables:
            raise AssertionError(f"Compose presentation must stay typed-only: {forbidden}")
    for forbidden in ("NativeModelControlBinding", "NativeModelActions"):
        if forbidden in activity:
            raise AssertionError(f"MainActivity must not construct model adapters directly: {forbidden}")

    # 6. Focused Kotlin fixtures cover the typed session snapshot and stale generation fence.
    require(connection_test, "override val sessionActions: HermesSessionActions = sessionSurface()", "fixture typed session surface")
    require(
        connection_test,
        "assertSame(harness.sessions.single().sessionActions, holder.sessionActions)",
        "holder receives production session snapshot",
    )
    require(connection_test, "assertNull(oldHolder.sessionActions)", "retired generation cannot publish session surface")
    require(holder_test, "fun sessionSurfaceIsObservableMainThreadOnlyAndClearedOnRetire", "holder session surface regression")

    print("ISSUE111_STATIC_OK production_connection=NativeChatConnection model_binding=live session_surface=typed feature_port=deferred")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as error:
        print(f"ISSUE111_STATIC_FAILED {error}", file=sys.stderr)
        sys.exit(1)
