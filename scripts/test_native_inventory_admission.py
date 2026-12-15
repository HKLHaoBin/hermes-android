"""Source contracts only; the interleaving fixtures require a separate Kotlin test run."""
from pathlib import Path
import unittest


SRC = Path(__file__).resolve().parents[1] / 'android/app/src'
PACKAGE = Path('java/io/github/hermesandroid')
PORT = (SRC / 'main' / PACKAGE / 'ui/HermesFeaturePort.kt').read_text(encoding='utf-8')
FIXTURES = (SRC / 'test' / PACKAGE / 'NativeInventoryAdmissionTest.kt').read_text(encoding='utf-8')
API, REPO = PORT.split('class InMemoryHermesUiRepository(', 1)
REFRESH = REPO.split('override fun prepareInventory(', 1)[1].split('private fun snapshotInventory(', 1)[0]


class InventoryAdmissionContract(unittest.TestCase):
    def test_opt_in_typed_capability(self):
        legacy, optional = API.split('interface ModelInventoryRepository : HermesUiRepository', 1)
        self.assertNotIn('prepareInventory', legacy)
        self.assertIn(') : ConditionalSessionRepository, ModelInventoryRepository {', REPO)
        self.assertIn('fun prepareInventory(intent: ReadSessionIntent, expected: ModelRef?): Refresh?', optional)
        self.assertIn('fun commit(fence: SessionFence, operationToken: String, models: ModelInventoryState): Boolean', optional)
        self.assertIn('fun invalidate()', optional)
        for forbidden in ('NativeModel', 'NativeActionQueue', 'HermesRuntime', 'SessionReadSucceeded',
                          'begin(', 'apply(', 'attachmentOwner', 'activeOperations'):
            self.assertNotIn(forbidden, optional + REFRESH)

    def test_single_writer_and_exact_handle(self):
        for method in ('prepareInventory', 'prepareCandidate', 'begin', 'apply', 'replaceSession'):
            self.assertIn('@Synchronized\n    override fun ' + method + '(', REPO)
        self.assertIn('if (refresh === this) refresh = null', REFRESH)
        self.assertIn('}.also { refresh = it }', REFRESH)
        self.assertEqual(2, REFRESH.count('synchronized(this@InMemoryHermesUiRepository)'))
        commit = REFRESH.split('override fun commit(', 1)[1]
        publish = commit.index('currentState = currentState.copy(models = inventory)')
        for marker in ('fence != intent.fence', 'operationToken != intent.operationToken', 'models.isLoading',
                       'models.error != null', 'refresh !== this', '!isCurrent(fence)', '!idleForInventory()',
                       'currentState.models.currentModel != expected', 'refresh = null',
                       'inventorySequence = ++nextOperationSequence'):
            self.assertLess(commit.index(marker), publish)
        self.assertEqual(1, REFRESH.count('currentState ='))

    def test_publication_detaches_views_but_preserves_projection_origin(self):
        reasoning = (SRC / 'main' / PACKAGE / 'NativeReasoningOptions.kt').read_text(encoding='utf-8')
        helper = reasoning.split('internal fun snapshotChoices(', 1)[1].split('fun project(', 1)[0]
        self.assertIn('if (values is ProjectedChoices) values else Collections.unmodifiableSet(values.toSet())', helper)
        self.assertIn('val inventory = snapshotInventory(models) ?: return false', REFRESH)
        snapshot = REPO.split('private fun snapshotInventory(', 1)[1].split('override fun prepareCandidate(', 1)[0]
        self.assertNotIn('MutableSet', snapshot)
        self.assertIn('option.copy(supportedThinkingLengths = NativeReasoningOptions.snapshotChoices('
                      'option.supportedThinkingLengths))', snapshot)
        delegate = FIXTURES.split('fun readOnlyDelegateCannotChangePublishedChoices()', 1)[1].split('@Test', 1)[0]
        self.assertIn('object : Set<ThinkingLength> by backing', delegate)
        self.assertLess(delegate.index('prepare().publish('), delegate.index('backing.clear()'))
        self.assertLess(delegate.index('backing.clear()'), delegate.index('repository.state.models'))
        origin = FIXTURES.split('fun selectionChangeDropsOnlyPublishedProjection()', 1)[1].split('@Test', 1)[0]
        for marker in ('prepare().publish(projected.inventory)', 'repository.apply(ModelSelectionSucceeded(',
                       'NativeReasoningOptions.project(repository.state.models, a, status)',
                       'first().supportedThinkingLengths.isEmpty()', 'assertEquals(independent,'):
            self.assertIn(marker, origin)

    def test_pending_work_and_generation(self):
        idle = REPO.split('private fun conflictsWithInventory(', 1)[1].split('override fun prepareInventory(', 1)[0]
        for guard in ('OperationKind.SEND', 'OperationKind.MODEL', 'OperationKind.DEFAULT', 'OperationKind.THINKING',
                      'activeOperations.keys.none(::conflictsWithInventory)', 'SessionStatus.READY', '!session.running',
                      '!currentState.composer.isSending', 'currentState.composer.activeOperationToken == null'):
            self.assertIn(guard, idle)
        begin = REPO.split('override fun begin(', 1)[1].split('override fun apply(', 1)[0]
        self.assertLess(begin.index('activeOperations += kind to owner'),
                        begin.index('if (conflictsWithInventory(kind)) refresh = null'))
        rotation = REPO.split('private fun rotateSession(', 1)[1].split('override fun replaceSession(', 1)[0]
        for marker in ('refresh = null', 'inventorySequence = null', 'confirmedAt.clear()'):
            self.assertIn(marker, rotation)
        self.assertIn('if (inventorySequence == null) currentState.models else ModelInventoryState()', REPO)

    def test_history_uses_publication_order_and_preserves_field_confirmation(self):
        self.assertIn('models = historyModels(snapshot.models, readSequence)', REPO)
        self.assertIn('confirmedAt[resultKind(result)] = ++nextOperationSequence', REPO)
        self.assertIn('result is SessionReadSucceeded && !idleForInventory()', REPO)
        merge = REPO.split('private fun historyModels(', 1)[1].split('private fun mergeSessionRead(', 1)[0]
        for guard in ('published != null', 'published > readSequence', 'incoming == ModelInventoryState()',
                      'kind in activeOperations', 'confirmedAt[kind]', 'retain(OperationKind.MODEL)',
                      'retain(OperationKind.DEFAULT)', 'retain(OperationKind.THINKING)', 'merged != installed'):
            self.assertIn(guard, merge)

    def test_real_repository_interleavings_present(self):
        for marker in ('InMemoryHermesUiRepository(ready)', 'port.prepareInventory(', 'NativeModelReadResult.Loaded(',
                       'handle.commit(loaded.fence, loaded.operationToken, loaded.models)', 'stale.invalidate()',
                       'repo.apply(old)', 'historyFirst', 'ModelSelectionSucceeded(', 'DefaultModelSucceeded(',
                       'ThinkingLengthSucceeded(', 'SendFailed(', 'SendSucceeded(', 'preview.commit(reply)',
                       'repository.replaceSession(', 'assertSame(owner, repo.attachmentOwner)'):
            self.assertIn(marker, FIXTURES)


if __name__ == '__main__':
    unittest.main()
