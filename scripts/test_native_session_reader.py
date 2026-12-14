"""Source contracts only: compare the reader and fixtures to the pinned Android/WebUI sources.

Does not import or run the gateway, Android, networking or the Kotlin/JUnit fixtures.
"""
import ast
import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "android/app/src"
PACKAGE = "java/io/github/hermesandroid"
MAIN = SRC / "main" / PACKAGE


def source(path):
    return path.read_text(encoding="utf-8")


READER = source(MAIN / "NativeSessionReader.kt")
FIXTURES = source(SRC / "test" / PACKAGE / "NativeSessionReaderTest.kt")
PORT = source(MAIN / "ui/HermesFeaturePort.kt")
STATE = source(MAIN / "ui/HermesUiState.kt")
BRIDGE = source(ROOT / "scripts/android_gateway_bridge.py")
HISTORY = source(SRC / "main/assets/ui/app.js").split("function renderHistory(messages)", 1)[1].split(
    "requestAnimationFrame", 1
)[0]


def fixture(name):
    literal = re.search(rf'const val {name} = """(.*?)"""', FIXTURES, re.S)
    if literal is None:
        raise AssertionError(f"Missing JSON fixture: {name}")
    return json.loads(literal.group(1))


def dispatch_get(method):
    """Extract the gateway GET expression without executing gateway code."""
    branch, = [node for node in ast.walk(ast.parse(BRIDGE))
               if isinstance(node, ast.If) and ast.unparse(node.test) == f"method == '{method}'"]
    calls = [node for stmt in branch.body for node in ast.walk(stmt)
             if isinstance(node, ast.Call) and ast.unparse(node.func) == "self._request"]
    call, = calls
    if ast.literal_eval(call.args[0]) != "GET":
        raise AssertionError(f"Gateway method is not a GET: {method}")
    return call.args[1]


