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
    """Small lifecycle model of the production store/coordinator/repository decisions.

    It mirrors the source markers asserted above; it is not Kotlin execution.
    """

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


class DraftStore:
    def __init__(self, initial=""):
        self.stored = initial

    def read(self):
        return self.stored

    def write(self, text):
        self.stored = text


class Owner:
    """Mirror ComposerAttachmentSelections text custody and release policy."""

    def __init__(self, store):
        self.store = store
        self.local_text = None
        self.restored_loaded = False
        self.persisted = None

    def _restored(self):
        if not self.restored_loaded:
            self.restored_loaded = True
            value = self.store.read()
            self.persisted = value if value else None
        return self.persisted

    @property
    def edited_text(self):
        return self.local_text if self.local_text is not None else self._restored()

    @edited_text.setter
    def edited_text(self, value):
        self.restored_loaded = True
        self.persisted = None
        self.local_text = value
        self.store.write(value or "")

    def release(self, clear_persisted_draft=False):
        if clear_persisted_draft:
            self.edited_text = None
        else:
            self.local_text = None
            self.restored_loaded = False
            self.persisted = None

    def draft_text(self, server_text=""):
        return self.edited_text or server_text

    def finish_confirmed_send(self):
        # finish(clearDraft=true): release() then editedText = "".
        self.release()
        self.edited_text = ""


class RepositoryModel:
    """Mirror InMemoryHermesUiRepository.rotateSession ownership transitions."""

    def __init__(self, store):
        self.store = store
        self.owner = Owner(store)
        self.sent = []

    def initial_admission(self):
        successor = Owner(self.store)
        self.owner.release(clear_persisted_draft=False)
        self.owner = successor
        return successor

    def explicit_switch(self):
        successor = Owner(self.store)
        self.owner.release(clear_persisted_draft=True)
        self.owner = successor
        return successor

    def confirmed_send(self, text):
        self.sent.append(text)
        self.owner.finish_confirmed_send()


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
    release_start = coord.index("fun release(clearPersistedDraft: Boolean = false)")
    release_body = coord[release_start:coord.index("\n    fun finish(result", release_start)]
    require(release_body, "if (clearPersistedDraft)", "explicit draft-clear branch")
    clear_branch = release_body[release_body.index("if (clearPersistedDraft)"):release_body.index("} else {")]
    require(clear_branch, "editedText = null", "destructive clear only when explicitly requested")
    keep_branch = release_body[release_body.index("} else {"):]
    if "editedText" in keep_branch or "drafts?.write" in keep_branch:
        raise AssertionError("non-destructive release must not write or clear persisted draft custody")
    require(coord, "editedText = \"\"", "confirmed send clears persisted draft")
    require(port, "attachmentOwner.coordinator.release(clearPersistedDraft = clearDraft)", "repository replacement release policy")
    initial_start = port.index("override fun prepareInitialAdmission(")
    initial_commit = port[initial_start:port.index("private fun rotateSession(", initial_start)]
    require(initial_commit, "rotateSession(custody, clearDraft = false)", "cold/admission draft adoption")
    if "rotateSession(custody, clearDraft = true)" in initial_commit:
        raise AssertionError("initial admission must preserve persisted draft custody")
    candidate_end = port.index("@Synchronized\n    override fun prepareInitialAdmission", port.index("override fun prepareCandidate("))
    candidate_body = port[port.index("override fun prepareCandidate("):candidate_end]
    require(candidate_body, "rotateSession(custody, clearDraft = true)", "known-session switch draft clear")
    replace_body = port[port.index("override fun replaceSession("):port.index("override fun begin(")]
    require(replace_body, "rotateSession(ComposerAttachmentOwner(), clearDraft = true)", "explicit session replacement draft clear")

    # Production shell stays a single composer bound to typed coordinator state; no auto-send/duplicate control.
    require(shell, "val draft = attachmentCoordinator.draftText(composer)", "restored draft renders into the existing composer")
    require(shell, "onDraftChanged = {\n                attachmentCoordinator.editedText = it", "edits persist through typed coordinator")
    if shell.count("BasicTextField(") != 1:
        raise AssertionError("must keep exactly one composer input")
    if ".send(" in store or "SendMessageIntent" in store or "/api/chat" in store:
        raise AssertionError("draft restoration must never send automatically")

    # Focused lifecycle regression: the process store survives owner replacement,
    # while confirmed send and explicit known-session switch clear it.
    model = DraftCustodyModel()
    model.edit("hello")
    assert model.reopen() == "hello"
    assert model.display() == "hello"
    assert model.sent == []
    model.edit("")
    model.reopen()
    assert model.display("Write a message…") == "Write a message…"

    # Cold relaunch with a persisted draft: the visible fallback coordinator sees
    # it before admission, and the freshly admitted session owner adopts it after
    # the pre-admission repository owner is released without clearing custody.
    cold_store = DraftStore("cold persisted draft")
    repo = RepositoryModel(cold_store)
    shell_fallback = Owner(cold_store)
    assert shell_fallback.draft_text() == "cold persisted draft"
    admitted = repo.initial_admission()
    assert cold_store.read() == "cold persisted draft"
    assert admitted.draft_text() == "cold persisted draft"
    shell_fallback.release()
    assert admitted.draft_text() == "cold persisted draft"
    assert repo.sent == []

    # Unbound/pre-session draft typed into the shell fallback, then first session
    # admission: the successor owner displays the persisted text, never auto-sends.
    pre_store = DraftStore()
    unbound_repo = RepositoryModel(pre_store)
    shell_fallback = Owner(pre_store)
    shell_fallback.edited_text = "pre-session draft"
    assert shell_fallback.draft_text() == "pre-session draft"
    first_owner = unbound_repo.initial_admission()
    assert first_owner.draft_text() == "pre-session draft"
    assert pre_store.read() == "pre-session draft"
    assert unbound_repo.sent == []

    # Confirmed send still clears persisted custody and does not restore old text.
    send_store = DraftStore()
    sending_repo = RepositoryModel(send_store)
    sending_repo.owner.edited_text = "send me"
    sending_repo.confirmed_send("send me")
    assert send_store.read() == ""
    assert Owner(send_store).draft_text() == ""
    assert sending_repo.sent == ["send me"]

    # Explicit switch from one known session to a different session clears too.
    switch_store = DraftStore()
    switching_repo = RepositoryModel(switch_store)
    switching_repo.owner.edited_text = "old session draft"
    successor = switching_repo.explicit_switch()
    assert switch_store.read() == ""
    assert successor.draft_text() == ""
    assert switching_repo.sent == []

    print("ISSUE123_STATIC_OK draft_persistence=app_private_atomic restore=single_composer clear=sent_and_session_switch no_auto_send")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as error:
        print(f"ISSUE123_STATIC_FAILED {error}", file=sys.stderr)
        raise SystemExit(1)
