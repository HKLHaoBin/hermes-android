"""Focused source contracts for #104 native first-use admission."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "android/app/src/main/java/io/github/hermesandroid"
TEST = ROOT / "android/app/src/test/java/io/github/hermesandroid"


def read(path):
    return path.read_text(encoding="utf-8")


class NativeSessionFirstUseSourceTests(unittest.TestCase):
    def test_actions_capture_creation_proof_and_use_one_initial_path(self):
        actions = read(MAIN / "NativeSessionActions.kt")
        for marker in (
            "creatorTicket: Long?",
            "createdResult: Result.Created?",
            "custodyRevision: Long?",
            "historyAttempted: Boolean",
            "pending.created && pending.initialAdmission",
            "admitInitialCreated(pending, original)",
            "owner.admitInitialCandidate",
            "owner.invalidateInitialAdmission()",
            "priorSelection != owner.state.selected",
            "write.custodyRevision != repository.attachmentOwner.coordinator.custodyRevision",
        ):
            self.assertIn(marker, actions)
        self.assertEqual(actions.count("startCreate("), 2)
        self.assertNotIn("replaceSession(", actions)

    def test_owner_initial_read_is_bounded_exact_and_atomic(self):
        owner = read(MAIN / "NativeSessionOwner.kt")
        initial = owner.split("fun admitInitialCandidate(", 1)[1].split(
            "fun invalidateInitialAdmission", 1
        )[0]
        for marker in (
            "expectedSelection: SessionFence?",
            "listing == listGeneration",
            "selection == readGeneration",
            "snapshot.selected == expectedSelection",
            "repository.state.sessionFence == expectedSelection",
            "prepareInitialAdmission(expectedSelection, candidateId, token)",
            "reply.fence != intent.fence",
            "reply.operationToken != token",
            "admission.commit(reply)",
            "++readGeneration",
            "snapshot = snapshot.copy(selected = intent.fence, history = phase)",
        ):
            self.assertIn(marker, initial)
        self.assertIn("submit(::admissionIsCurrent, { readSession.invoke(intent) }, failure)", initial)
        self.assertEqual(owner.count("submitHistory("), 3)

    def test_focused_fixtures_cover_null_prior_failure_and_custody(self):
        actions_test = read(TEST / "NativeSessionActionsTest.kt")
        first_use_test = read(TEST / "NativeSessionFirstUseTest.kt")
        for marker in (
            "firstUseWithNullSelectionReadsOnce",
            "firstUseReadFailurePreservesNullSelection",
            "priorSelectionRetainsCustody",
            "custodyMutationInvalidates",
            "assertEquals(listOf(1L), writes)",
            "assertNull(repository.state.sessionFence)",
            "assertFalse(handle.commit",
        ):
            self.assertIn(marker, actions_test + first_use_test)

    def test_later_list_promotes_non_null_first_use_before_one_shot_retirement(self):
        actions = read(MAIN / "NativeSessionActions.kt")
        fresh = actions.split("val listed = catalog.rows.any", 1)[1].split(
            "private fun admitCreated(", 1
        )[0]
        listed = fresh.index("listed && pending.created && original != null")
        initial = fresh.index("pending.created && pending.initialAdmission")
        self.assertLess(listed, initial)
        self.assertIn("admitCreated(pending, original)", fresh[listed:initial])
        self.assertNotIn("owner.invalidateInitialAdmission()", fresh[listed:fresh.index(
            "pending.created && original == null"
        )])
        retired = fresh[initial:]
        self.assertIn("owner.invalidateInitialAdmission()", retired)
        self.assertNotIn("admitCreated(pending, original)", retired)

    def test_null_first_use_listed_row_fails_closed_without_unsafe_selection(self):
        actions = read(MAIN / "NativeSessionActions.kt")
        fresh = actions.split("val listed = catalog.rows.any", 1)[1].split(
            "private fun admitCreated(", 1
        )[0]
        null_initial = fresh.index("pending.created && original == null && !pending.historyAttempted")
        null_failed = fresh.index("pending.created && original == null ->")
        fallback = fresh.index("else -> {")
        self.assertIn("admitInitialCreated(pending, original)", fresh[null_initial:null_failed])
        self.assertIn("candidate = pending.copy(history = null)", fresh[null_failed:fallback])
        self.assertNotIn("owner.select(pending.id)", fresh[null_initial:fallback])

    def test_unlisted_switch_requires_an_explicit_new_identity_and_clean_listed_owner(self):
        actions = read(MAIN / "NativeSessionActions.kt")
        start = actions.split("private fun startCreate(", 1)[1].split("override fun close", 1)[0]
        self.assertIn("val unlistedOrigin = cleanListedOwner(original)", start.split("worker.execute", 1)[0])
        self.assertIn("previousCatalog.rows.none { it.id == result.sessionId }", start)
        for marker in (
            "read.selected != original", "read.listing != ReadPhase.Ready",
            "read.catalog.rows.none { it.sessionId == session.sessionId }",
            "composer.draftText.isEmpty()", "coordinator.draftText(composer).isEmpty()",
            "coordinator.canDispatch(composer, null, null)", "result.sessionId == pending.id",
            "pending.creatorTicket == operation", "isCurrent(result, operation)",
        ):
            self.assertIn(marker, actions)
        initial = actions.split("private fun admitInitialCreated(", 1)[1].split("private fun owns(", 1)[0]
        self.assertIn("exactCreation(attempt)", initial)
        self.assertIn("attempt.unlistedOrigin === cleanListedOwner(original)", initial)
        self.assertIn("owner.admitInitialCandidate(attempt.id, original, ::canRead)", initial)
        self.assertNotIn("owner.select(", initial)

    def test_unlisted_switch_checks_empty_history_before_atomic_adoption(self):
        owner = read(MAIN / "NativeSessionOwner.kt")
        initial = owner.split("fun admitInitialCandidate(", 1)[1].split("fun invalidateInitialAdmission", 1)[0]
        commit = initial.index("admission.commit(reply)")
        for marker in ("expectedSelection != null", "reply.snapshot.messages.isNotEmpty()",
                       "reply.snapshot.session.running", "reply.snapshot.session.status != SessionStatus.READY"):
            self.assertIn(marker, initial[:commit])
        self.assertIn("awaitingListing = intent.fence.takeIf { expectedSelection != null }", initial[commit:])
        self.assertIn("selected != awaitingListing", owner)

    def test_editor_and_incoming_share_serialize_with_adoption_not_a_detached_owner(self):
        shell = read(MAIN / "ui/chat/HermesChatShell.kt")
        self.assertIn("onValueChange = { text -> editDraft(text, onDraftChanged) }", shell)
        self.assertIn("editDraft = ::editDraft", shell)
        self.assertIn("if (!editDraft(share.text)", shell)
        edit = shell.split("fun editDraft(", 1)[1].split("DisposableEffect(", 1)[0]
        self.assertIn("latestState.sessionFence != state.sessionFence", edit)
        self.assertIn("if (write == null) localEdit(text)", edit)
        self.assertIn("else if (!write(state.sessionFence, attachmentCoordinator, text)) return false", edit)
        actions = read(MAIN / "NativeSessionActions.kt")
        writer = actions.split("editDraft = { fence, editor, text ->", 1)[1].split("dispatch = { intent", 1)[0]
        self.assertEqual(writer.count("synchronized("), 1)
        locked = writer.split("synchronized(repository) {", 1)[1].split("\n                }", 1)[0]
        for guard in ("stopped()", "repository.state.sessionFence != fence",
                      "repository.attachmentOwner.coordinator !== editor"):
            self.assertLess(locked.index(guard), locked.index("editor.editedText = text"))
        port = read(MAIN / "ui/HermesFeaturePort.kt")
        initial = port.split("override fun prepareInitialAdmission(", 1)[1].split("private fun rotateSession(", 1)[0]
        commit = initial.split("override fun commit(", 1)[1]
        self.assertLess(commit.index("synchronized(this@InMemoryHermesUiRepository)"), commit.index("!proofIsCurrent()"))
        self.assertLess(commit.index("!proofIsCurrent()"), commit.index("rotateSession(custody, clearDraft = false)"))

    def test_picker_and_uri_only_share_use_the_same_live_attachment_owner(self):
        shell = read(MAIN / "ui/chat/HermesChatShell.kt")
        share = shell.split("host.setIncomingShareListener { share ->", 1)[1].split("onDispose", 1)[0]
        picker = shell.split("host.requestContentUri selected@{ uri ->", 1)[1].split("val backdrop", 1)[0]
        self.assertIn("latestHost !== host", share)
        self.assertIn("latestHost !== host", picker)
        self.assertEqual(picker.count("pendingPick.consume(request)"), 1)
        stream = share.split("share.uri != null && currentSession != null ->", 1)[1].split("} ?:", 1)[0]
        self.assertNotIn("share.text", stream)
        self.assertEqual(shell.count("attachmentCoordinator.select("), 2)
        for handler, operation, uri in ((stream, "operation", "share.uri"), (picker, "request.operation", "uri")):
            self.assertIn(f"attachmentCoordinator.select(adapter, {operation}, {uri}, current) "
                          f"{{ withAttachmentOwner({operation}, it) }}", " ".join(handler.split()))
        gate = shell.split("fun withAttachmentOwner(", 1)[1].split("DisposableEffect(", 1)[0]
        for check in ("latestActions !== actions", "latestState.sessionFence != fence",
                      "operation.sessionId != fence.sessionId", "guard(fence, attachmentCoordinator, change)"):
            self.assertIn(check, gate)
        actions = read(MAIN / "NativeSessionActions.kt")
        binding = actions.split("withAttachmentOwner = { fence, editor, change ->", 1)[1].split("editDraft =", 1)[0]
        self.assertEqual(binding.count("synchronized("), 1)
        locked = binding.split("synchronized(repository) {", 1)[1].split("\n                }", 1)[0]
        for check in ("!stopped()", "current.sessionFence == fence", "repository.attachmentOwner.coordinator === editor"):
            self.assertLess(locked.index(check), locked.index("change(current.composer)"))

    def test_attachment_reservation_and_settlement_exclude_adapter_io(self):
        source = read(MAIN / "ui/chat/HermesChatAttachments.kt")
        select = source.split("fun select(", 1)[1].split("fun request(", 1)[0]
        self.assertIn("pick(operation, uri, contentUri.lastPathSegment, composer, withOwner)", select)
        self.assertEqual(select.count("adapter.prepare("), 1)
        pick = source.split("fun pick(", 1)[1].split("private fun reservePick(", 1)[0]
        self.assertEqual(pick.count("prepare()"), 1)
        self.assertIn("withOwner { current -> if (current == read) reserved = reservePick(operation, uri, filename, current) } "
                      "val pending = reserved ?: return val result = prepare() "
                      "withOwner { current -> finishPick(pending, current, result) }", " ".join(pick.split()))
        reserve, finish = source.split("private fun reservePick(", 1)[1].split("private fun finishPick(", 1)
        self.assertLess(reserve.index("advanceCustodyRevision()"), reserve.index("ComposerAttachmentStatus.PREPARING"))
        self.assertIn("+ reserved", reserve)
        self.assertLess(finish.index("selections.none { it === reserved }"), finish.index("selections ="))
        self.assertIn("selections.filterNot { it === reserved }", finish)

    def test_hidden_failure_reports_refresh_without_enabling_a_spent_retry(self):
        actions = read(MAIN / "NativeSessionActions.kt")
        initial = actions.split("private fun admitInitialCreated(", 1)[1].split("private fun owns(", 1)[0]
        failure = initial.split("is CandidateResult.ReadFailed ->", 1)[1].split("CandidateResult.Rejected ->", 1)[0]
        self.assertIn("history = if (original == null) Phase.Failed else null", failure)
        self.assertIn("creation = Creation.CreatedUnverified", failure)
        self.assertIn("shownCandidate?.history ?: history", actions)
        self.assertIn("!pending.initialAdmission && read.listing == ReadPhase.Ready", actions)
        panel = read(MAIN / "ui/chat/HermesSessionActions.kt")
        self.assertIn('SessionButton(stringResource(R.string.sessions_retry_history)', panel.split("if (input.history == Phase.Failed)", 1)[1].split("\n            }", 1)[0])
        self.assertIn("R.string.session_notice_created_unverified", panel.split("Creation.CreatedUnverified ->", 1)[1].splitlines()[0])

    def test_initial_admission_late_callbacks_are_invalidated_by_generation_or_retirement(self):
        owner = read(MAIN / "NativeSessionOwner.kt")
        self.assertIn("ticket == candidateGeneration && exact() && admission.isCurrent()", owner)
        self.assertIn("admission.invalidate()", owner)
        self.assertIn("if (initialAdmissionHandle === admission) initialAdmissionHandle = null", owner)
        self.assertIn("owner.invalidateInitialAdmission()", read(MAIN / "NativeSessionActions.kt"))


if __name__ == "__main__":
    unittest.main()