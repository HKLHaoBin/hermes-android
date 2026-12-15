"""Source contracts only. The controlled socket fixtures require separate Kotlin execution."""
from pathlib import Path
import re
import unittest


SRC = Path(__file__).resolve().parents[1] / 'android/app/src'
PACKAGE = Path('java/io/github/hermesandroid')
MAIN = SRC / 'main' / PACKAGE
WIRE = (MAIN / 'NativeAttachmentExchange.kt').read_text(encoding='utf-8')
CODEC = (MAIN / 'NativeAttachmentCodec.kt').read_text(encoding='utf-8')
ADAPTER = (MAIN / 'AttachmentCapabilityAdapter.kt').read_text(encoding='utf-8')
FIXTURE = (SRC / 'test' / PACKAGE / 'NativeAttachmentExchangeTest.kt').read_text(encoding='utf-8')
SEND = WIRE.split('fun send(', 1)[1].split('private fun response(', 1)[0]


class ExchangeContract(unittest.TestCase):
    def ordered(self, source, *steps):
        for step in steps:
            self.assertIn(step, source, msg=f'missing or misplaced: {step}')
            source = source.split(step, 1)[1]

    def test_only_typed_attachment_operations(self):
        self.assertEqual(re.findall(r'^    fun (\w+)\(', WIRE, re.M), ['preflight', 'upload'])
        self.assertEqual(re.findall(r'"(/api/[^" ]+)"', WIRE), [
            '/api/android/attachments/preflight', '/api/android/attachments/upload'])
        self.assertIn('PREFLIGHT("/api/android/attachments/preflight")', WIRE)
        self.assertIn('UPLOAD("/api/android/attachments/upload")', WIRE)
        for method, arg, parameter, result in (
            ('preflight', 'attachments', 'List<AttachmentEnvelope>', 'AttachmentCapabilityResult'),
            ('upload', 'prepared', 'PreparedAttachment', 'AttachmentUploadResult'),
        ):
            signature = f'fun {method}(operation: AttachmentOperation, {arg}: {parameter})'
            self.assertIn(f'@WorkerThread\n    {signature}: {result}', WIRE)
            self.assertIn(f'{signature}: Request<{result}>', CODEC)
            encoded_arg = 'snapshot' if method == 'preflight' else arg
            self.assertIn(f'codec.{method}(operation, {encoded_arg})', WIRE)
        self.ordered(WIRE, 'require(count in 1..20)', 'List(count) { attachments[it] }', 'codec.preflight(')
        self.ordered(WIRE, 'Route.PREFLIGHT', 'throw UnverifiedPreflight()', 'codec.preflight(',
                     'uploadOnce(operation) { codec.upload(operation, prepared) }',
                     'Route.UPLOAD', 'AttachmentUploadResult.Uncertain()')
        self.ordered(ADAPTER, 'transport.preflight(draft.operation, draft.attachments)', 'PREFLIGHT_UNCERTAIN',
                     'transport.upload(draft.operation, attachment)', 'UPLOAD_UNCERTAIN', 'transport.submitTurn(')
        self.assertNotRegex(WIRE, r'AttachmentTransport|submitTurn|clearIfMatches|sourceUri|openStream|Base64|HermesFeaturePort')

    def test_fixed_authority_and_single_post(self):
        for marker in ('Socket(Proxy.NO_PROXY)', 'InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1))',
                       'admitted.port in 1..65535', 'admitted.startedAt > 0', 'admitted.runtimeJobId.isNotBlank()',
                       'header(admitted.token)', 'admitted.webCookie.substringBefore', 'removePrefix("hermes_session=")',
                       'value != cookie && header(value)', 'CSRF_KEY.findAll(page).single()', 'CSRF_VALUE.matchAt(',
                       'require(header(csrf))', 'HermesRuntime.Phase.RUNNING', 'owns(operation)'):
            self.assertIn(marker, WIRE)
        for name in ('phase', 'startedAt', 'runtimeJobId', 'payloadId', 'port', 'pid', 'token', 'webCookie'):
            self.assertIn(f'live.{name} == admitted.{name}', WIRE)
        self.assertEqual(WIRE.count('call.send('), 2)
        self.assertEqual(WIRE.count('socket.connect('), 1)
        self.assertNotRegex(WIRE, r'URL\(|openConnection|ProxySelector|HttpClient|println\(|Log\.|printStackTrace|failure\.message')
        self.ordered(SEND, '127.0.0.1:${admitted.port}', 'request?.body()', 'GET / HTTP/1.1',
                     'POST ${route.path} HTTP/1.1', 'Host: $host', 'Origin: http://$host', 'Referer: http://$host/',
                     'Cookie: $cookie', 'X-Hermes-Session-Token: ${admitted.token}', 'Accept: $media',
                     'Connection: close', 'request.contentLength == requireNotNull(body).size',
                     'X-Hermes-CSRF-Token: ${requireNotNull(csrf)}', 'Content-Type: ${request.contentType}',
                     'Content-Length: ${request.contentLength}', 'guard()', 'open()',
                     'socket.connect(InetSocketAddress(LOOPBACK, admitted.port), timeout(5_000))',
                     'socket.soTimeout = timeout(20_000)', 'guard()', 'compareAndSet(Phase.BEFORE, Phase.DISPATCHED)',
                     'guard()', 'socket.getOutputStream()', 'guard()', 'output.write(headers)', 'guard()',
                     'output.write(body, offset, count)', 'offset += count', 'response(', 'finally', 'socket.close()')
        self.assertNotRegex(SEND, r'Transfer-Encoding:|Content-Encoding:|\?[^\s]*=http')

    def test_bounded_and_owned_through_decode(self):
        self.ordered(WIRE, '!onWorker()', 'timeoutMillis !in 1L..60_000L', 'val call = Call(operation)',
                     'network.submit<T>', 'call.guard()', 'sessionCookie()', 'val request = encode()',
                     'call.send(cookie)', 'throwOnInvalidSequence = true', 'call.guard()',
                     'call.send(cookie, route, request, csrf)', 'call.guard()',
                     'request.decode(reply.status, reply.bytes)', 'call.guard()', 'task.get(minOf(call.remaining()',
                     'call.guard()', 'return result', 'call.abort()', 'task.cancel(false)',
                     'Thread.currentThread().interrupt()', 'if (!dispatched) throw NotDispatched()', 'return uncertain()')
        for marker in ('deadline - System.nanoTime()', 'phase.getAndSet(Phase.CANCELLED)',
                       'cleanup.execute', 'ArrayBlockingQueue<Runnable>(2)', '!caller.isInterrupted',
                       'MAX_HTML = 2 * 1024 * 1024', 'require(--budget >= 0)', 'NativeAttachmentCodec.MAX_RESPONSE_BYTES',
                       'status in 400..599', '"transfer-encoding", "content-encoding" -> error',
                       'require(!typed', 'require(typed)', 'require(length == null', 'require(it in 1..limit)',
                       'count > 0 && bytes.size() + count <= cap', 'length == null || bytes.size() == length'):
            self.assertIn(marker, WIRE)

    def test_controlled_socket_fixtures_exercise_production_paths(self):
        for case in ('authenticatedPreflightAndSingleFileFrames', 'onlyExactServiceDenialsAreDefinitive',
                     'missingMalformedAndAmbiguousNeverReplay', 'refuseBeforeMutation',
                     'malformedAuthorityAndRevokedGenerationOpenNothing',
                     'staleOrPartialPostCannotPublishOrRetry', 'interruptAndDeadlineCloseBlockedPost'):
            self.assertIn('@Test fun ' + case + '()', FIXTURE)
        for marker in ('NativeAttachmentExchange(', 'wire().preflight(op,', '"uploadOnce", AttachmentOperation::class.java',
                       'codec.multipart(op, item(bytes), bytes)', 'method.invoke(wire(', 'assertWire(',
                       'assertArrayEquals(write.encodeToByteArray() + request.body()', 'assertClosedOnce()',
                       'assertEquals(2, opened.get())', 'AttachmentUploadResult.Confirmed',
                       'AttachmentFailureCode.UPLOAD_RECEIPT_INVALID', 'AttachmentFailureCode.CAPABILITY_UNSUPPORTED',
                       'NativeAttachmentExchange.UnverifiedPreflight', 'caller.interrupt()'):
            self.assertIn(marker, FIXTURE)
        self.assertNotRegex(FIXTURE, r'super\.connect\(|openConnection\(')


if __name__ == '__main__':
    unittest.main()
