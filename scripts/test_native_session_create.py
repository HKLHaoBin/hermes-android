"""Static checks only. No Kotlin execution, server imports or network access."""
import ast
import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'android/app/src'
PACKAGE = 'java/io/github/hermesandroid'
CREATOR = (SRC / 'main' / PACKAGE / 'NativeSessionCreator.kt').read_text(encoding='utf-8')
TEST = (SRC / 'test' / PACKAGE / 'NativeSessionCreatorTest.kt').read_text(encoding='utf-8')


class SessionCreateSource(unittest.TestCase):
    def test_only_pinned_creation_without_worktree(self):
        bridge = ast.parse((ROOT / 'scripts/android_gateway_bridge.py').read_text(encoding='utf-8'))
        branch, = [n for n in ast.walk(bridge) if isinstance(n, ast.If)
                   and ast.unparse(n.test) == "method == 'session.create'"]
        post, = [n for stmt in branch.body for n in ast.walk(stmt) if isinstance(n, ast.Call)
                 and ast.unparse(n.func) == 'self._request']
        method, path = map(ast.literal_eval, post.args[:2])
        self.assertEqual((method, path), ('POST', '/api/session/new'))
        initial, = [ast.literal_eval(n.value) for n in branch.body if isinstance(n, ast.Assign)
                    and ast.unparse(n.targets[0]) == 'body']
        self.assertIs(initial['worktree'], False)
        self.assertEqual(re.findall(r'/api/[^"\s]+', CREATOR), [path])
        self.assertIn('val path = if (csrf == null) "/" else "/api/session/new"', CREATOR)
        self.assertIn('connection.requestMethod = if (csrf == null) "GET" else "POST"', CREATOR)
        body, = re.findall(r'val body = """(.*?)"""\.encodeToByteArray\(\)', CREATOR)
        self.assertEqual(list(json.loads(body)), ['worktree'])
        self.assertIs(json.loads(body)['worktree'], False)
        self.assertEqual(CREATOR.count('output.write(body)'), 1)
        self.assertEqual(CREATOR.count('connection.outputStream'), 1)
        self.assertEqual(CREATOR.count('exchange(call, cookie, csrf)'), 1)
        for forbidden in ('prompt.submit', 'session.create', 'session.resume', 'AgentJobClient',
                          'sendMessage', 'send(', 'WebView', 'HermesRuntime.update', 'appendLog(',
                          'printStackTrace', 'errorStream', 'Log.', '@Composable', 'replaceSession('):
            self.assertNotIn(forbidden, CREATOR)

    def test_authenticated_one_shot_transport(self):
        self.assertEqual(re.findall(r'https?://[^"\s]+', CREATOR), ['http://127.0.0.1:${admitted.port}'])
        for marker in ('@WorkerThread', 'Proxy.NO_PROXY', 'instanceFollowRedirects = false',
                       'setFixedLengthStreamingMode(body.size)', 'HermesRuntime.Phase.RUNNING',
                       'live.runtimeJobId == admitted.runtimeJobId', 'live.startedAt == admitted.startedAt',
                       'live.webCookie == admitted.webCookie', 'live.token == admitted.token',
                       'compareAndSet(Phase.BEFORE, Phase.DISPATCHED)', 'phase.getAndSet(Phase.CANCELLED)',
                       'task.get(call.remaining(), TimeUnit.NANOSECONDS)', 'bytes.size() + count <= MAX_BYTES',
                       'throwOnInvalidSequence = true', 'session["session_id"] as String'):
            self.assertIn(marker, CREATOR)
        for header in ('Cookie', 'Origin', 'Referer', 'X-Hermes-Session-Token', 'X-Hermes-CSRF-Token'):
            self.assertIn(f'connection.setRequestProperty("{header}",', CREATOR)
        self.assertLess(CREATOR.index('call.beginDispatch()'), CREATOR.index('connection.outputStream'))
        self.assertLess(CREATOR.index('connection.outputStream'), CREATOR.index('output.write(body)'))

    def test_fixtures_use_real_adapter_with_synthetic_connections(self):
        for marker in ('NativeSessionCreator(snapshot,', ': HttpURLConnection(url)', 'owner.create(',
                       'Result.NotDispatched', 'Result.Created', 'Result.Uncertain', 'SocketTimeoutException',
                       'restartBeforeAndAfterDispatchHaveDifferentOutcomes',
                       'expiredBootstrapCannotWriteAndLateResponseCannotConfirm',
                       'requiresUnambiguousNestedIdentityAndCompleteJson', 'assertUncertainOnce()'):
            self.assertIn(marker, TEST)
        self.assertNotIn('.openConnection(', TEST)


if __name__ == '__main__':
    unittest.main()
