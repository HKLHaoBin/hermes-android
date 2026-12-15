"""Source contracts only. NativeModelActionsTest needs separate JVM execution."""
from pathlib import Path
import re
import unittest

SRC = Path(__file__).resolve().parents[1] / 'android/app/src'
PKG = 'java/io/github/hermesandroid'
MAIN = SRC / 'main' / PKG
ACTIONS = (MAIN / 'NativeModelActions.kt').read_text(encoding='utf-8')
QUEUE = (MAIN / 'NativeActionQueue.kt').read_text(encoding='utf-8')
TEST = (SRC / 'test' / PKG / 'NativeModelActionsTest.kt').read_text(encoding='utf-8')


class NativeModelActionSource(unittest.TestCase):
    def test_one_binding_and_no_alternate_transport(self):
        self.assertEqual(1, ACTIONS.count('NativeModelPreferences.bind(admitted)'))
        self.assertEqual(1, ACTIONS.count('NativeActionQueue.bind'))
        self.assertIn('Looper.myLooper() === main', ACTIONS)
        for field in ('phase', 'runtimeJobId', 'startedAt', 'payloadId', 'port', 'pid', 'token', 'webCookie'):
            self.assertIn(f'live.{field} == admitted.{field}', ACTIONS)
        self.assertNotRegex(ACTIONS, r'SessionRead|/api/|java\.net|@Composable|NativeModelExchange|Thread\(|runBlocking')

    def test_model_lane_preserves_typed_envelope(self):
        lane = QUEUE.split('submitModel(', 1)[1].split('submitTurn(', 1)[0]
        for marker in ('NativeModelPreferences.Outcome<R>', 'return schedule(', 'is NativeModelReadResult',
                       'matches(intent, result)', 'Write.CONFIRMED', 'Outcome.Returned(outcome)', 'Outcome.Mismatched'):
            self.assertIn(marker, lane)
        self.assertEqual(2, lane.count('result.fence == intent.fence && result.operationToken == intent.operationToken'))
        for method, family in [('refresh', 'NativeModelReadResult'), ('selectModel', 'ModelSelectionResult'),
                               ('setDefaultModel', 'DefaultModelResult'), ('setThinkingLength', 'ThinkingLengthResult')]:
            self.assertIn('preferences::' + method, ACTIONS)
            self.assertIn(f'(Ticket, Outcome<{family}>) -> Unit', ACTIONS)

    def test_admission_and_delivery_are_separate(self):
        self.assertLess(ACTIONS.index('active = ticket'), ACTIONS.index('queue.submitModel'))
        self.assertIn('it is ReadSessionIntent || repository.begin(it)', ACTIONS)
        self.assertIn('NativeModelPreferences.Ticket(++sequence, selected)', ACTIONS)
        callback = ACTIONS.split('onComplete = { delivery ->', 1)[1].split('if (admission is', 1)[0]
        for gate in ('active === ticket', 'current(ticket, outcome)', 'matchesChoice(intent, outcome.result)'):
            self.assertLess(callback.index(gate), callback.index('repository.apply(result)'))
        self.assertLess(callback.index('repository.apply(result)'), callback.index('done(ticket, outcome)'))
        for marker in ('session.fence == ticket.intent.fence', 'state.models.currentModel == ticket.selected',
                       '!state.composer.isSending', 'result.model == intent.model', 'result.readBackModel == intent.model',
                       'result.thinkingLength == intent.thinkingLength', 'ticket.valid && runtimeCurrent()'):
            self.assertIn(marker, ACTIONS)

    def test_loss_is_not_replay_authority(self):
        for marker in ('Problem.NOT_DISPATCHED', 'Write.UNCERTAIN', 'State.LOST', 'State.STALE',
                       'lost != null && intent !is ReadSessionIntent', 'reconciles(result, outcome)',
                       'ticket.scheduled?.started', 'active !== ticket', 'queue.close()'):
            self.assertIn(marker, ACTIONS)
        self.assertEqual(1, ACTIONS.count('work(action, request)'))
        self.assertLess(ACTIONS.index('active?.valid = false'), ACTIONS.index('queue.close()'))

    def test_recovery_requires_successful_owner_delivery(self):
        callback = ACTIONS.split('onComplete = { delivery ->', 1)[1].split('if (admission is', 1)[0]
        self.assertLess(callback.index('done(ticket, outcome)'), callback.index('lost = null'))
        self.assertLess(callback.index('done(ticket, outcome)'), callback.index('retire(ticket, State.COMPLETED)'))
        self.assertIn('retire(ticket, State.LOST)', callback)
        self.assertNotIn('delivery !is NativeActionQueue.Outcome.Returned', callback)
        retire = ACTIONS.split('private fun retire(', 1)[1].split('private fun interrupted(', 1)[0]
        for marker in ('Write.UNCERTAIN', 'Write.UNCONFIRMED', 'Write.CONFIRMED', 'lost = ticket'):
            self.assertIn(marker, retire)

    def test_stepped_fixtures_use_production_owner_and_adapter(self):
        for marker in ('NativeModelPreferences(', 'NativeActionQueue(worker, owner',
                       'NativeModelActions(preferences, queue', 'InMemoryHermesUiRepository(', 'Wire.Decoded('):
            self.assertIn(marker, TEST)
        cases = set(re.findall(r'@Test\s+fun (\w+)', TEST))
        for case in ('selectionOnlyPublishesAfterOwnerDeliveryAndSerializesAllKinds',
                     'defaultAndThinkingVerifyDistinctChoices', 'inventoryAndDiagnosticsStayOutsideHistory',
                     'wrongProviderReadbackIsUnconfirmedNotSuccess', 'providerAndSendingRejectWithoutIo',
                     'staleSelectionAndReplacedRuntimeCannotPublish', 'latePostCannotReachNextGeneration',
                     'uncertainWriteCannotReplayEvenAfterReconciliation',
                     'rejectedRecoveryPostKeepsUncertainWriteFenced',
                     'throwingWriteAndRecoveryCallbacksRequireMatchingOwnerRead',
                     'synchronousCompletionPreservesExplicitNonDispatchAndDefaultRecovery',
                     'rejectedWorkerAndLostOwnerPostSettleDifferently',
                     'invalidateExactTicketAndCloseSuppressQueuedAndPostedCallbacks'):
            self.assertIn(case, cases)


if __name__ == '__main__':
    unittest.main()
