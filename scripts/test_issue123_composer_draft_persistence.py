#!/usr/bin/env python3
"""Focused source/contract regression for Issue #123 unsent composer draft persistence.

Static source inspection plus a tiny store/session/coordinator model; no Kotlin, Gradle,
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


class DraftStore:
    """Mirror NativeComposerDraftStore durable state with injected write/clear failures."""

    def __init__(self, initial="", fail_writes=False, fail_clears=False, erase_on_write_failure=False):
        self.durable = initial
        self.fail_writes = fail_writes
        self.fail_clears = fail_clears
        self.erase_on_write_failure = erase_on_write_failure
        self.writes = []

    def read(self):
        return self.durable

    def write(self, text):
        self.writes.append(text)
        if len(text.encode("utf-8")) > 1024 * 1024:
            # Oversized values are rejected and stale durable text is cleared.
            if not self.fail_clears:
                self.durable = ""
            return "REJECTED"
        if text == "":
            if self.fail_clears:
                # Durable clear unconfirmed; stale bytes can remain in this fault model.
                return "FAILED"
            self.durable = ""
            return "STORED"
        if self.fail_writes:
            if self.erase_on_write_failure and not self.fail_clears:
                self.durable = ""
            return "FAILED"
        self.durable = text
        return "STORED"


class DraftSession:
    """Mirror ComposerDraftSession process-level authority shared by every owner."""

    def __init__(self, store):
        self.store = store
        self.loaded = False
        self.latest = ""
        self.tombstone = False

    def read(self):
        if not self.loaded:
            self.loaded = True
            self.latest = self.store.read()
            self.tombstone = False
        return "" if self.tombstone else self.latest

    def accept_edit(self, value):
        self.loaded = True
        result = self.store.write(value)
        if result == "REJECTED":
            self.latest = ""
            self.tombstone = False
        else:
            # STORED and FAILED both keep the newest accepted edit for owner handoff.
            self.latest = value
            self.tombstone = False
        return result

    def clear(self):
        self.loaded = True
        self.latest = ""
        result = self.store.write("")
        # An unconfirmed clear still refuses every older persisted value in this process.
        self.tombstone = result != "STORED"
        return result


class Owner:
    """Mirror ComposerAttachmentSelections text custody and release policy."""

    def __init__(self, session):
        self.session = session
        self.local_text = None
        self.restored_loaded = False
        self.persisted = None

    def _restored(self):
        if not self.restored_loaded:
            self.restored_loaded = True
            value = self.session.read()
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
        if value is None or value == "":
            self.session.clear()
        else:
            self.session.accept_edit(value)

    def release(self, clear_persisted_draft=False):
        if clear_persisted_draft:
            self.edited_text = None
        else:
            # Non-destructive handoff drops only this owner's local copy.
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

    def __init__(self, store, session=None):
        self.store = store
        self.session = session or DraftSession(store)
        self.owner = Owner(self.session)
        self.sent = []

    def initial_admission(self):
        successor = Owner(self.session)
        self.owner.release(clear_persisted_draft=False)
        self.owner = successor
        return successor

    def explicit_switch(self):
        successor = Owner(self.session)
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

    # Durable, app-private, atomic persistence boundary with explicit restore and result-bearing writes.
    for needle, label in (
        ("interface ComposerDraftPersistence", "typed persistence seam"),
        ("enum class ComposerDraftWriteResult", "result-bearing write contract"),
        ("class NativeComposerDraftStore(context: Context) : ComposerDraftPersistence", "Android store"),
        ("context.applicationContext.noBackupFilesDir", "app-private non-backed-up location"),
        ("FileOutputStream(stage)", "staged write"),
        ("output.fd.sync()", "fsynced bytes"),
        ("Os.rename(stage.path, state.path)", "atomic publication"),
        ("override fun write(text: String): ComposerDraftWriteResult", "result-bearing write boundary"),
        ("override fun read(): String", "read boundary"),
        ("ComposerDraftWriteResult.STORED", "durable store acknowledgement"),
        ("ComposerDraftWriteResult.FAILED", "failed durable write result"),
        ("ComposerDraftWriteResult.REJECTED", "bounded oversized rejection result"),
        ("eraseStaleDurable()", "stale durable state removal after failed/unbounded write"),
        ("state.delete()", "verified empty or unlinked stale state fallback"),
        ("class ComposerDraftSession", "process-level custody authority"),
        ("clearedTombstone", "process-level cleared tombstone"),
        ("fun clear(): ComposerDraftWriteResult", "explicit clear operation"),
        ("clearedTombstone = result != ComposerDraftWriteResult.STORED", "failed clear tombstone"),
    ):
        require(store, needle, label)
    for forbidden in ("filesDir", "externalCacheDir", "getExternalFilesDir", "Environment.getExternalStorage"):
        if forbidden in store:
            raise AssertionError(f"draft custody must stay in app-private storage: {forbidden}")
    write_start = store.index("override fun write(text: String): ComposerDraftWriteResult")
    write_body = store[write_start:store.index("private fun publish(", write_start)]
    if "text.isEmpty()" not in write_body or "publish(bytes)" not in write_body:
        raise AssertionError("empty and normal drafts must publish through the atomic boundary")
    if "A persistence failure must not break typing or send behavior" in write_body:
        raise AssertionError("write failures must be result-bearing instead of silently swallowed")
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
    require(coord, "drafts: ComposerDraftSession? = ComposerDraftCustody.current()", "default process custody injection")
    require(coord, "ComposerAttachmentSelections<PreparedAttachment>({ it.envelope }, drafts)", "coordinator inherits typed custody")
    for needle in (
        "get() = localText ?: restoredDraftText()",
        "if (!restoredDraftLoaded) restoreDraft(drafts?.snapshot())",
        "return persistedDraft?.text?.takeIf { it.isNotEmpty() }",
        "drafts?.clear()",
        "drafts?.acceptEdit(value, origin)",
    ):
        require(coord, needle, "coordinator persistence and restore")
    release_start = coord.index("fun release(clearPersistedDraft: Boolean = false)")
    release_body = coord[release_start:coord.index("\n    fun finish(result", release_start)]
    require(release_body, "if (clearPersistedDraft)", "explicit draft-clear branch")
    clear_branch = release_body[release_body.index("if (clearPersistedDraft)"):release_body.index("} else {")]
    require(clear_branch, "editedText = null", "destructive clear only when explicitly requested")
    keep_branch = release_body[release_body.index("} else {"):]
    if "editedText" in keep_branch or "drafts?." in keep_branch or "session" in keep_branch:
        raise AssertionError("non-destructive release must not write or clear process-level draft custody")
    require(keep_branch, "localText = null", "non-destructive handoff only drops the old owner's local copy")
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
    require(replace_body, "rotateSession(ComposerAttachmentOwner(drafts), clearDraft = true)", "explicit session replacement draft clear")

    # Production shell stays a single composer bound to typed coordinator state; no auto-send/duplicate control.
    require(shell, "val draft = attachmentCoordinator.draftText(composer)", "restored draft renders into the existing composer")
    require(shell, "onDraftChanged = {\n                    attachmentCoordinator.editedText = it", "edits persist through typed coordinator")
    if shell.count("BasicTextField(") != 1:
        raise AssertionError("must keep exactly one composer input")
    if ".send(" in store or "SendMessageIntent" in store or "/api/chat" in store:
        raise AssertionError("draft restoration must never send automatically")

    # Confirmed send and explicit known-session switch clear durable custody; confirmed send also leaves
    # no restore path for the sent text.
    send_store = DraftStore()
    sending_repo = RepositoryModel(send_store)
    sending_repo.owner.edited_text = "send me"
    sending_repo.confirmed_send("send me")
    assert send_store.read() == ""
    assert Owner(sending_repo.session).draft_text() == ""
    assert sending_repo.sent == ["send me"]

    switch_store = DraftStore()
    switching_repo = RepositoryModel(switch_store)
    switching_repo.owner.edited_text = "old session draft"
    successor = switching_repo.explicit_switch()
    assert switch_store.read() == ""
    assert successor.draft_text() == ""
    assert switching_repo.sent == []

    # Non-destructive release keeps the shared draft and performs no write.
    handoff_store = DraftStore()
    handoff_session = DraftSession(handoff_store)
    handoff_repo = RepositoryModel(handoff_store, handoff_session)
    handoff_repo.owner.edited_text = "handoff draft"
    writes_before = list(handoff_store.writes)
    admitted = handoff_repo.initial_admission()
    assert handoff_store.writes == writes_before
    assert handoff_store.read() == "handoff draft"
    assert admitted.draft_text() == "handoff draft"

    # Cold relaunch with a persisted draft: the visible fallback coordinator sees
    # it before admission, and the freshly admitted session owner adopts it after
    # the pre-admission repository owner is released without clearing custody.
    cold_store = DraftStore("cold persisted draft")
    cold_session = DraftSession(cold_store)
    repo = RepositoryModel(cold_store, cold_session)
    shell_fallback = Owner(cold_session)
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
    pre_session = DraftSession(pre_store)
    unbound_repo = RepositoryModel(pre_store, pre_session)
    shell_fallback = Owner(pre_session)
    shell_fallback.edited_text = "pre-session draft"
    assert shell_fallback.draft_text() == "pre-session draft"
    first_owner = unbound_repo.initial_admission()
    assert first_owner.draft_text() == "pre-session draft"
    assert pre_store.read() == "pre-session draft"
    assert unbound_repo.sent == []

    # Regression: failed clear during confirmed send must not let a successor restore stale sent text.
    clear_send_store = DraftStore("sent text", fail_clears=True)
    clear_send_session = DraftSession(clear_send_store)
    clear_send_repo = RepositoryModel(clear_send_store, clear_send_session)
    assert clear_send_repo.owner.draft_text() == "sent text"
    clear_send_repo.confirmed_send("sent text")
    assert clear_send_store.read() == "sent text"  # stale disk remains because clear failed
    assert clear_send_session.read() == ""  # process tombstone refuses it
    assert Owner(clear_send_session).draft_text() == ""
    assert clear_send_repo.initial_admission().draft_text() == ""
    assert clear_send_repo.sent == ["sent text"]

    # Regression: failed clear during known-session switch must not carry old text into the successor.
    clear_switch_store = DraftStore("old session draft", fail_clears=True)
    clear_switch_session = DraftSession(clear_switch_store)
    clear_switch_repo = RepositoryModel(clear_switch_store, clear_switch_session)
    switched = clear_switch_repo.explicit_switch()
    assert clear_switch_store.read() == "old session draft"  # stale disk remains
    assert clear_switch_session.read() == ""
    assert switched.draft_text() == ""
    assert clear_switch_repo.sent == []

    # Regression: failed persistence write must carry the newest accepted draft across owner handoff
    # and never restore an older durable value.
    failed_store = DraftStore("older persisted draft", fail_writes=True)
    failed_session = DraftSession(failed_store)
    failed_repo = RepositoryModel(failed_store, failed_session)
    failed_repo.owner.edited_text = "newest accepted draft"
    assert failed_store.read() == "older persisted draft"  # write did not confirm
    assert failed_session.read() == "newest accepted draft"
    lifted = failed_repo.initial_admission()
    assert failed_repo.owner is lifted
    assert failed_store.writes == ["newest accepted draft"]  # non-destructive release performs no write
    assert lifted.draft_text() == "newest accepted draft"
    assert lifted.edited_text == "newest accepted draft"

    # Native store additionally erases older durable bytes after a failed write, so a later
    # process cannot resurrect the older disk value.
    failed_store_erased = DraftStore("older persisted draft", fail_writes=True, erase_on_write_failure=True)
    failed_repo_erased = RepositoryModel(failed_store_erased)
    failed_repo_erased.owner.edited_text = "newest accepted draft"
    assert failed_store_erased.read() == ""
    assert failed_repo_erased.initial_admission().draft_text() == "newest accepted draft"

    # Oversized edit is rejected, clears stale durable text, and does not retain the oversized value.
    oversized_store = DraftStore("stale prior draft")
    oversized_session = DraftSession(oversized_store)
    assert oversized_session.accept_edit("x" * (1024 * 1024 + 1)) == "REJECTED"
    assert oversized_store.read() == ""
    assert oversized_session.read() == ""

    print("ISSUE123_STATIC_OK draft_persistence=app_private_atomic restore=single_composer "
          "clear=sent_and_session_switch fail_closed=tombstone_and_handoff no_auto_send")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as error:
        print(f"ISSUE123_STATIC_FAILED {error}", file=sys.stderr)
        raise SystemExit(1)
