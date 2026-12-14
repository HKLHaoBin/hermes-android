"""Source guards for #70. Behavioral exercises are JVM fixtures, not Python replicas."""

import re
import unittest
from pathlib import Path


SRC = Path(__file__).resolve().parents[1] / "android/app/src"
PACKAGE = Path("java/io/github/hermesandroid")


def kotlin(tree, filename):
    source = (SRC / tree / PACKAGE / filename).read_text(encoding="utf-8")
    return " ".join(re.sub(r"(?m)^\s*//[^\n]*|/\*.*?\*/", "", source, flags=re.S).split())


class NativeTurnStreamSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code = kotlin("main", "NativeTurnStream.kt")
        cls.fixtures = kotlin("test", "NativeTurnStreamTest.kt")
        cls.receive = cls.code.split("private fun receive(", 1)[1].split("private companion object", 1)[0]

    def ordered(self, source, *markers):
        pos = 0
        for marker in markers:
            found = source.find(marker, pos)
            self.assertNotEqual(found, -1, marker)
            pos = found + len(marker)

    def test_worker_uses_only_the_owned_loopback_stream(self):
        self.ordered(self.code, "internal class NativeTurnStream(", "it.openConnection(Proxy.NO_PROXY)",
                     "fun subscribe(", "initial.owner == owner && initial.running", "val task = Runnable {",
                     "if (!closed) receive(initial, onTurn)", "queuedReader = task", "readers.execute(task)")
        self.ordered(self.receive, "if (!current()) return", 'val base = "http://127.0.0.1:${admitted.port}"',
                     'URLEncoder.encode(streamId, "UTF-8")', 'open(URL("$base/api/chat/stream?stream_id=$encoded"))',
                     "active.set(connection)", 'connection.requestMethod = "GET"', "instanceFollowRedirects = false",
                     'setRequestProperty("Accept", "text/event-stream")', 'setRequestProperty("Cookie", cookie)',
                     'setRequestProperty("X-Hermes-Session-Token", admitted.token)', "if (!current()) return",
                     "connection.responseCode == HttpURLConnection.HTTP_OK", 'equals("text/event-stream", true)',
                     "connection.inputStream.use", "readFrames(input, ::current)")
        self.assertEqual(self.code.count("/api/"), 1)
        self.assertEqual(self.code.count("openConnection("), 1)
        self.assertNotRegex(self.code, r"Last-Event-ID|replay=|\b(?:Log|println|WebView|MainActivity|SendSucceeded)\b")

    def test_ownership_and_cleanup(self):
        self.ordered(self.code, "override fun close()", "closed = true", "cleanup.execute { disconnect() }",
                     "private fun disconnect(opening: HttpURLConnection? = null)",
                     "(active.getAndSet(null) ?: opening)?.disconnect()", "!owns(owner, streamId)")
        for field in ("startedAt", "runtimeJobId", "pid", "port", "payloadId", "webCookie", "token"):
            self.assertIn(f"live.{field} == admitted.{field}", self.code)
        self.ordered(self.receive, "!turn.running || !current()", "turn = turn.reduce(owner, event)",
                     "if (!current()) return@synchronized false", "onTurn(turn)",
                     "decoder.decode(name, data, turn.assistant.text.length)", "publish(event)",
                     "publish(NativeTurnEvent.Failed)", "finally { closed = true disconnect(opening) }")
        self.assertEqual(self.code.count("onTurn(turn)"), 1)
        self.assertIn("checkIdentity(body)", self.code)
        self.assertIn("checkIdentity(session)", self.code)
        for key in ("session_id", "stream_id", "run_id", "operation_token", "stream_owner"):
            self.assertIn(f'"{key}"', self.code)

    def test_reader_retains_handshake_cleanup(self):
        self.ordered(self.receive, 'var opening: HttpURLConnection? = null', 'val connection = open(',
                     'active.set(connection)', 'synchronized(this) { if (!current()) return opening = connection }',
                     'check(connection.responseCode == HttpURLConnection.HTTP_OK)', 'if (!current()) return',
                     'check(connection.contentType?', 'if (!current()) return', 'connection.inputStream.use { input ->',
                     'if (!current()) return opening = null', 'readFrames(input, ::current)',
                     'finally { closed = true disconnect(opening) }')
        self.assertEqual(self.receive.count('opening = null'), 1)
        self.ordered(self.fixtures, '@Test fun closeDuringHandshakeStillDisconnectsAfterRejection()',
                     'f.beforeStatus = pause else f.beforeType = pause', 'f.subscription.close()',
                     'f.disconnected.await(', 'resume.countDown()', 'cleanup.await(', 'threads.last() === f.worker',
                     'assertEquals(0, f.bodyRequests.get())', 'assertTrue(f.updates.isEmpty())')

    def test_limits_before_buffering_and_reduction(self):
        self.ordered(self.code, "val count = input.read(chunk)", "count > 0 && count <= remaining",
                     "++frameBytes <= MAX_FRAME", "line.size() < MAX_LINE", "line.write(byte)",
                     "decodeToString(throwOnInvalidSequence = true)", "field.isEmpty()", "--frames >= 0",
                     "deliver(requireNotNull(name), data.toString())")
        self.ordered(self.code, "FrameJson(data).parse()", '"recovery_control" in body',
                     '"token" ->', "MAX_TEXT - length", "NativeTurnEvent.Delta(ordinal++, text)",
                     'if (name == "stream_end") NativeTurnEvent.Completed(fallback) else', "NativeTurnEvent.Done(fallback)")
        self.assertEqual(self.code.count("NativeTurnEvent.Completed("), 1)
        self.assertIn("text.length <= MAX_TEXT", self.code)
        self.assertIn("depth <= 32 && remaining-- > 0", self.code)
        self.assertIn("key !in fields", self.code)
        self.assertNotRegex(self.code, r"\b(?:readLine|readText|readBytes|readLines)\(")

    def test_empty_done_falls_back_only_to_the_checked_tail(self):
        self.ordered(self.code, 'snapshot(body, session, length, name == "done")', 'value.length <= MAX_TEXT',
                     'filterNot { done && length == 0 && it.isBlank() }', 'require(explicit.size <= 1)',
                     'if (length == 0 && session != null)', '(session["messages"] as List<*>).last()',
                     'checkIdentity(last)', 'last["role"] == "assistant" && last["display_kind"] != "hidden"',
                     'require(text.length <= MAX_TEXT)')
        self.assertIn('@Test fun emptyDoneUsesOnlyFinalVisibleAssistant()', self.fixtures)

    def test_rejection_is_fenced_without_caller_io(self):
        subscribe = self.code.split('@Synchronized fun subscribe(', 1)[1].split('override fun close()', 1)[0]
        self.ordered(subscribe, 'readers.execute(task)', 'catch (_: RejectedExecutionException)', 'queuedReader = null',
                     'if (!current()) return', 'initial.reduce(owner, NativeTurnEvent.Failed)',
                     'if (current()) onTurn(failed)', 'finally { closed = true }')
        self.assertEqual(subscribe.count('receive('), 1)
        self.assertIn('@Test fun saturatedReadersFailOnlyCurrentOwner()', self.fixtures)

    def test_disposal_removes_only_the_submitted_reader(self):
        self.ordered(self.code, 'private var queuedReader: Runnable? = null', '@Synchronized fun subscribe(',
                     'val task = Runnable { synchronized(this) { queuedReader = null }', 'queuedReader = task',
                     'readers.execute(task)', '@Synchronized override fun close() { closed = true',
                     'queuedReader?.let { readers.remove(it) } queuedReader = null', 'cleanup.execute')
        self.ordered(self.fixtures, 'reading.await(', 'neighbor.subscription.subscribe(initial)',
                     'old.subscription.close()', 'replacement.subscription.subscribe(initial)',
                     'rejected.updates.single()', 'release.countDown()', 'retired.all', 'MessageStatus.COMPLETE')

    def test_cr_delimits_and_paired_lf_is_counted_not_dispatched(self):
        self.ordered(self.code, 'var afterCR = false', 'while (current())', 'remaining -= count',
                     r"if (afterCR && byte == '\n'.code)", 'afterCR = false', 'check(++frameBytes <= MAX_FRAME)',
                     'continue', 'if (nextFrame)', 'frameBytes = 0', 'check(++frameBytes <= MAX_FRAME)',
                     r"afterCR = byte == '\r'.code", r"if (!afterCR && byte != '\n'.code)", 'line.write(byte)',
                     'decodeToString(throwOnInvalidSequence = true)', 'field.isEmpty()', 'nextFrame = true')
        self.assertIn('@Test fun crLfAndSplitCrLfDispatchExactlyOnce()', self.fixtures)

    def test_bom_is_consumed_only_on_the_first_strictly_decoded_line(self):
        frames = self.code.split('private fun readFrames(', 1)[1].split('private class ReplyEvents', 1)[0]
        self.ordered(frames, 'var firstLine = true', 'while (current())', 'remaining -= count',
                     '++frameBytes <= MAX_FRAME', 'line.size() < MAX_LINE', 'line.write(byte)',
                     'val decoded = line.toByteArray().decodeToString(throwOnInvalidSequence = true)',
                     r'val field = if (firstLine) decoded.removePrefix("\uFEFF") else decoded',
                     'firstLine = false', 'field.isEmpty()')
        self.assertEqual(frames.count('firstLine = true'), 1)
        self.assertIn('@Test fun onlyOneStreamLeadingBomIsConsumed()', self.fixtures)

    def test_retry_is_metadata_not_an_action(self):
        frames = self.code.split('private fun readFrames(', 1)[1].split('private class ReplyEvents', 1)[0]
        self.assertIn('field == "retry" || field.startsWith("retry:") -> Unit', frames)
        self.assertNotRegex(frames, r'\b(?:sleep|delay|toIntOrNull|toLong|toLongOrNull|subscribe|openConnection)\(')
        self.ordered(self.fixtures, '@Test fun retryMetadataDoesNotDispatchOrResubscribe()',
                     'for (split in listOf(1, 8192))', 'val updates = f.run()', 'assertEquals(1, f.connections.get())',
                     'listOf(MessageStatus.STREAMING, MessageStatus.COMPLETE)', 'MessageStatus.FAILED')

    def test_jvm_fixtures_reach_the_subscription(self):
        self.ordered(self.fixtures, "NativeTurn.pending(", "NativeTurnStream(", "object : HttpURLConnection(address)",
                     "subscription.subscribe(initial)", "updates.add(it)")
        for case in ("splitMultilineThroughFixedRoute", "snapshotsAndSideChannels", "terminalFailureAndCancellationWin",
                     "earlyEofAndMalformedInput", "boundedInputAndTransport", "wrongOwnerAndExplicitConflicts",
                     "replacementAndRuntimeChangeFenceBufferedEvents", "disposalDuringRead"):
            self.assertIn(f"@Test fun {case}()", self.fixtures)
        self.assertNotRegex(self.fixtures, r"@Ignore|\.reduce\(|fun (?:decode|readFrames)\(")


if __name__ == "__main__":
    unittest.main()
