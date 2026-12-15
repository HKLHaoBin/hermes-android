"""Issue #81 source contracts only. Synthetic connection behavior belongs to the Kotlin fixtures."""

import re
import unittest
from pathlib import Path


SRC = Path(__file__).resolve().parents[1] / 'android/app/src'


def kotlin(tree, name):
    text = (SRC / tree / 'java/io/github/hermesandroid' / name).read_text(encoding='utf-8')
    return ' '.join(re.sub(r'(?m)^\s*//[^\n]*|/\*.*?\*/', '', text, flags=re.S).split())


class TurnExchangeContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code = kotlin('main', 'NativeTurnExchange.kt')
        cls.fixture = kotlin('test', 'NativeTurnExchangeTest.kt')

    def ordered(self, *markers):
        pos = 0
        for marker in markers:
            found = self.code.find(marker, pos)
            self.assertNotEqual(-1, found, marker)
            pos = found + len(marker)

    def test_closed_routes_and_auth(self):
        self.assertEqual(re.findall(r'/api/[^" ]+', self.code),
                         ['/api/chat/start', '/api/chat/cancel?stream_id=$encoded'])
        self.assertEqual(1, self.code.count('openConnection('))
        self.ordered('openConnection(Proxy.NO_PROXY)', 'call.request(cookie, "/")',
                     'CSRF_KEY.findAll(html).single()', 'call.request(cookie, "/api/chat/start", body, csrf)',
                     'URLEncoder.encode(handle.streamId, "UTF-8")', 'call.request(cookie, "/api/chat/cancel?',
                     '"http://127.0.0.1:${admitted.port}"', 'open(URL(base + path))',
                     'instanceFollowRedirects = false', 'useCaches = false',
                     'requestMethod = if (body == null) "GET" else "POST"')
        for header in ('Cookie', 'X-Hermes-Session-Token', 'Origin', 'Referer', 'X-Hermes-CSRF-Token'):
            self.assertIn(f'setRequestProperty("{header}"', self.code)
        self.assertNotRegex(self.code, r'\b(Log|println|WebView|MainActivity|AgentJobClient|JobLedger|HermesUiRepository|SendSucceeded|StopSucceeded)\b|\.subscribe\(')

    def test_exact_owner_and_stream_seam(self):
        events = kotlin('main', 'ui/NativeTurnEvents.kt')
        reader = kotlin('main', 'NativeTurnStream.kt')
        self.assertIn('class NativeTurnOwner( val fence: SessionFence, val operationToken: String, val streamOwner: String,', events)
        self.assertIn('private val owns: (NativeTurnOwner, String) -> Boolean', reader)
        self.assertIn('!owns(owner, streamId)', reader)
        self.ordered('@WorkerThread fun start(intent: SendMessageIntent)', 'intent.attachmentOperation != null',
                     'intent.attachmentSendRequest != null', 'ownsSend(fence, token)', 'reply["stream_id"] as String',
                     'identity(id)', 'reply["session_id"] == fence.sessionId', 'NativeTurnOwner(fence, token, UUID.randomUUID()',
                     'Admission(owner, id)', 'issued = result', 'if (!current(handle)) return null',
                     'NativeTurnStream(handle.owner, handle.streamId', 'owner == handle.owner && id == handle.streamId',
                     'admitted, runtime, open)', '@WorkerThread fun stop(intent: StopIntent, handle: Admission)',
                     'issued !== handle', 'intent.fence != owner.fence', 'intent.targetOperationToken != owner.operationToken',
                     'current(handle) && ownsStop(intent)', 'reply["stream_id"] == handle.streamId && reply["ok"] == true',
                     'reply["cancelled"] as Boolean', 'StopAcknowledged else StopDeclined', 'Receipt(intent.fence, token, result)')
        for field in ('startedAt', 'runtimeJobId', 'pid', 'port', 'payloadId', 'webCookie', 'token'):
            marker = f'live.{field} == admitted.{field}'
            self.assertIn(marker, reader)
            self.assertIn(marker, self.code)

    def test_both_mutations_cross_the_same_one_shot_boundary(self):
        self.ordered('!onWorker()', 'claimed.compareAndSet(false, true)', 'network.submit<Outcome>',
                     'task.get(call.remaining(), TimeUnit.NANOSECONDS)', 'call.guard()', 'call.abort()',
                     'if (dispatched) return Uncertain', 'claimed.set(false)', 'NotDispatched',
                     'phase.getAndSet(Phase.CANCELLED)', 'connection.setFixedLengthStreamingMode(body.size)',
                     'guard()', 'if (path != "/") check(phase.compareAndSet(Phase.BEFORE, Phase.DISPATCHED))',
                     'connection.outputStream.use', 'guard()', 'output.write(body)', 'guard()',
                     'connection.responseCode == HttpURLConnection.HTTP_OK')
        self.assertEqual(1, self.code.count('output.write('))
        self.assertEqual(1, self.code.count('connection.responseCode'))

    def test_bounded_decode_and_cleanup(self):
        self.ordered('intent.text.length !in 1..MAX_TEXT', 'body.size <= MAX_BODY', 'SessionJson(text).parse()',
                     'val deadline = System.nanoTime()', 'connection.connectTimeout', 'connection.readTimeout',
                     'connection.contentType?', 'length in 1L..limit.toLong()', 'connection.inputStream.use',
                     'bytes.size() + count <= limit', 'bytes.write(', 'length == bytes.size().toLong()',
                     'decodeToString(throwOnInvalidSequence = true)', 'finally {', 'connection.disconnect()',
                     'ArrayBlockingQueue<Runnable>')
        self.assertNotRegex(self.code, r'\b(readText|readBytes|readLine|optBoolean|optString)\(')

    def test_synthetic_fixtures_call_production_methods(self):
        for marker in ('HttpURLConnection(address)', 'NativeTurnExchange(', 'wire.start(send)',
                       'wire.stream(handle)', 'wire.stop(stop, handle)', 'NativeTurn.pending(handle.owner',
                       'assertSame(StopAcknowledged', 'StopDeclined', 'assertSame(Uncertain',
                       'assertSame(NotDispatched', 'assertEquals(1, posts.get())', 'assertEquals(1, cancels.get())',
                       'conflictingOrMissingIdentityCannotAdmitOrResend', 'staleOrForeignHandleCannotCancel',
                       'timeoutAndOwnershipLossRespectDispatchBoundary', 'malformedOrNegativeCancellationIsNotAcknowledgement'):
            self.assertIn(marker, self.fixture)
        self.assertNotIn('openConnection(', self.fixture)


if __name__ == '__main__':
    unittest.main()
