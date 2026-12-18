#!/usr/bin/env python3
"""Focused production-reachability contract for Issue #122 paperclip picker wiring.

Source/static checks only. No Kotlin/Gradle/JUnit build, APK, ADB or device execution.
"""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "android/app/src/main/java/io/github/hermesandroid"
CHAT = MAIN / "ui/chat"
ACTIVITY = MAIN / "MainActivity.kt"
HOST = MAIN / "AndroidChatAttachmentHost.kt"
CHAT_HOST = CHAT / "HermesChatHost.kt"
SHELL = CHAT / "HermesChatShell.kt"


def require(text, marker, label):
    if marker not in text:
        raise AssertionError(f"missing {label}: {marker}")


def method(text, name):
    start = text.index(f"fun {name}(")
    return " ".join(text[start:text.index("\n    }", start)].split())


def main():
    activity = ACTIVITY.read_text(encoding="utf-8")
    host_source = HOST.read_text(encoding="utf-8")
    chat_host = CHAT_HOST.read_text(encoding="utf-8")
    shell = SHELL.read_text(encoding="utf-8")

    # 1. The visible paperclip is still the single Compose control and its typed host seam is preserved.
    for marker, label in (
        ('tag = "hermes-chat-attachment"', "one paperclip control"),
        ("onPickAttachment = pick@{", "paperclip action"),
        ("host.requestContentUri selected@{ uri ->", "picker callback"),
        ("attachmentCoordinator.select(adapter, request.operation, uri, current)", "prepared attachment selection"),
    ):
        require(shell, marker, label)
    if shell.count('tag = "hermes-chat-attachment"') != 1:
        raise AssertionError("the native chat must keep exactly one paperclip control")
    for forbidden in ('label = "📎📎"', 'description = "Import file"', 'tag = "hermes-chat-import"'):
        if forbidden in shell:
            raise AssertionError(f"paperclip fix must not add a second import control: {forbidden}")
    require(
        chat_host,
        "attachmentHost = attachmentHost ?: current.attachments,",
        "connected host forwards the production attachment host",
    )

    # 2. MainActivity owns one production attachment host and wires it into the connected Compose host.
    for marker, label in (
        ("private lateinit var chatAttachmentHost: AndroidChatAttachmentHost", "activity-scoped native host"),
        ("chatAttachmentHost = AndroidChatAttachmentHost(this)", "production host construction"),
        ("attachmentHost = chatAttachmentHost,", "host passed to Compose"),
        ("NativeChatConnection.bind().also { it.start() }", "live connection preserved"),
    ):
        require(activity, marker, label)
    create = method(activity, "onCreate")
    require(
        create,
        "HermesConnectedChatHost( connectionHost = connection, onOpenConsole = ::showConsoleRoute, "
        "attachmentHost = chatAttachmentHost, onOpenSessions = ::showSessionsRoute, )",
        "host reaches the connected Compose route",
    )
    if "DeferredHermesChatHost" in activity:
        raise AssertionError("production launcher must not use the deferred host")
    result = method(activity, "onActivityResult")
    require(
        result,
        "if (::chatAttachmentHost.isInitialized && chatAttachmentHost.onActivityResult(requestCode, "
        "resultCode, data)) return",
        "native picker result routed before WebView result handling",
    )
    if result.index("chatAttachmentHost.onActivityResult") > result.index("requestCode != REQUEST_FILES"):
        raise AssertionError("native picker result must be handled before the WebView picker branch")
    destroy = method(activity, "onDestroy")
    require(destroy, "chatAttachmentHost.cancel()", "picker callback canceled on Activity teardown")
    if not destroy.index("chatAttachmentHost.cancel()") < destroy.index("super.onDestroy()"):
        raise AssertionError("attachment host must be canceled before Activity destruction completes")

    # 3. The production adapter prepares bounded URI metadata and never fabricates a send success.
    for marker, label in (
        ("class AndroidChatAttachmentAdapter(resolver: ContentResolver) : HermesChatAttachmentAdapter", "adapter"),
        ("ContentUriAttachmentSource(AndroidContentUriReader(resolver))", "bounded content URI source"),
        ("override fun prepare(operation: AttachmentOperation, uri: Uri): AttachmentPreparationResult", "prepare"),
        ("source.prepare(operation, uri)", "production URI preparation"),
        ("AttachmentDeliveryResult.Unsupported(", "fail-closed deferred send"),
        ("AttachmentFailureCode.CAPABILITY_UNSUPPORTED", "unsupported send code"),
        ("AttachmentDraftRetention.PRESERVED", "draft preserved on deferred send"),
    ):
        require(host_source, marker, label)
    if "AttachmentDeliveryResult.Confirmed" in host_source or "AttachmentUploadResult.Confirmed" in host_source:
        raise AssertionError("picker host must not fabricate confirmed upload or turn success")

    # 4. Action/intent/result binding: one Android document picker, cancel preserves draft, errors never callback.
    for marker, label in (
        ("const val REQUEST_CODE = 7003", "isolated picker request code"),
        ('arrayOf("text/*", "image/*")', "supported text/image MIME filters"),
        ("Intent(Intent.ACTION_OPEN_DOCUMENT)", "document picker action"),
        ("addCategory(Intent.CATEGORY_OPENABLE)", "openable category"),
        ('type = "*/*"', "broad picker type paired with MIME filter"),
        ("putExtra(Intent.EXTRA_MIME_TYPES, SUPPORTED_MIME_TYPES.copyOf())", "explicit MIME filter"),
        ("addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)", "read grant"),
        ("intent.action = Intent.ACTION_GET_CONTENT", "vendor ROM GET_CONTENT fallback"),
        ("override fun requestContentUri(onSelected: (String) -> Unit)", "host request seam"),
        ("if (pending != null)", "single outstanding picker guard"),
        ("activity.startActivityForResult(intent, ChatAttachmentPickerContract.REQUEST_CODE)", "picker launch"),
        ("if (resultCode != Activity.RESULT_OK) return true", "cancel leaves draft untouched"),
        ("fun selectedUri(resultCode: Int, data: Intent?): String?", "result URI binding"),
        ("if (clip.itemCount != 1) return null", "single selection clip guard"),
        ("pending = null", "pending callback cleared"),
        ("fun cancel()", "teardown cancellation"),
        ("Toast.makeText(activity, message, Toast.LENGTH_LONG).show()", "visible user error"),
    ):
        require(host_source, marker, label)

    result_handler = host_source[host_source.index("fun onActivityResult("):host_source.index("fun cancel(")]
    if "pending = null" not in result_handler:
        raise AssertionError("picker result must clear the pending callback")
    if not result_handler.index("if (resultCode != Activity.RESULT_OK) return true") < result_handler.index("callback(uri)"):
        raise AssertionError("only a successful picker result may invoke the callback")
    if not result_handler.index("if (uri == null)") < result_handler.index("callback(uri)"):
        raise AssertionError("an invalid picker result must be rejected before callback")
    if result_handler.count("callback(uri)") != 1:
        raise AssertionError("a single picker result must invoke the callback at most once")

    print("ISSUE122_STATIC_OK paperclip=AndroidChatAttachmentHost picker=ACTION_OPEN_DOCUMENT "
          "mime=text/*,image/* cancel=preserves_draft send=deferred")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as error:
        print(f"ISSUE122_STATIC_FAILED {error}", file=sys.stderr)
        sys.exit(1)
