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
        self.assertIn('lastOperationSequence += OperationKind.SEND to settled', hook)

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
