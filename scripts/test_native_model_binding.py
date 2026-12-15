"""Static seam checks for #99; no Kotlin execution or launcher acceptance implied."""
from pathlib import Path
import unittest

SRC = Path(__file__).resolve().parents[1] / 'android/app/src'
PKG = 'java/io/github/hermesandroid'
MAIN = SRC / 'main' / PKG
CHAT = MAIN / 'ui/chat'
HOST = (CHAT / 'HermesChatHost.kt').read_text(encoding='utf-8')
UI = (CHAT / 'HermesModelControls.kt').read_text(encoding='utf-8')
BIND = (MAIN / 'NativeModelControlBinding.kt').read_text(encoding='utf-8')
TEST = (SRC / 'test' / PKG / 'NativeModelControlBindingTest.kt').read_text(encoding='utf-8')
ACTIONS = (MAIN / 'NativeModelActions.kt').read_text(encoding='utf-8')
PORT = (MAIN / 'ui/HermesFeaturePort.kt').read_text(encoding='utf-8')


class ModelBindingSource(unittest.TestCase):
    def test_supplied_only_and_shared_snapshot(self):
        self.assertIn('val modelBinding: HermesModelControlPort? get() = null', HOST)
        self.assertIn('modelBinding.repository === repository', HOST)
        root = HOST.split('fun HermesChatHost(', 1)[1]
        for marker in ('val binding = stateHolder.modelBinding', 'stateHolder.featurePort, binding)',
                       'val status = binding?.status', 'binding?.repository?.state', 'binding.synchronize()',
                       'it.sessionFence == supplied.sessionFence', 'supplied.copy(models = latest.models)',
                       'HermesChatShell(', 'HermesModelControls(', 'else binding::nextToken'):
            self.assertIn(marker, root)
        self.assertEqual(2, root.count('state = state,'))
        self.assertIn('if (modelBinding != null) return HermesChatActionResult.REJECTED', HOST)
        self.assertNotRegex(UI + HOST, r'NativeModelActions|NativeModelExchange|HermesRuntime|/api/')
        self.assertNotIn('NativeModelControlBinding', (MAIN / 'MainActivity.kt').read_text(encoding='utf-8'))

    def test_real_typed_dispatch_and_unbound_compatibility(self):
        self.assertIn('val binding = actions.modelBinding', UI)
        self.assertIn('val current = state.models.currentModel', UI)
        for kind, method, args in [('SelectModel', 'selectModel', 'intent, selected'),
                                   ('SetDefaultModel', 'setDefaultModel', 'intent'),
                                   ('SetThinkingLength', 'setThinkingLength', 'intent, selected')]:
            click = UI.split(f'val intent = {kind}Intent(session.fence, nextOperationToken(), ', 1)[1]
            self.assertIn('binding.submit(intent, current)', click.split('surface = surface', 1)[0])
            self.assertIn(f'actions.{method}(intent)', click)
            self.assertIn(f'fun {method}(intent: {kind}Intent,', ACTIONS)
            self.assertIn(f'actions.{method}({args})', BIND.split(f'is {kind}Intent ->', 1)[1])
        self.assertIn('intent.thinkingLength !in option.supportedThinkingLengths', BIND)
        self.assertIn('if (models.currentModel != selected)', BIND)
        self.assertIn('!state.modelReady()', BIND)
        send = HOST.split('internal fun sendDraft(', 1)[1].split('fun stop(', 1)[0]
        self.assertLess(send.index('modelBinding?.busy()'), send.index('repository.begin(intent)'))
        self.assertIn('result.clearsDraft(', send)

    def test_inventory_handle_and_confirmation(self):
        self.assertIn('fun prepareInventory(intent: ReadSessionIntent, expected: ModelRef?): Refresh?', PORT)
        self.assertIn('fun refresh(intent: ReadSessionIntent, selected: ModelRef?', ACTIONS)
        self.assertIn('NativeModelActions.bind(admitted, owner, snapshot, providerRejected)', BIND)
        self.assertLess(BIND.index('ReadSessionIntent(fence, nextToken())'), BIND.index('repository.prepareInventory('))
        self.assertLess(BIND.index('repository.prepareInventory('), BIND.index('actions.refresh(intent, selected)'))
        self.assertLess(BIND.index('pending = request'), BIND.index('val admission = submit()'))
        self.assertLess(BIND.index('result is NativeModelReadResult.Loaded'), BIND.index('handle.commit('))
        for marker in ('ticket.intent === request.intent', 'ticket.selected == request.selected',
                       'pending === request', 'request.handle?.invalidate()', 'actions.settle()',
                       'ticket.state != State.COMPLETED', 'outcome.write == Write.CONFIRMED',
                       'result.readBackModel == models.defaultModel', 'NativeReasoningOptions.Current.Known',
                       'refresh(request.intent.fence, snapshot.models.currentModel)',
                       'handle.commit(result.fence, result.operationToken, result.models)', 'actions.close()',
                       'releaseLostMutation(request, ticket)', 'ticket.state == State.LOST',
                       'ticket.intent !== request.intent', 'repository.state.sessionFence != request.intent.fence',
                       'repository.apply(failure)', 'ModelSelectionFailed(intent.fence, intent.operationToken, error)',
                       'DefaultModelFailed(intent.fence, intent.operationToken, error)',
                       'ThinkingLengthFailed(intent.fence, intent.operationToken, error)',
                       'Model change uncertain; verifying installed model.'):
            self.assertIn(marker, BIND)
        self.assertEqual(1, BIND.count('repository.apply('))
        self.assertNotRegex(BIND, r'SessionRead|repository\.(begin|replaceSession)\(|ModelOption\(|'
                                  r'ModelInventoryState\(|NativeModelExchange|/api/|java\.net|@Composable')

    def test_stepped_fixture_coverage(self):
        for marker in ('NativeModelControlBinding(repository)', 'NativeActionQueue(worker, owner',
                       'NativeModelActions(preferences, queue', 'InMemoryHermesUiRepository(initial)',
                       'ModelChange.PENDING', 'ModelChange.CONFIRMED', 'assertEquals(1, applies)',
                       'assertFalse(repo.begin(read))', 'assertSame(custody, repo.attachmentOwner)',
                       'inlineDefaultAndAdvertisedThinkingOnly', 'wrongDefaultReadbackNeverBecomesConfirmation',
                       'providerDenialAndSendingDoNotWrite', 'busyGateProtectsSendAndPreservesProviderError',
                       'unavailableSelectionCanRecoverAndUnknownEffortIsNotEvidence',
                       'supersededHandleAndClosedCallbackDoNotPublish',
                       'lostPostReleasesMutationReservationAndReadsBackWithoutReplay'):
            self.assertIn(marker, TEST)


if __name__ == '__main__':
    unittest.main()
