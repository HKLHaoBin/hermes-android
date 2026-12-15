"""Source contracts only. Kotlin fixtures exercise the exchange separately."""
import re
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / 'android/app/src'
PACKAGE = Path('java/io/github/hermesandroid')
MAIN = SRC / 'main' / PACKAGE
WIRE = (MAIN / 'NativeModelExchange.kt').read_text(encoding='utf-8')
READER = (MAIN / 'NativeSessionReader.kt').read_text(encoding='utf-8')
FIXTURE = (SRC / 'test' / PACKAGE / 'NativeModelExchangeTest.kt').read_text(encoding='utf-8')


class ModelExchangeContract(unittest.TestCase):
    def test_closed_methods_and_fields(self):
        self.assertEqual(re.findall(r'@WorkerThread\s+fun (\w+)\(', WIRE), [
            'updateSessionModel', 'updateDefaultModel', 'readEffort', 'writeEffort'])
        self.assertEqual(re.findall(r'"(/api/[^" ]+)"', WIRE), [
            '/api/session/update', '/api/default-model', '/api/reasoning', '/api/reasoning'])
        for route, fields in [('SESSION', ['session_id', 'model', 'model_provider']),
                              ('DEFAULT', ['model', 'provider']), ('WRITE', ['effort', 'model', 'provider'])]:
            line = WIRE.split('Route.' + route + ' -> json(', 1)[1].splitlines()[0]
            self.assertEqual(re.findall(r'"(\w+)" to ', line), fields)
        self.assertIn('"?model=" + URLEncoder.encode(id, "UTF-8")', WIRE)
        self.assertIn('"&provider=" + URLEncoder.encode(provider, "UTF-8")', WIRE)
        self.assertNotIn('NativeSessionCreator(', WIRE)
        self.assertNotIn('HermesFeaturePort', WIRE)

    def test_auth_and_dispatch_fence(self):
        self.assertEqual(re.findall(r'https?://[^"\s]+', WIRE), ['http://127.0.0.1:${admitted.port}'])
        for header in ('Cookie', 'Origin', 'Referer', 'X-Hermes-Session-Token', 'X-Hermes-CSRF-Token'):
            self.assertIn(f'connection.setRequestProperty("{header}",', WIRE)
        for field in ('startedAt', 'runtimeJobId', 'payloadId', 'port', 'pid', 'token', 'webCookie'):
            self.assertIn(f'live.{field} == admitted.{field}', WIRE)
        for marker in ('!onWorker()', 'Proxy.NO_PROXY', 'instanceFollowRedirects = false', 'useCaches = false',
                       'CSRF_KEY.findAll(html).single()', 'phase.compareAndSet(Phase.BEFORE, Phase.DISPATCHED)',
                       'phase.getAndSet(Phase.CANCELLED)', 'dispatched -> Result.Uncertain',
                       'reply.owner === generation', 'reply.operation === operation'):
            self.assertIn(marker, WIRE)
        order = ['setFixedLengthStreamingMode(body.size)', 'call.beginDispatch()', 'connection.outputStream',
                 'output.write(body)', 'connection.responseCode']
        offsets = [WIRE.index(marker) for marker in order]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(WIRE.count('output.write(body)'), 1)

    def test_bounded_decode_and_non_reflective_failure(self):
        self.assertIn('internal class SessionJson(', READER)
        self.assertNotIn('class SessionJson(', WIRE)
        for marker in ('task.get(call.remaining(), TimeUnit.NANOSECONDS)', 'ArrayBlockingQueue<Runnable>',
                       'length in 1L..MAX_BYTES.toLong()', 'bytes.size() + count <= MAX_BYTES',
                       'length == bytes.size().toLong()', 'throwOnInvalidSequence = true',
                       'SessionJson(reply).parse()', 'clean(key)', 'clean(child)', 'csrf !in it',
                       'admitted.token !in it', 'value !in it', 'call.disconnect()'):
            self.assertIn(marker, WIRE)
        self.assertNotRegex(WIRE, r'\b(?:println|printStackTrace|Log\.|failure\.message|JSONObject\()')

    def test_synthetic_connections_exercise_production_methods(self):
        for marker in ('NativeModelExchange(snapshot,', ': HttpURLConnection(endpoint)',
                       'wire.updateSessionModel(', 'wire.updateDefaultModel(', 'wire.writeEffort(',
                       'wire.readEffort(', 'assertRequest(', 'Result.NotDispatched', 'Result.ReadFailed',
                       'Result.Uncertain', 'Result.Decoded', 'uncertainOnce', 'SocketTimeoutException',
                       'noDecodedKeyOrValueMayEchoAuthentication', 'staleReadAndExpiredPostCannotReturnLateData'):
            self.assertIn(marker, FIXTURE)
        self.assertNotIn('.openConnection(', FIXTURE)


if __name__ == '__main__':
    unittest.main()
