"""Static guards for the one-shot queue. Kotlin fixtures are not executed here."""
from pathlib import Path
import re
import unittest

SRC = Path(__file__).resolve().parents[1] / 'android/app/src'
PACKAGE = 'java/io/github/hermesandroid'
QUEUE = (SRC / 'main' / PACKAGE / 'NativeActionQueue.kt').read_text(encoding='utf-8')
TEST = (SRC / 'test' / PACKAGE / 'NativeActionQueueTest.kt').read_text(encoding='utf-8')


class NativeActionQueueSource(unittest.TestCase):
    def test_bounded_async_path(self):
        for marker in ('ArrayBlockingQueue<Runnable>', 'ThreadPoolExecutor.AbortPolicy()',
                       'Looper.getMainLooper()', 'posts.tryAcquire()', 'handler.post',
                       'if (!posted) throw RejectedExecutionException()', 'posts.release()'):
            self.assertIn(marker, QUEUE)
        self.assertNotRegex(QUEUE, r'CallerRunsPolicy|Executors\.|runBlocking|\.join\(|\.await\(|'
                                  r'\.get\(|\.sleep\(|\.wait\(|\.acquire\(|\.put\(')
        self.assertNotRegex(QUEUE, r'@Composable|android\.webkit|java\.net|HermesChatActionResult|'
                                  r'ApplyResult|\.apply\(result\)|clearDraft|\.subscribe\(')

    def test_admission_is_not_delivery(self):
        schedule = QUEUE.split('fun <I : HermesFeatureIntent, R> schedule(', 1)[1].split('fun <R> runTask', 1)[0]
        self.assertLess(schedule.index('Refusal.DUPLICATE'), schedule.index('begin(intent)'))
        self.assertLess(schedule.index('begin(intent)'), schedule.index('worker.execute { runTask(slot) }'))
        self.assertNotRegex(schedule, r'\b(task|callback|work)\(')
        self.assertIn('owner.execute { deliver(slot) }', QUEUE)
        self.assertIn('Status.POST_REJECTED', QUEUE)
        self.assertIn('ticket.workerRejected = true', QUEUE)

    def test_identity_checked_at_execution_and_delivery(self):
        for method, call in [('runTask', 'task()'), ('deliver', 'callback(result)')]:
            body = QUEUE.split(f'fun <R> {method}(', 1)[1].split('\n    }', 1)[0]
            self.assertLess(body.index('onOwner()'), body.index('current()'))
            self.assertLess(body.index('current()'), body.index('owns(ticket, fence)'))
            self.assertLess(body.index('owns(ticket, fence)'), body.index(call))
        for marker in ('active[ticket.kind]?.ticket !== ticket', 'slot.ticket === ticket',
                       'ticket.fence == fence', 'matches(intent, result)', 'Status.CLOSED', 'slot.detach()'):
            self.assertIn(marker, QUEUE)
        for value in ('result', 'receipt'):
            self.assertIn(f'{value}.fence == intent.fence && {value}.operationToken == intent.operationToken', QUEUE)

    def test_fixtures_exercise_production_type(self):
        self.assertIn('NativeActionQueue(worker, owner,', TEST)
        self.assertIn('queue.submit(intent, repository::begin', TEST)
        self.assertIn('queue.submitTurn(send, repository::begin', TEST)
        self.assertNotRegex(TEST, r'class (Fake)?NativeActionQueue\b|Thread\.sleep')
        cases = set(re.findall(r'@Test\s+fun (\w+)', TEST))
        for case in ('admissionIsNotCompletionAndOnlyOwnerApplies',
                     'duplicateBlockedThroughOwnerDeliveryAndSlotReleasedOnce',
                     'unavailableStaleAndDeniedDoNotDispatch',
                     'replacedGenerationBeforeWorkAndAfterPostCannotPublish',
                     'invalidatedPostCannotRetireSameTokenSuccessor',
                     'workerRefusalAfterBeginPostsOneFailure',
                     'postRefusalIsObservableWithoutWorkerFallback',
                     'thrownWorkDoesNotReplayOrReportSuccess',
                     'wrongFamilyTokenOrFenceNeverReachesApply',
                     'closeDropsQueuedWorkAndPostedDelivery',
                     'stopReceiptCannotCompleteSendEvenWithMatchingToken',
                     'receiptIsHandedToTurnOwnerWithoutFinalizingSend'):
            self.assertIn(case, cases)


if __name__ == '__main__':
    unittest.main()
