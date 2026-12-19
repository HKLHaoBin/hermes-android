"""Source contracts for #88; behavioral assertions live in NativeTurnProjectionTest.kt."""

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "android/app/src"
PKG = Path("java/io/github/hermesandroid")


def kotlin(tree: str, name: str) -> str:
    text = (SRC / tree / PKG / name).read_text(encoding="utf-8")
    return " ".join(re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S).split())


class NativeTurnProjectionSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.code = kotlin("main", "NativeTurnProjection.kt")
        cls.port = kotlin("main", "ui/HermesFeaturePort.kt")
        cls.fixtures = kotlin("test", "NativeTurnProjectionTest.kt")
        cls.main_activity = kotlin("main", "MainActivity.kt")

    def ordered(self, source: str, *markers: str) -> None:
        pos = 0
        for marker in markers:
            found = source.find(marker, pos)
            self.assertNotEqual(found, -1, marker)
            pos = found + len(marker)

    def test_narrow_binding_uses_admitted_reader_reducer_and_owner_lane(self) -> None:
        self.assertIn("internal class NativeTurnProjection(", self.code)
        self.assertIn("private val repository: NativeTurnRepository", self.code)
        self.assertIn("private val exchange: NativeTurnExchange", self.code)
        self.assertIn("private val ownerLane: (() -> Unit) -> Boolean", self.code)
        self.assertIn("internal interface NativeTurnBinding : AutoCloseable", self.code)
        self.assertIn(
            "fun attach(intent: SendMessageIntent, admission: NativeTurnExchange.Admission): Boolean",
            self.code,
        )
        self.assertIn("fun stopUncertain(intent: StopIntent): Boolean", self.code)
        self.assertIn("fun bind(", self.code)
        self.assertIn("val turns = repository as? NativeTurnRepository ?: return null", self.code)
        self.ordered(
            self.code,
            "override fun attach(",
            "intent.attachmentOperation != null || intent.attachmentSendRequest != null",
            "owner.fence != intent.fence || owner.operationToken != intent.operationToken",
            "exchange.stream(admission) ?: return false",
            "repository.prepareTurn(intent, owner.streamOwner)",
            "NativeTurn.pending(owner, handle.assistantMessageId)",
            "handle.project(state(initial))",
            "stream.subscribe(initial)",
            "snapshot -> onTurn(projection, snapshot)",
        )
        self.assertIn(
            "current.turn.reduce(current.owner, NativeTurnEvent.StopUncertain)",
            self.code,
        )
        self.assertIn(
            "snapshot.reduce(projection.owner, NativeTurnEvent.StopUncertain)",
            self.code,
        )
        self.assertIn("sessionStatus = turn.sessionStatus", self.code)
        self.assertIn("if (intent.targetOperationToken == null ||", self.code)
        self.assertIn("intent.targetOperationToken != current.owner.operationToken", self.code)
        self.assertNotRegex(
            self.code,
            r"\bimport\s+(?:android|androidx)\.|"
            r"\b(?:HttpURLConnection|openConnection|Socket|FrameJson|ReplyEvents|readFrames|"
            r"NativeActionQueue|NativeModelActions|NativeSessionOwner|NativeSessionReader|"
            r"HermesComposerAttachmentCoordinator|AttachmentOperationBinding|"
            r"AttachmentDeliveryResult|AttachmentDraft|MainActivity|HermesChatActionDispatcher|"
            r"HermesChatHost|SendSucceeded|SendFailed|Log|println)\b|"
            r"/api/|@Composable|exchange\.stop\(|\.cancel\(|draftText",
        )

    def test_close_detaches_locally_without_remote_replay(self) -> None:
        self.ordered(
            self.code,
            "override fun close()",
            "closed = true",
            "current = active active = null",
            "current?.let(::retire)",
            "private fun retire(projection: Active)",
            "projection.stream.close()",
            "projection.handle.detach()",
        )
        self.assertIn("if (!posted) detach(projection)", self.code)
        self.assertIn("if (closed || active !== projection) return", self.code)
        self.assertIn("if (!handle.isCurrent())", self.code)
        retire = self.code.split("private fun retire(", 1)[1].split("private fun state(", 1)[0]
        self.assertNotRegex(retire, r"exchange|stop\(|cancel|openConnection")

    def test_repository_lane_is_exact_fenced_and_preserves_guards(self) -> None:
        self.assertIn("data class NativeTurnState(", self.port)
        self.assertIn("interface NativeTurnRepository : HermesUiRepository", self.port)
        self.assertIn("fun prepareTurn(intent: SendMessageIntent, streamOwner: String): Turn?", self.port)
        self.assertIn("fun project(snapshot: NativeTurnState): Boolean", self.port)
        self.assertIn("fun settle(snapshot: NativeTurnState): ApplyResult", self.port)
        self.assertIn("fun detach()", self.port)
        self.assertIn(
            "ConditionalSessionRepository, ModelInventoryRepository, NativeTurnRepository",
            self.port,
        )
        self.assertIn("private var activeTurn: TurnHandle? = null", self.port)
        self.ordered(
            self.port,
            "override fun prepareTurn(intent: SendMessageIntent, streamOwner: String): NativeTurnRepository.Turn? {",
            "if (activeTurn != null || !isCurrent(intent.fence)) return null",
            "if (intent.attachmentOperation != null || intent.attachmentSendRequest != null) return null",
            "if (activeOperations[OperationKind.SEND]?.token != intent.operationToken) return null",
            "if (hasAttachmentCustody() || currentState.composer.attachments.isNotEmpty()) return null",
            'val userMessageId = "turn-user-$streamOwner"',
            'val assistantMessageId = "turn-assistant-$streamOwner"',
            "currentState.messages.any { it.id == userMessageId || it.id == assistantMessageId }",
            "TurnHandle(intent, streamOwner, userMessageId, assistantMessageId).also { activeTurn = it }",
        )
        for marker in (
            "private fun turnSendCurrent(handle: TurnHandle): Boolean =",
            "activeTurn === handle &&",
            "isCurrent(handle.intent.fence) &&",
            "activeOperations[OperationKind.SEND]?.token == handle.intent.operationToken &&",
            "matchesActiveSend(handle.intent.operationToken) &&",
            "!hasAttachmentCustody() &&",
            "currentState.composer.attachments.isEmpty()",
            "private fun turnMatches(handle: TurnHandle, snapshot: NativeTurnState): Boolean =",
            "snapshot.fence == handle.intent.fence &&",
            "snapshot.operationToken == handle.intent.operationToken &&",
            "snapshot.streamOwner == handle.streamOwner &&",
            "snapshot.assistant.id == handle.assistantMessageId",
        ):
            self.assertIn(marker, self.port)
        self.ordered(
            self.port,
            "private fun projectTurn(handle: TurnHandle, snapshot: NativeTurnState): Boolean {",
            "if (!turnSendCurrent(handle))",
            "if (!turnMatches(handle, snapshot) || !snapshot.running)",
            "if (!handle.projected)",
            "messages.any { it.id == handle.userMessageId || it.id == handle.assistantMessageId }",
            "val user = MessageState(handle.userMessageId, MessageRole.USER, handle.intent.text, MessageStatus.COMPLETE)",
            "messages = messages + user + snapshot.assistant",
            "session = session.copy(status = snapshot.sessionStatus, running = snapshot.running)",
            "if (messages.count { it.id == handle.userMessageId } != 1 ||",
            "messages.count { it.id == handle.assistantMessageId } != 1",
            "messages = messages.map { if (it.id == handle.assistantMessageId) snapshot.assistant else it }",
        )
        lane = self.port.split("private fun projectTurn(", 1)[1].split("private inner class TurnHandle(", 1)[0]
        self.assertNotRegex(
            lane,
            r"\b(?:models|contextUsage|workspace|terminal|attachmentOperation|attachmentOperations|draftText)\s*=(?!=)",
        )
        self.ordered(
            self.port,
            "private fun settleTurn(handle: TurnHandle, snapshot: NativeTurnState): ApplyResult {",
            "if (snapshot.running || !handle.projected)",
            "return when (snapshot.assistant.status)",
            "MessageStatus.COMPLETE ->",
            "SendSucceeded(handle.intent.fence, handle.intent.operationToken, snapshot.assistant)",
            "MessageStatus.FAILED, MessageStatus.STOPPED ->",
            'snapshot.assistant.status == MessageStatus.STOPPED ->',
            'HermesFeatureError(HermesErrorCode.FAILED, "Reply interrupted")',
            'snapshot.failureCode == HermesErrorCode.PROVIDER_AUTHENTICATION ->',
            'HermesFeatureError( HermesErrorCode.PROVIDER_AUTHENTICATION,',
            'else -> HermesFeatureError(HermesErrorCode.FAILED, "Reply failed")',
            "SendFailed(handle.intent.fence, handle.intent.operationToken, error)",
            "messages = if (stillProjected) updated.messages.map { if (it.id == handle.assistantMessageId) snapshot.assistant else it } else updated.messages",
        )
        settle = self.port.split("private fun settleTurn(", 1)[1].split("private inner class TurnHandle(", 1)[0]
        self.assertEqual(1, settle.count("SendSucceeded("))
        self.assertEqual(1, settle.count("SendFailed("))
        self.assertEqual(1, self.port.count("messages = upsertMessage(currentState.messages, result.message)"))
        self.assertIn("private fun upsertMessage(messages: List<MessageState>, message: MessageState): List<MessageState> =", self.port)
        self.assertIn("if (messages.any { it.id == message.id })", self.port)
        for marker in (
            "isSafeAttachmentSendSuccess(result)",
            "confirmedAttachmentDeliveryMatches(",
            "hasAttachmentCustody()",
            "blocksReplay(currentState.composer",
            "attachmentOwner.coordinator.rememberDisposition(currentState.composer)",
            "attachmentOwner.coordinator.markSendAdmission()",
        ):
            self.assertIn(marker, self.port)

    def test_only_owned_typed_apperror_projects_provider_authentication(self) -> None:
        stream = kotlin("main", "NativeTurnStream.kt")
        events = kotlin("main", "ui/NativeTurnEvents.kt")
        self.ordered(
            stream, "checkIdentity(body)", "checkIdentity(session)", '"recovery_control" in body',
            '"apperror" -> if (body["type"] == "auth_mismatch")',
            "NativeTurnEvent.ProviderAuthenticationFailed", "else NativeTurnEvent.Failed",
            '"error" -> NativeTurnEvent.Failed', '"cancel" -> NativeTurnEvent.Interrupted',
        )
        self.assertEqual(1, stream.count("NativeTurnEvent.ProviderAuthenticationFailed"))
        self.assertNotRegex(stream, r'body\["(?:message|hint|details)"\]|AuthenticationError|\b401\b')
        self.ordered(
            events, "NativeTurnEvent.ProviderAuthenticationFailed -> copy(",
            "assistant = assistant.copy(status = MessageStatus.FAILED)",
            "failureCode = HermesErrorCode.PROVIDER_AUTHENTICATION",
        )
        self.assertIn("failureCode = turn.failureCode", self.code)
        self.assertIn("fun onlyTypedProviderAuthSettlesWithSafeGuidance()", self.fixtures)

    def test_stale_and_failed_stop_fences_are_separated(self) -> None:
        rotate = self.port.split("private fun rotateSession(", 1)[1].split("override fun replaceSession(", 1)[0]
        self.assertIn("activeTurn = null", rotate)
        begin = self.port.split("override fun begin(", 1)[1].split("override fun apply(", 1)[0]
        self.assertIn("activeTurn = null", begin)
        apply = self.port.split("override fun apply(", 1)[1].split("private fun owns(", 1)[0]
        self.ordered(
            apply,
            "if (result is StopSucceeded && result.stopped)",
            "activeTurn = null",
            "if (result is SendResult)",
            "if (stopTargetOperationToken == result.operationToken)",
            "stopTargetOperationToken = null",
            "activeOperations -= OperationKind.STOP",
            "activeTurn = null",
        )
        self.assertIn(
            "return result !is StopResult || ( stopTargetOperationToken != null && "
            "stopTargetOperationToken == currentState.composer.activeOperationToken )",
            self.port,
        )
        self.assertIn(
            "message.status == MessageStatus.PENDING || message.status == MessageStatus.STREAMING",
            self.port,
        )
        handle_detach = self.port.split("private inner class TurnHandle(", 1)[1]
        self.assertIn("override fun detach()", handle_detach)
        self.assertIn("if (activeTurn === this) activeTurn = null", handle_detach)
        self.assertIn("override fun project(snapshot: NativeTurnState): Boolean =", handle_detach)
        self.assertIn("override fun settle(snapshot: NativeTurnState): ApplyResult =", handle_detach)
        self.assertIn("synchronized(this@InMemoryHermesUiRepository)", handle_detach)

    def test_fixtures_exercise_required_regressions_on_production_types(self) -> None:
        for case in (
            "fun admittedReplyProjectsOnceAndSucceedsOnlyAtCompleted()",
            "fun secondAdmissionForActiveOperationCannotReplaceOriginalProjection()",
            "fun staleProjectionAllowsSameTokenRetryWithoutLettingLateFirstCallbackSettleIt()",
            "fun failedAndInterruptedRepliesStayFailuresAndPreserveDraft()",
            "fun uncertainStopNeverSettlesOrClearsTheDraft()",
            "fun failedSendStopCannotFollowRetry()",
            "fun tokenOnlyStopResultIsRejected()",
            "fun attachmentCustodyBlocksProjectionWithoutClearing()",
            "fun acknowledgedStopRetiresLateTerminalWithoutDuplicate()",
            "fun lateCallbacksAfterCloseOrReplacementAreFencedLocally()",
            "fun duplicateTerminalAndLateHandleCannotSettleRetry()",
        ):
            self.assertIn(case, self.fixtures)
        for marker in (
            "InMemoryHermesUiRepository(",
            "NativeTurnProjection.bind(repo, exchange, lane::offer)",
            "NativeTurnExchange(",
            "open = { address -> Connection(address) }",
            "SendMessageIntent(",
            "StopIntent(",
            "NativeTurn.pending(",
            "NativeTurnRepository",
            "NativeTurnState(",
            "NativeTurnOwner(fence, send.operationToken, \"stream-owner\")",
            "NativeTurnOwner(fence, send.operationToken, \"different-stream-owner\")",
            "NativeTurnOwner(fence, send.operationToken, \"retry-stream-owner\")",
            "queuedAfterClose()",
            "queuedAfterReplace()",
            'replaceSession("replacement")',
            "binding.close()",
            "ApplyResult.REJECTED",
            'StopSucceeded(fence, "stop-2", stopped = true)',
            'StopSucceeded(fence, "stop-only", stopped = true)',
            "assertNotSame(Thread.currentThread(), h.streamThread.get())",
            "assertEquals(0, h.cancelCalls.get())",
        ):
            self.assertIn(marker, self.fixtures)
        self.assertIn("val queuedAfterClose = closed.lane.take()", self.fixtures)
        self.assertIn("val queuedAfterReplace = replaced.lane.take()", self.fixtures)
        self.assertIn("queuedAfterClose()", self.fixtures)
        self.assertIn("queuedAfterReplace()", self.fixtures)
        self.assertNotRegex(
            self.fixtures,
            r"\bfun\s+reduce\s*\(|\bfun\s+(?:decode|readFrames|projectTurn|settleTurn)\s*\(|"
            r"class\s+(?:FrameJson|ReplyEvents|NativeTurnStream|NativeTurnExchange|NativeTurnProjection)\b|"
            r"@Ignore\b|openConnection\(|Thread\.sleep\(|/api/chat/cancel",
        )
        self.ordered(
            self.fixtures,
            "NativeTurnProjection.bind(repo, exchange, lane::offer)",
            "val admission = h.admit()",
            "assertTrue(h.binding.attach(send, admission))",
            '"prompt", initial.composer.draftText',
            "assertTrue(afterDone.composer.isSending)",
            "assertEquals(MessageStatus.COMPLETE, completed.messages.last().status)",
        )

    def test_scope_stays_within_projection_files_and_out_of_launcher(self) -> None:
        self.assertNotIn("NativeTurnProjection", self.main_activity)
        self.assertNotIn("NativeTurnBinding", self.main_activity)
        self.assertNotIn("NativeTurnProjection", self.port)
        self.assertIn("NativeTurnRepository", self.port)
        self.assertNotIn("HermesRuntime", self.code)
        self.assertNotIn("/api/", self.code)
        owners = sorted(
            path.name
            for path in (SRC / "main").rglob("*.kt")
            if "NativeTurnProjection" in path.read_text(encoding="utf-8")
        )
        self.assertEqual(["NativeTextSender.kt", "NativeTurnProjection.kt"], owners)


if __name__ == "__main__":
    unittest.main()