class NativeSessionSourceTests(unittest.TestCase):
    def test_only_pinned_history_and_list_routes(self):
        listing = ast.literal_eval(dispatch_get("session.list"))
        selected = dispatch_get("session.resume")
        self.assertEqual(ast.unparse(selected.left.right), "urllib.parse.quote(sid)")
        path = ast.literal_eval(selected.left.left) + "$encoded" + ast.literal_eval(selected.right)
        metadata = "/api/session?session_id=$encoded&messages=0"
        self.assertCountEqual(re.findall(r'"(/api/[^"\n]*)"', READER), [listing, path, metadata, "/api/models"])
        history = READER.split("fun readSession(", 1)[1].split("\n    }\n", 1)[0]
        self.assertIn(f'get("{path}", request)', history)
        self.assertIn("val session = selectedSession(root, id)", history)
        self.assertIn('URLEncoder.encode(id, "UTF-8")', history)
        self.assertEqual(re.findall(r'requestMethod = "(\w+)"', READER), ["GET"])
        self.assertEqual(READER.count("@WorkerThread"), 3)
        for forbidden in ("@Composable", "WebView", "AgentJobClient", "outputStream", "errorStream",
                          "appendLog(", "printStackTrace", "HermesRuntime.update", "Log."):
            self.assertNotIn(forbidden, READER)

    def test_loopback_auth_and_complete_bounded_response(self):
        job = source(MAIN / "AgentJobClient.kt")
        smoke = source(ROOT / "scripts/smoke_webui.py")
        self.assertIn("ready.read_text().split(';', 1)[0]", smoke)
        self.assertIn("admitted.webCookie.substringBefore(';')", READER)
        for header in ("Cookie", "X-Hermes-Session-Token", "Origin", "Referer", "Accept"):
            marker = f'setRequestProperty("{header}",'
            self.assertIn(marker, job)
            self.assertIn(marker, READER)
        for marker in ('"http://127.0.0.1:${admitted.port}"', 'openConnection(Proxy.NO_PROXY)',
                       'instanceFollowRedirects = false', 'useCaches = false', 'connectTimeout = 5_000',
                       'readTimeout = 20_000', 'connection.disconnect()', 'output.size() + count <= MAX_BYTES',
                       'length == output.size().toLong()', 'throwOnInvalidSequence = true'):
            self.assertIn(marker, READER)
        self.assertLess(READER.index("responseCode == HttpURLConnection.HTTP_OK"),
                        READER.index("readBounded(connection, request)"))
        self.assertIn("deniesAuthenticationRedirectAndTransportFailuresWithoutBodyOrDiagnostics", FIXTURES)
        self.assertIn("302, 401, 403", FIXTURES)
        self.assertIn("!it.bodyOpened && it.closed", FIXTURES)

    def test_single_deadline_includes_blocking_headers_and_body(self):
        caller = READER.split('private fun <T> read(', 1)[1].split('private fun requireAdmitted', 1)[0]
        ordered = ['val request = Request(requestTimeoutMillis)', 'network.submit<T> {', 'val result = project(request)',
                   'task.get(request.remaining(), TimeUnit.NANOSECONDS).also { request.remaining() }',
                   'if (task.cancel(false)) request.cancel()']
        positions = [caller.index(marker) for marker in ordered]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn('disconnect()', caller)
        self.assertIn('deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMillis)', READER)
        self.assertIn('deadline - System.nanoTime()', READER)
        self.assertIn('cleanup.submit { disconnect() }', READER)
        self.assertIn('ArrayBlockingQueue<Runnable>(2)', READER)
        fetch = READER.split('private fun fetch(', 1)[1].split('private companion object', 1)[0]
        self.assertRegex(fetch, r'request.remaining\(\)\s+check\(connection.responseCode == HttpURLConnection.HTTP_OK\)')
        self.assertRegex(fetch, r'input.read\(buffer\)\s+request.remaining\(\)')
        self.assertIn('slowHeadersAndDisconnectCannotHoldEitherCallerPastTheDeadline', FIXTURES)
        self.assertIn('disconnecting.await(1, TimeUnit.SECONDS)', FIXTURES)

    def test_both_projections_share_the_single_timed_worker(self):
        self.assertEqual(READER.count('Request(requestTimeoutMillis)'), 1)
        self.assertEqual(READER.count('network.submit'), 1)
        self.assertEqual(READER.count('task.get('), 1)
        self.assertIn('throw (failure.cause ?: failure)', READER)
        self.assertRegex(READER, r'network.submit<T> \{[^{}]*val result = project\(request\)[^{}]*\sresult\s*\}')
        for method, success in [('listSessions', 'NativeSessionListResult.Loaded'),
                                ('readSession', 'SessionReadSucceeded'),
                                ('readModelInventory', 'NativeModelReadResult.Loaded')]:
            body = READER.split(f'fun {method}(', 1)[1].split('\n    }\n', 1)[0]
            self.assertRegex(body, r'= read\(\{[^}]+\}\) \{ request ->')
            self.assertRegex(body, r'val root = get\("/api/[^"\n]+", request\)')
            self.assertLess(body.index('val root = get('), body.index(success + '('))
        get = READER.split('private fun get(path:', 1)[1].split('private class Request', 1)[0]
        self.assertRegex(get, r'val bytes = fetch\(path, request\)\s+request.remaining\(\)\s+val root = SessionJson\(bytes')
        self.assertRegex(get, r'\.parse\(\)\.record\(\)\s+request.remaining\(\)\s+return root')
        self.assertNotIn('requireCurrent()', get)  # The fixture blocks the post-projection fence.
        self.assertNotIn('submit', get)
        regression = FIXTURES.split('fun blockedProjectionCannotHoldEitherCallerOrReturnLateSuccess()', 1)[1].split('@Test', 1)[0]
        for marker in ('for (listing in listOf(true, false))', 'reply?.closed == true', 'slow.listSessions()',
                       'assertFailure(slow)', 'assertEquals(0L, projecting.count)', 'assertEquals(1L, exited.count)',
                       'assertTrue(elapsed in 400L..3_000L)', 'release.countDown()'):
            self.assertIn(marker, regression)

    def test_list_field_precedence_and_real_empty_array(self):
        listing = BRIDGE.split('elif method == "session.list":', 1)[1].split('elif method ==', 1)[0]
        self.assertIn('data.get("sessions", [])', listing)
        self.assertIn('root.array("sessions").map', READER)
        self.assertIn('require(seen.add(id))', READER)
        self.assertIn('this[key] as List<*>', READER)
        self.assertNotIn('mapNotNull', READER)
        self.assertEqual(fixture("EMPTY"), {"sessions": []})
        rows = fixture("ROWS")["sessions"]
        self.assertEqual(len(rows), 2)
        for keys in (("id", "session_id"), ("display_title", "title"),
                     ("preview", "last_message", "last_message_preview")):
            positions = [listing.index(f'row.get("{key}")') for key in keys]
            self.assertEqual(positions, sorted(positions))
            if keys[0] != "id":
                self.assertIn('row.firstText(' + ', '.join(map(json.dumps, keys)) + ')', READER)
        for row in rows:
            self.assertTrue(set(row) <= set(re.findall(r'row.get\("(\w+)"\)', listing)))
            self.assertIn('NativeSessionRow(' + ', '.join(map(json.dumps, row.values())) + ')', FIXTURES)
        self.assertIn('reader(body).listSessions() as NativeSessionListResult.Failed', FIXTURES)

    def test_selection_fence_and_history_projection_against_sources(self):
        projection = BRIDGE.split('def _session_projection(', 1)[1].split('\ndef ', 1)[0]
        for field in ("session", "session_id", "id", "messages", "title", "profile"):
            self.assertIn(f'"{field}"', projection)
            self.assertIn(f'"{field}"', READER)
        self.assertIn('raw.get("session", raw)', projection)
        self.assertIn('if ("session_id" in this) this["session_id"] else this["id"]', READER)
        self.assertIn('match(session.identity(), id)', READER)
        self.assertIn('session.array("messages")', READER)
        self.assertIn('m.display_kind === \'hidden\'', HISTORY)
        self.assertIn('m.text != null ? m.text : textOf(m.content)', HISTORY)
        self.assertIn('message.text("display_kind") == "hidden"', READER)
        self.assertIn('message.text("text") ?: message.text("content")', READER)
        for role in ("user", "assistant", "tool"):
            self.assertIn(f"m.role === '{role}'", HISTORY)
            self.assertIn(f'"{role}" -> MessageRole.{role.upper()}', READER)
        for result in ("SessionReadSucceeded", "SessionReadFailed"):
            self.assertIn(f"data class {result}(", PORT)
            self.assertIn(f"{result}(intent.fence, intent.operationToken,", READER)
        self.assertIn('SessionFence(sessionId, ++nextGeneration)', PORT)
        self.assertIn('fence = intent.fence', READER)
        self.assertIn('val models: ModelInventoryState = ModelInventoryState()', PORT)
        self.assertIn('val availableModels: List<ModelOption> = emptyList()', STATE)
        self.assertNotIn('ModelOption(', READER)
        history = fixture("HISTORY")["session"]
        self.assertEqual(history["session_id"], fixture("ROWS")["sessions"][0]["id"])
        self.assertNotEqual(fixture("WRONG")["session"]["session_id"], history["session_id"])
        self.assertEqual(history["messages"][0]["content"], "Hello")
        self.assertEqual(history["messages"][-1]["text"], "Reply\n二")
        self.assertIn('assertSame(intent.fence, snapshot.session.fence)', FIXTURES)
        self.assertIn('assertEquals(ModelInventoryState(), snapshot.models)', FIXTURES)

    def test_generation_fenced_before_and_after_projection(self):
        runtime = source(MAIN / "HermesRuntime.kt")
        service = source(MAIN / "HermesService.kt")
        self.assertIn('startedAt = System.currentTimeMillis()', service)
        self.assertIn('runtimeJobId = record.jobId', service)
        self.assertIn('live.phase != HermesRuntime.Phase.RUNNING', READER)
        for field in ('port', 'startedAt', 'runtimeJobId', 'pid', 'payloadId', 'token', 'webCookie'):
            self.assertIn(f'val {field}:', runtime)
            self.assertIn(f'live.{field} != admitted.{field}', READER)
        self.assertRegex(READER, r'requireCurrent\(\)\s+val result = project\(request\)\s+requireCurrent\(\)\s+request.remaining\(\)\s+result')
        self.assertIn('fencesBothResultsEvenIfTheRuntimeChangesAtDisconnect', FIXTURES)
        self.assertIn('doesNotOpenOnUnavailableOrReplacedRuntime', FIXTURES)

    def test_strict_decoding_and_non_reflective_failures(self):
        for guard in ('key !in fields', 'pos == source.length', 'depth <= 32', 'remaining-- > 0',
                      'obj["error"] == null', 'admitted.token !in text && cookieValue !in text',
                      'require(!text.isNullOrBlank())'):
            self.assertIn(guard, READER)
        self.assertNotIn('catch (e:', READER)
        self.assertEqual(re.findall(r'HermesFeatureError\(HermesErrorCode\.\w+, "([^"]*)"\)', READER),
                         ['Session or runtime changed', 'Session data unavailable'])
        for name in ('rejectsMalformedOrPartialDataRatherThanReturningEmptyHistory',
                     'rejectsMissingConflictingOrWrongSessionIdentity',
                     'supportsFlatEmptyHistoryAndEncodesTheExactIdentity'):
            self.assertIn(name, FIXTURES)
        self.assertIn('assertFalse(result.toString().contains("fixture-"))', FIXTURES)
        self.assertIn('assertFalse(failed.toString().contains("fixture-"))', FIXTURES)


if __name__ == "__main__":
    unittest.main()
