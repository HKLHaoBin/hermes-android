"""Source contracts only; behavioral checks live in the Kotlin fixtures."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1] / 'android/app/src'
PACKAGE = Path('java/io/github/hermesandroid')
MAIN = ROOT / 'main' / PACKAGE
PROJECTION = (MAIN / 'NativeTurnProjection.kt').read_text(encoding='utf-8')
PORT = (MAIN / 'ui/HermesFeaturePort.kt').read_text(encoding='utf-8')
TEST = (ROOT / 'test' / PACKAGE / 'NativeTurnProjectionTest.kt').read_text(encoding='utf-8')


class ProjectionContract(unittest.TestCase):
    def test_only_admitted_reader(self):
        self.assertIn('exchange.stream(admission) ?: return null', PROJECTION)
        self.assertIn('Reader(stream::subscribe, stream::close)', PROJECTION)
        self.assertIn('NativeTurn.pending(slot.owner, slot.assistantId)', PROJECTION)
        self.assertLess(PROJECTION.index('repository.projectTurn(binding.slot'),
                        PROJECTION.index('reader.subscribe(binding.turn, binding::offer)'))
        self.assertNotRegex(PROJECTION, r'\.start\(|\.stop\(|\.begin\(|\.apply\(|/api/|HttpURLConnection|\bandroidx?\.|JSONObject|NativeTurnStream\(')

    def test_reader_handoff_and_close(self):
        offer = PROJECTION.split('private fun offer(', 1)[1].split('fun stopUncertain(', 1)[0]
        self.assertNotIn('synchronized(', offer)
        self.assertNotIn('repository.', offer)
        for guard in ('snapshot.owner != slot.owner', 'snapshot.assistant.id != slot.assistantId',
                      'previous != null && !previous.running', 'post {'):
            self.assertIn(guard, offer)
        delivery = PROJECTION.split('private fun deliver(', 1)[1]
        self.assertLess(delivery.index('!current()'), delivery.index('repository.projectTurn('))
        self.assertIn('NativeTurnEvent.StopUncertain', delivery)
        self.assertIn('repository.detachTurn(slot)\n        }\n        reader.close()', delivery)
        self.assertIn('projected?.enqueueClose?.invoke()', PORT)

    def test_one_claim_one_pair_and_narrow_settlement(self):
        hook = PORT.split('internal fun projectTurn(', 1)[1].split('internal fun detachTurn(', 1)[0]
        for guard in ('turn.owner != slot.owner', 'turn.owner.fence != session.fence',
                      'intent.operationToken != send.token', 'send.request !== intent',
                      'first != claim', 'projected !== slot', 'hasAttachmentCustody()',
                      'stop.targetOperationToken != send.token', 'history.any {'):
            self.assertIn(guard, hook)
        self.assertIn('history.dropLast(1) + turn.assistant', hook)
        self.assertIn('turn.assistant.status == MessageStatus.COMPLETE', hook)
        self.assertIn('!ownsDraft', hook)
        self.assertIn('complete && composer.draftText == intent.text', hook)
        self.assertLess(hook.index('if (!turn.running)'), hook.index('activeOperations -= OperationKind.SEND'))
        self.assertNotRegex(hook, r'\.finish\(|\.release\(|SendSucceeded\(|\.text\s*\+')
        self.assertIn('val newerConversation = projected != null ||', PORT)
        self.assertIn('detachTurn(slot)', hook.split('if (!turn.running)', 1)[1])

    def test_default_target_stop_uses_captured_send_and_exact_request(self):
        begin = PORT.split('override fun begin(', 1)[1].split('override fun apply(', 1)[0]
        self.assertIn('stopTargetOperationToken = intent.targetOperationToken ?: currentSend', begin)
        hook = PORT.split('internal fun projectTurn(', 1)[1].split('val history =', 1)[0]
        self.assertIn('activeOperations[OperationKind.STOP]?.request !== stop', hook)
        self.assertIn('stopTargetOperationToken != send.token', hook)
        self.assertIn('stop.targetOperationToken != null && stop.targetOperationToken != send.token', hook)
        case = TEST.split('fun defaultTargetStopUsesOnlyTheExactAdmittedRequest()', 1)[1].split('@Test', 1)[0]
        for step in ('val binding = start()', 'repo.begin(previous)', 'val stop = StopIntent(fence, "stop")',
                     'assertTrue(repo.begin(stop))', 'assertFalse(repo.begin(mismatch))',
                     'binding.stopUncertain(mismatch)', 'binding.stopUncertain(previous)',
                     'binding.stopUncertain(stop.copy())', 'assertSame(running, repo.state)',
                     'binding.stopUncertain(stop)', 'assertEquals(SessionStatus.STOPPING,'):
            self.assertIn(step, case)
            case = case.split(step, 1)[1]

    def test_detach_retires_only_the_matching_stop(self):
        detach = PORT.split('internal fun detachTurn(', 1)[1].split('private fun owns(', 1)[0]
        self.assertIn('if (projected !== slot) return', detach)
        self.assertLess(detach.index('projected !== slot'), detach.index('projected = null'))
        self.assertIn('if (stopTargetOperationToken == slot.owner.operationToken)', detach)
        self.assertIn('activeOperations -= OperationKind.STOP', detach)
        self.assertIn('stopTargetOperationToken = null', detach)
        self.assertNotIn('activeOperations -= OperationKind.SEND', detach)
        self.assertNotIn('currentState =', detach)
        for marker in ('successor.stopUncertain(oldStop)', 'successor.stopUncertain(currentStop)',
                       'queuedOldCloseCannotDiscardSuccessorStop'):
            self.assertIn(marker, TEST)

    def test_accepted_send_retires_outgoing_stop_without_a_projection(self):
        begin = PORT.split('override fun begin(', 1)[1].split('override fun apply(', 1)[0]
        # Even a settled SEND can leave a pending STOP. Only an admitted send supersedes it.
        admitted = begin.rsplit('return false', 1)[1].split('activeOperations += kind to owner', 1)[0]
        self.assertRegex(admitted, r'if \(intent is SendMessageIntent\) \{\s*'
                         r'activeOperations -= OperationKind\.STOP\s+stopTargetOperationToken = null\s*\}')
        self.assertNotIn('activeOperations[OperationKind.SEND]', admitted)
        self.assertNotIn('projected', admitted)
        self.assertEqual(1, begin.count('activeOperations -= OperationKind.STOP'))
        for marker in ('if (detached) start().close() else assertTrue(repo.begin(intent))',
                       'assertStopRetiredOnReuse(oldStop)', 'rejectedReplacementPreservesPreBindStop',
                       'current.stopUncertain(stop)', 'successor.stopUncertain(currentStop)'):
            self.assertIn(marker, TEST)

    def test_failed_send_reuses_token_without_an_intermediate_send(self):
        case = TEST.split('fun failedPreBindSendCannotPassStopToImmediateRetry()', 1)[1].split('@Test', 1)[0]
        steps = ('repo.begin(intent)', 'repo.begin(oldStop)', 'repo.apply(SendFailed(fence, intent.operationToken, error))',
                 'assertNull(repo.state.composer.activeOperationToken)', 'assertSuccessorOwnsStop(oldStop)')
        positions = [case.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(2, case.count('repo.begin('))
        retry = TEST.split('private fun Fixture.assertSuccessorOwnsStop(', 1)[1].split('@Test', 1)[0]
        self.assertNotIn('operationToken =', retry)
        for marker in ('val reused = intent.copy(text = "successor")', 'repo.begin(reused)',
                       'bind(reused, source = fresh)', 'successor.stopUncertain(oldStop)',
                       'assertSame(before, repo.state)', 'repo.begin(currentStop)', 'successor.stopUncertain(currentStop)'):
            self.assertIn(marker, retry)

    def test_projected_stop_rejects_token_only_results_before_settlement(self):
        apply = PORT.split('override fun apply(result: HermesFeatureResult)', 1)[1]
        admission = apply.split('if (!owns(result))', 1)[0]
        self.assertRegex(admission, r'if \(projected != null && \(result is SendResult \|\| result is StopResult\)\)'
                         r'\s*\{\s*return ApplyResult.REJECTED\s*\}')
        self.assertNotRegex(admission, r'currentState =|activeOperations -=|stopTargetOperationToken =')
        retry = TEST.split('private fun Fixture.assertSuccessorOwnsStop(', 1)[1].split('@Test', 1)[0]
        steps = ('val currentStop = oldStop.copy()', 'repo.begin(currentStop)',
                 'StopFailed(fence, oldStop.operationToken, staleError)',
                 'StopSucceeded(fence, oldStop.operationToken, stopped = false)',
                 'ApplyResult.REJECTED, repo.apply(failure)', 'assertSame(pending, repo.state)',
                 'ApplyResult.REJECTED, repo.apply(declined)', 'assertSame(pending, repo.state)',
                 'successor.stopUncertain(currentStop)', 'assertEquals(SessionStatus.STOPPING,')
        for step in steps:
            self.assertIn(step, retry)
            retry = retry.split(step, 1)[1]
        self.assertIn('genericStopNegativesStillSettleWithoutProjection', TEST)

    def test_prebind_stop_reuse_requires_exact_request(self):
        begin = PORT.split('override fun begin(', 1)[1].split('override fun apply(', 1)[0]
        stop = begin.split('if (intent is StopIntent) {', 1)[1].split('\n        }', 1)[0]
        self.assertIn('if (OperationKind.STOP !in lastOperationSequence) unresolvedStops.clear()', stop)
        self.assertEqual(1, PORT.count('unresolvedStops.clear()'))
        owns = PORT.split('private fun owns(result:', 1)[1].split('private fun resultKind(', 1)[0]
        self.assertIn('if (result is StopResult && !genericStopAllowed && result.stopIntent == null) return false', owns)
        self.assertIn('stopTargetOperationToken == currentState.composer.activeOperationToken', owns)
        self.assertEqual(1, PORT.count('remove(result.operationToken)'))

        case = TEST.split('fun reusedStopBeforeRetryBindRejectsAllGenericOutcomes()', 1)[1].split('@Test', 1)[0]
        for step in ('repo.begin(oldStop)', 'repo.apply(SendFailed(', 'repo.begin(retry)',
                     'val currentStop = oldStop.copy()', 'repo.begin(currentStop)',
                     'StopSucceeded(fence, oldStop.operationToken, stopped = true)',
                     'StopFailed(fence, oldStop.operationToken, error)',
                     'StopSucceeded(fence, oldStop.operationToken, stopped = false)',
                     'ApplyResult.REJECTED, repo.apply(result)', 'assertSame(pending, repo.state)',
                     'rejectStaleResults()', 'bind(retry, source = fresh)', 'rejectStaleResults()',
                     'successor.stopUncertain(oldStop)', 'SessionStatus.RUNNING',
                     'successor.stopUncertain(currentStop)', 'SessionStatus.STOPPING'):
            self.assertIn(step, case)
            case = case.split(step, 1)[1]
        self.assertIn('unrelatedStopSettlesWithoutForgettingAnOutstandingToken', TEST)
        self.assertIn('fullStopBucketDoesNotEvictAnOlderRequestOrBlockOtherBuckets', TEST)

    def test_idle_retirement_binds_reused_stop_results_to_exact_request(self):
        stop_result = PORT.split('data class StopSucceeded(', 1)[1].split(') : StopResult', 1)[0]
        failed_result = PORT.split('data class StopFailed(', 1)[1].split(') : StopResult', 1)[0]
        self.assertIn('val stopIntent: StopIntent? = null', stop_result)
        self.assertIn('val stopIntent: StopIntent? = null', failed_result)
        owner = PORT.split('private data class OperationOwner(', 1)[1].split(')', 1)[0]
        self.assertIn('val requiresExactStopIntent: Boolean = false', owner)
        begin = PORT.split('override fun begin(', 1)[1].split('override fun apply(', 1)[0]
        self.assertIn('requiresExactStopIntent = intent.operationToken in unresolvedStops', begin)
        owns = PORT.split('private fun owns(result:', 1)[1].split('private fun resultKind(', 1)[0]
        self.assertIn('owner.requiresExactStopIntent && result.stopIntent !== request', owns)
        for marker in ('lateUnresolvedStopCannotSettleReusedSuccessorStopAfterIdleRetirement',
                       'authoritative-idle', 'val stopA = StopIntent',
                       'val stopB = StopIntent(fence, stopA.operationToken',
                       'stopIntent = stopA', 'assertSame(beforeLateA, repo.state)',
                       'stopIntent = stopB'):
            self.assertIn(marker, TEST)

    def test_fresh_colliding_stop_settles_and_global_capacity_rejects_before_publication(self):
        case = TEST.split('fun freshThirtyThirdCollidingStopSettlesBeforeReplacement()', 1)[1].split('@Test', 1)[0]
        for step in ('listOf(true, false, null)', 'index shl 8', 'repeat(32)', 'val fresh = token(32)',
                     'StopFailed(fence, fresh, failure)', 'StopSucceeded(fence, fresh, stopped)',
                     'repo.begin(StopIntent(fence, fresh, intent.operationToken))',
                     'ApplyResult.APPLIED, repo.apply(result)', 'ApplyResult.REJECTED, repo.apply(result)',
                     'assertFalse(repo.state.composer.isSending)', 'assertTrue(repo.begin(intent.copy()))'):
            self.assertIn(step, case)
            case = case.split(step, 1)[1]
        self.assertIn('fullStopHistoryRejectsOnlyNewTokensWithoutDisplacingCurrentOwner', TEST)
        self.assertNotIn('stopBucket(', PORT.split('private var stopTargetOperationToken:', 1)[1].split('override val state:', 1)[0])
        self.assertIn('private val unresolvedStops = mutableSetOf<String>()', PORT)
        self.assertIn('const val MAX_UNRESOLVED_STOPS = 8192', PORT)
        begin = PORT.split('override fun begin(', 1)[1].split('override fun apply(', 1)[0]
        for step in ('intent.targetOperationToken != currentSend) return false', 'unresolvedStops.clear()',
                     'unresolvedStops.size >= MAX_UNRESOLVED_STOPS && intent.operationToken !in unresolvedStops',
                     'return false', 'genericStopAllowed = unresolvedStops.add(intent.operationToken)',
                     'stopTargetOperationToken = intent.targetOperationToken', '++nextOperationSequence',
                     'activeOperations += kind to owner'):
            self.assertIn(step, begin)
            begin = begin.split(step, 1)[1]
        self.assertIn('unresolvedStops.remove(result.operationToken)', PORT)

    def test_close_does_not_restore_generic_send_settlement(self):
        case = TEST.split('fun closedProjectionRejectsDelayedGenericResultsForReusedSend()', 1)[1].split('@Test', 1)[0]
        for step in ('for (success in listOf(true, false)) with(Fixture())', 'repo.begin(intent)',
                     'SendSucceeded(fence, intent.operationToken,', 'SendFailed(fence, intent.operationToken,',
                     'repo.begin(intent.copy(operationToken = "middle"))', 'val successor = intent.copy(text = "successor")',
                     'repo.begin(successor)', 'bind(successor)', 'binding.close()', 'assertSame(pending, repo.state)',
                     'ApplyResult.REJECTED, repo.apply(late)', 'assertSame(pending, repo.state)',
                     'assertFalse(repo.begin(successor.copy()))', 'repo.begin(ReadSessionIntent(fence, "fresh"))',
                     'ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "fresh", idle))',
                     'repo.begin(ordinary)', 'ApplyResult.APPLIED, repo.apply(SendSucceeded(fence, ordinary.operationToken, reply))'):
            self.assertIn(step, case)
            case = case.split(step, 1)[1]
        owner = PORT.split('private data class OperationOwner(', 1)[1].split(')', 1)[0]
        self.assertIn('val projectionClaimed: Boolean = false', owner)
        claim = PORT.split('internal fun projectTurn(', 1)[1].split('projected = slot', 1)[0]
        self.assertIn('OperationKind.SEND to send.copy(request = null, projectionClaimed = true)', claim)
        detach = PORT.split('internal fun detachTurn(', 1)[1].split('private fun owns(', 1)[0]
        self.assertNotIn('projectionClaimed', detach)
        owns = PORT.split('private fun owns(result:', 1)[1].split('private fun resultKind(', 1)[0]
        self.assertIn('val owner = activeOperations[resultKind(result)] ?: return false', owns)
        self.assertIn('if (owner.token != result.operationToken) return false', owns)
        self.assertIn('if (result is SendResult && (owner.projectionClaimed || !matchesActiveSend(result.operationToken))) return false', owns)

    def test_detached_stop_checks_the_targeted_send_claim(self):
        case = TEST.split('fun freshGenericStopsCannotSettleADetachedProjection()', 1)[1].split('@Test', 1)[0]
        for step in ('for (explicit in listOf(false, true))', 'val binding = start()', 'NativeTurnEvent.Delta(',
                     'drain()', 'binding.close()', 'StopSucceeded(fence, "confirmed", stopped = true)',
                     'StopSucceeded(fence, "declined", stopped = false)', 'StopFailed(fence, "failed",',
                     'for (result in outcomes)', 'StopIntent(fence, result.operationToken, intent.operationToken)',
                     'else StopIntent(fence, result.operationToken)', 'assertTrue(repo.begin(stop))',
                     'ApplyResult.REJECTED, repo.apply(result)', 'assertSame(pending, repo.state)',
                     'assertSame(history, repo.state.messages.first())', 'assertFalse(repo.begin(intent.copy()))',
                     'ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "refresh", fresh))',
                     'ApplyResult.APPLIED, repo.apply(StopSucceeded(fence, "other-stop", stopped = true))',
                     'ApplyResult.APPLIED, repo.apply(StopSucceeded(fence, "ordinary-stop", stopped = true))'):
            self.assertIn(step, case)
            case = case.split(step, 1)[1]
        owns = PORT.split('private fun owns(result:', 1)[1].split('private fun resultKind(', 1)[0]
        self.assertRegex(owns, r'if \(result is StopResult\) \{\s*'
                         r'val send = activeOperations\[OperationKind.SEND\]\s*'
                         r'if \(send\?\.projectionClaimed == true &&\s*'
                         r'\(send.token == stopTargetOperationToken \|\|\s*'
                         r'\(stopTargetOperationToken == null && currentState.session\?\.running == true\)\)')

    def test_running_history_without_token_keeps_detached_claim_until_idle(self):
        case = TEST.split('fun runningHistoryWithoutTokenRetainsDetachedClaimUntilIdle()', 1)[1].split('@Test', 1)[0]
        for step in ('SessionStatus.RUNNING, running = true', 'composer = ComposerState(isSending = true)',
                     'SessionReadSucceeded(fence, "running-without-token", runningWithoutToken)',
                     'StopIntent(fence, "default-stop")',
                     'ApplyResult.REJECTED', 'assertSame(claimed, repo.state)',
                     'assertNull(repo.prepareCandidate(fence, "next", "blocked"))',
                     'SessionReadSucceeded(fence, "authoritative-idle", idle)',
                     'repo.prepareCandidate(fence, "next", "available")',
                     'StopIntent(fence, "known-stop", known.operationToken)',
                     'StopIntent(fence, "ordinary-stop")'):
            self.assertIn(step, case)
            case = case.split(step, 1)[1]

    def test_close_advances_read_fence(self):
        detach = PORT.split('internal fun detachTurn(', 1)[1].split('private fun owns(', 1)[0]
        self.assertIn('val boundary = ++nextOperationSequence', detach)
        self.assertIn('lastOperationSequence += OperationKind.SEND to boundary', detach)
        self.assertIn('SessionReadSucceeded(fence, "overlap", idle)', TEST)
        self.assertIn('SessionReadSucceeded(fence, "reconcile", idle)', TEST)

    def test_reconciliation_releases_only_the_displaced_projection_claim(self):
        for name, result, admission in (
            ('closeFencesOnlyReadsAlreadyBegun', 'SessionReadSucceeded(fence, "reconcile", idle)', 'after-idle'),
            ('freshGenericStopsCannotSettleADetachedProjection', 'StopSucceeded(fence, "other-stop", stopped = true)', 'after-stop'),
        ):
            case = TEST.split(f'fun {name}()', 1)[1].split('@Test', 1)[0]
            self.assertLess(case.index(result), case.index(f'repo.prepareCandidate(fence, "next", "{admission}")'))
        self.assertIn('onlyAuthoritativeHistoryRetiresTheDetachedOwner', TEST)
        self.assertIn('reconciliationCannotRetireNewerOrUnprojectedSends', TEST)
        merge = PORT.split('private fun mergeSessionRead(', 1)[1].split('private fun hasNewerOperation(', 1)[0]
        for step in ('projected != null || newer(OperationKind.SEND) || newer(OperationKind.STOP)',
                     'activeAttachmentSend || newerConversation', 'rejectsRestoration(incoming)',
                     'else if (omittedAttachmentDraft)', 'reconcileDetachedSend(snapshot, readSequence)',
                     'val send = activeOperations[OperationKind.SEND] ?: return',
                     '!send.projectionClaimed', 'send.sequence >= readSequence', 'target == send.token',
                     'snapshot.session.running', 'activeOperations -= OperationKind.SEND',
                     'stopTargetOperationToken == send.token', 'activeOperations -= OperationKind.STOP'):
            self.assertIn(step, merge)
            merge = merge.split(step, 1)[1]

    def test_owned_claim_installs_submitted_text(self):
        draft = PORT.split('internal fun projectTurn(', 1)[1].split('val draft = when {', 1)[1].split('}', 1)[0]
        self.assertIn('first -> intent.text', draft)
        self.assertLess(draft.index('!ownsDraft || attachmentOwner.coordinator.operation != null'),
                        draft.index('first -> intent.text'))
        self.assertIn('Fixture(retainedDraft = "old")', TEST)
        self.assertIn('Fixture(retainedDraft = "newer")', TEST)

    def test_fixtures_drive_real_repository_and_reducer(self):
        for marker in ('InMemoryHermesUiRepository(', 'NativeTurnProjection.bind(', 'repo.begin(intent)',
                       'reduced.reduce(owner, event)', 'NativeTurnEvent.Done(', 'NativeTurnEvent.Completed(',
                       'NativeTurnEvent.Failed', 'NativeTurnEvent.Interrupted', 'binding.stopUncertain(stop)',
                       'repo.replaceSession(', 'binding.close()', 'repo.apply(SessionReadSucceeded(',
                       'assertNull(bind(attached))', 'posted.await(', 'assertSame(before, repo.state)'):
            self.assertIn(marker, TEST)
        self.assertNotRegex(TEST, r'@Ignore|fun (reduce|projectTurn)\(|class InMemoryHermesUiRepository')


if __name__ == '__main__':
    unittest.main()
