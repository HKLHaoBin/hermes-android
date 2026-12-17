#!/usr/bin/env python3
"""Focused source contract for the Issue #118 native chat connection boundary."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "android/app/src/main/java/io/github/hermesandroid"
CONNECTION = MAIN / "NativeChatConnection.kt"
HOLDER = MAIN / "NativeChatStateHolder.kt"
HOST = MAIN / "ui/chat/HermesChatHost.kt"
ACTIVITY = MAIN / "MainActivity.kt"
TESTS = ROOT / "android/app/src/test/java/io/github/hermesandroid"


def require(text, marker, label):
    if marker not in text:
        raise AssertionError(f"missing {label}: {marker}")


def main():
    connection = CONNECTION.read_text(encoding="utf-8")
    holder = HOLDER.read_text(encoding="utf-8")
    host = HOST.read_text(encoding="utf-8")
    activity = ACTIVITY.read_text(encoding="utf-8")
    connection_test = (TESTS / "NativeChatConnectionTest.kt").read_text(encoding="utf-8")
    holder_test = (TESTS / "NativeChatStateHolderTest.kt").read_text(encoding="utf-8")

    require(connection, "snapshot.phase != HermesRuntime.Phase.RUNNING", "RUNNING admission")
    for field in ("port", "token", "webCookie", "pid", "startedAt", "runtimeJobId", "payloadId"):
        require(connection, f"val {field}:", f"identity field {field}")
    close_order = ["model.close()", "sessions.close()", "holder.retire()"]
    positions = [connection.find(item) for item in close_order]
    if any(position < 0 for position in positions) or positions != sorted(positions):
        raise AssertionError("replacement close order must be model, session, holder")
    require(connection, "bindSessions(snapshot, repository)", "shared admitted snapshot for sessions")
    require(connection, "NativeSessionActions.bind(repository)", "real session actions binding")
    require(connection, "NativeModelControlBinding.bind(admitted, repository", "real model binding")
    require(connection, "InMemoryHermesUiRepository", "single repository factory")
    require(connection, "override fun attach(observer: (HermesChatStateHolder?) -> Unit): AutoCloseable", "typed attach")

    require(holder, "override var state: HermesUiState by mutableStateOf(HermesUiState())", "observable immutable state")
    require(holder, "override val featurePort: HermesFeaturePort? = null", "deferred synchronous feature port")
    require(holder, "modelBinding.repository === repository", "same repository guard")
    for forbidden in ("HermesRuntime", "WebView", "HttpURLConnection", "CookieManager", "NativeSessionReader"):
        if forbidden in holder:
            raise AssertionError(f"state holder must not expose runtime/transport marker: {forbidden}")

    require(host, "interface HermesChatConnectionHost", "typed connection host")
    require(host, "fun HermesConnectedChatHost(", "typed attach/detach composable wiring")
    for forbidden in ("HermesRuntime", "NativeSessionActions", "NativeModelControlBinding", "WebView", "CookieManager", "HttpURLConnection"):
        if forbidden in host:
            raise AssertionError(f"HermesChatHost must stay typed-only: {forbidden}")

    require(activity, "NativeChatConnection.bind()", "production connection factory")
    require(activity, "HermesConnectedChatHost(", "production typed connection host")
    if "DeferredHermesChatHost" in activity:
        raise AssertionError("production launcher must use the admitted connection, not the deferred host")

    require(connection_test, "admitsOnlyRunningGenerationsWithCompleteIdentity", "generation admission test")
    require(connection_test, "replacementClosesModelThenSessionThenRetiresBeforeNewBind", "close order test")
    require(connection_test, "closeIsIdempotentAndDetachesRuntimeListener", "idempotent close test")
    require(connection_test, "staleCallbacksCannotPublishIntoSuccessorGeneration", "stale callback test")
    require(connection_test, "oneSharedRepositoryReachesSessionsModelBindingAndStateHolder", "shared repository test")
    require(connection_test, "realSessionListSelectAndHistoryAdmissionTiming", "session list/select/history timing test")
    require(holder_test, "bindUsesSharedRepositoryAndPublishesImmutableState", "holder shared repository test")
    require(holder_test, "retireIsIdempotentAndIgnoresLaterStaleRefresh", "holder stale refresh test")

    print("ISSUE118_STATIC_OK connection=typed shared_repository=single feature_port=deferred")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as error:
        print(f"ISSUE118_STATIC_FAILED {error}", file=sys.stderr)
        sys.exit(1)
