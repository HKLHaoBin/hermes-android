#!/usr/bin/env python3
"""Focused source/contract regression for Issue #123 unsent composer draft persistence.

Static source inspection plus a tiny store/coordinator model; no Kotlin, Gradle,
APK, CI, ADB or device execution is claimed.
"""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
JAVA = ROOT / "android/app/src/main/java/io/github/hermesandroid"
STORE = JAVA / "NativeComposerDraftStore.kt"
ACTIVITY = JAVA / "MainActivity.kt"
COORD = JAVA / "ui/chat/HermesChatAttachments.kt"
PORT = JAVA / "ui/HermesFeaturePort.kt"
SHELL = JAVA / "ui/chat/HermesChatShell.kt"


def require(text, marker, label):
    if marker not in text:
        raise AssertionError(f"missing {label}: {marker}")


def method_body(text, name):
    start = text.index(f"fun {name}(")
    return text[start:text.index("\n    }", start)]


class DraftCustodyModel:
    """Model only the production write/read/release contract; not Kotlin execution."""

    def __init__(self):
        self.stored = ""
        self.sent = []

    def reopen(self):
        return self.stored

    def edit(self, text):
        self.stored = text

    def display(self, server_text=""):
        return self.stored if self.stored else server_text

    def confirmed_send_clear(self):
        self.stored = ""

    def session_replaced(self):
        # Old owner releases before the successor reads; successor sees no old text.
        self.stored = ""

    def send(self, text):
        self.sent.append(text)


def main():
    store = STORE.read_text(encoding="utf-8")
    activity = ACTIVITY.read_text(encoding="utf-8")
    coord = COORD.read_text(encoding="utf-8")
    port = PORT.read_text(encoding="utf-8")
    shell = SHELL.read_text(encoding="utf-8")

    # Durable, app-private, atomic persistence boundary with explicit restore.
    for needle, label in (
        ("interface ComposerDraftPersistence", "typed persistence seam"),
        ("class NativeComposerDraftStore(context: Context) : ComposerDraftPersistence", "Android store"),
        ("context.applicationContext.noBackupFilesDir", "app-private non-backed-up location"),
        ("FileOutputStream(stage)", "staged write"),
        ("output.fd.sync()", "fsynced bytes"),
        ("Os.rename(stage.path, state.path)", "atomic publication"),
        ("override fun write(text: String)", "write boundary"),
        ("override fun read(): String", "read boundary"),
    ):
        require(store, needle, label)
    for forbidden in ("filesDir", "externalCacheDir", "getExternalFilesDir", "Environment.getExternalStorage"):
        if forbidden in store:
            raise AssertionError(f"draft custody must stay in app-private storage: {forbidden}")
    write_start = store.index("override fun write(text: String)")
    write_body = store[write_start:store.index("\n    }", write_start)]
    if "text.isEmpty()" not in write_body or "publish(ByteArray(0))" not in write_body:
        raise AssertionError("empty and oversized drafts must clear stale persisted text atomically")
    if "dryRun" in store or "submitTurn" in store or "startActivity" in store:
        raise AssertionError("draft custody must never send, launch or replay user text")

    # Production host installs the store before creating the native connection/composition.
    create = method_body(activity, "onCreate")
    create_norm = " ".join(create.split())
    require(create, "NativeComposerDraftStore.install(this)", "production installation")
    require(create, "val connection = NativeChatConnection.bind().also { it.start() }", "preserved connection")
    require(create_norm, "HermesConnectedChatHost( connectionHost = connection, onOpenConsole = ::showConsoleRoute,", "preserved native host")
    require(create_norm, "onOpenSessions = ::showSessionsRoute,", "preserved native host")
    if not create.index("NativeComposerDraftStore.install(this)") < create.index("val connection = NativeChatConnection.bind()"):
        raise AssertionError("draft custody must be installed before the native connection is bound")

    # Only the typed coordinator owns draft restoration/persistence; edits and confirmed clears flow through it.
    require(coord, "drafts: ComposerDraftPersistence? = ComposerDraftCustody.current()", "default process custody injection")
    require(coord, "ComposerAttachmentSelections<PreparedAttachment>({ it.envelope }, drafts)", "coordinator inherits typed custody")
    for needle in (
        "get() = localText ?: restoredDraftText()",
        "persistedDraft = drafts?.read()?.takeIf { it.isNotEmpty() }",
        "drafts?.write(value.orEmpty())",
    ):
        require(coord, needle, "coordinator persistence and restore")
    require(coord, "editedText = null", "session replacement releases persisted draft")
    require(coord, "editedText = \"\"", "confirmed send clears persisted draft")
    require(port, "attachmentOwner.coordinator.release()", "repository replacement releases the old owner")
    if not port.index("attachmentOwner.coordinator.release()") < port.index("attachmentOwner = custody"):
        raise AssertionError("old draft custody must be released before the successor owner is installed")

    # Production shell stays a single composer bound to typed coordinator state; no auto-send/duplicate control.
    require(shell, "val draft = attachmentCoordinator.draftText(composer)", "restored draft renders into the existing composer")
    require(shell, "onDraftChanged = {\n                attachmentCoordinator.editedText = it", "edits persist through typed coordinator")
    if shell.count("BasicTextField(") != 1:
        raise AssertionError("must keep exactly one composer input")
    if ".send(" in store or "SendMessageIntent" in store or "/api/chat" in store:
        raise AssertionError("draft restoration must never send automatically")

    # Focused lifecycle model: non-empty survives reopen, empty stays empty,
    # confirmed send and session replacement do not restore old text or auto-send.
    model = DraftCustodyModel()
    model.edit("hello")
    assert model.reopen() == "hello"
    assert model.display() == "hello"
    assert model.sent == []
    model.edit("")
    model.reopen()
    assert model.display("Write a message…") == "Write a message…"
    model.edit("draft123")
    model.confirmed_send_clear()
    model.reopen()
    assert model.display() == ""
    model.edit("old session draft")
    model.session_replaced()
    model.reopen()
    assert model.display() == ""
    assert model.sent == []

    print("ISSUE123_STATIC_OK draft_persistence=app_private_atomic restore=single_composer clear=sent_and_session_switch no_auto_send")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as error:
        print(f"ISSUE123_STATIC_FAILED {error}", file=sys.stderr)
        raise SystemExit(1)
