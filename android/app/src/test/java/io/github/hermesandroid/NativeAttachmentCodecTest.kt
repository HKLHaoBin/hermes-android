package io.github.hermesandroid

import java.security.MessageDigest
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeAttachmentCodecTest {
    private val codec = NativeAttachmentCodec()
    private val operation = AttachmentOperation("sid-1", "op_1")
    private val boundary = "fixture-boundary_1"
    private val empty = byteArrayOf()
    private val first = item(empty)
    private val second = item(byteArrayOf(1))
    private val reference = "a1-" + "a".repeat(64)
    private val scope = "\"session_id\":\"sid-1\",\"operation_token\":\"op_1\""

    private fun item(bytes: ByteArray, op: AttachmentOperation = operation): AttachmentEnvelope {
        val hash = MessageDigest.getInstance("SHA-256").digest(bytes).toHexString()
        return AttachmentEnvelope(op, AttachmentIdentity(op, hash, hash, bytes.size.toLong()), "file.bin", "test/bin")
    }

    private fun row(item: AttachmentEnvelope): String {
        val hash = item.identity.sha256
        return """{"schema_version":1,"attachment_id":"$hash",$scope,"filename":"file.bin","mime":"test/bin","size":${item.identity.size},"sha256":"$hash"}"""
    }

    private fun confirmed(): String =
        """{"status":"confirmed",$scope,"envelope":${row(first)},"confirmed_size":0,"confirmed_sha256":"${first.identity.sha256}","remote_reference":"$reference"}"""

    @Test fun canonicalPreflightBindsAnOrderedSnapshot() {
        val source = mutableListOf(first, second)
        val request = codec.preflight(operation, source)
        val fields = """$scope,"attachments":[${row(first)},${row(second)}]"""
        val expected = "{$fields}".encodeToByteArray()
        source.reverse()
        request.body().fill(0)
        assertEquals("application/json", request.contentType)
        assertEquals(expected.size, request.contentLength)
        assertArrayEquals(expected, request.body())
        val reply = """{$fields,"status":"supported"}"""
        val supported = request.decode(200, reply.encodeToByteArray()) as AttachmentCapabilityResult.Supported
        assertEquals(operation, supported.operation)
        assertEquals(listOf(first, second), supported.attachments)
        for (bad in listOf(
            reply.replace("${row(first)},${row(second)}", "${row(second)},${row(first)}"),
            reply.replace(row(second), row(first)), reply.replace(",${row(second)}", ""),
            reply.replaceFirst("sid-1", "sid-2"), reply.replaceFirst("op_1", "op_2"),
            reply.replace(row(second), row(second).replace("op_1", "op_2")),
            reply.replace("file.bin", "wrong.bin"), reply.replace("test/bin", "text/plain"),
            reply.replace("\"size\":1", "\"size\":true"), reply.replace("\"schema_version\":1", "\"schema_version\":2"),
            reply.replaceFirst("{", """{"st\u0061tus":"supported","""),
            reply.replaceFirst("\"size\":0", """"size":0,"size":0"""),
        )) assertThrows(IllegalStateException::class.java) { request.decode(200, bad.encodeToByteArray()) }
    }

    @Test fun printableUtf8AndEscapedEchoAreExact() {
        val op = AttachmentOperation("s".repeat(120), "é".repeat(128))
        val file = item(empty, op).copy(filename = "头\"🙂.bin", mime = "x\\y")
        val request = codec.preflight(op, listOf(file))
        val body = request.body().decodeToString()
        assertTrue(body.contains("""头\"🙂.bin"""))
        assertTrue(body.contains("""x\\y"""))
        val echoed = body.dropLast(1).replace("🙂", """\ud83d\ude42""") + ""","status":"supported"}"""
        assertTrue(request.decode(200, echoed.encodeToByteArray()) is AttachmentCapabilityResult.Supported)
        assertThrows(IllegalStateException::class.java) {
            request.decode(200, echoed.replace("""\ude42""", "").encodeToByteArray())
        }
    }

    @Test fun rejectInvalidScopeMetadataAndBudgetsBeforeDispatch() {
        val twenty = List(20) { item(byteArrayOf(it.toByte())) }
        codec.preflight(operation, twenty)
        codec.preflight(operation, listOf(first.copy(filename = "a".repeat(255), mime = "b".repeat(255))))
        for (rows in listOf(emptyList(), twenty + first, listOf(first, first.copy(filename = "alias")),
            listOf(item(empty, operation.copy(sessionId = "other"))))) {
            assertThrows(IllegalArgumentException::class.java) { codec.preflight(operation, rows) }
        }
        for (name in listOf(".", "..", "a:b", "a/b", "a\\b", " a", "a ", "a\n", "a\u200b", "a\ud800", "é".repeat(128))) {
            assertThrows(IllegalArgumentException::class.java) { codec.preflight(operation, listOf(first.copy(filename = name))) }
        }
        for (op in listOf(operation.copy(sessionId = "s".repeat(121)), operation.copy(sessionId = "a.b"),
            operation.copy(operationToken = "é".repeat(129)), operation.copy(operationToken = "x\u00a0y"))) {
            assertThrows(IllegalArgumentException::class.java) { codec.preflight(op, listOf(item(empty, op))) }
        }
        assertThrows(IllegalArgumentException::class.java) { codec.preflight(operation, listOf(first.copy(mime = "a".repeat(256)))) }
        val limited = NativeAttachmentCodec(8193L)
        limited.multipart(operation, second, byteArrayOf(1))
        assertThrows(IllegalArgumentException::class.java) { limited.preflight(operation, listOf(item(byteArrayOf(1, 2)))) }
        assertThrows(IllegalArgumentException::class.java) {
            limited.preflight(operation, twenty.map { it.copy(filename = "a".repeat(255)) })
        }
        val largest = first.copy(identity = first.identity.copy(size = DEFAULT_MAX_ATTACHMENT_BYTES))
        codec.preflight(operation, listOf(largest))
        assertThrows(IllegalArgumentException::class.java) {
            codec.preflight(operation, listOf(largest.copy(identity = largest.identity.copy(size = DEFAULT_MAX_ATTACHMENT_BYTES + 1))))
        }
    }

    @Test fun exactFourPartBodyPreservesEmptyAndBinaryBytes() {
        for (bytes in listOf(empty, byteArrayOf(0, -1, -128, 13, 10))) {
            val file = item(bytes)
            val request = codec.multipart(operation, file, bytes) { boundary }
            val start = "--$boundary\r\nContent-Disposition: form-data; name="
            val prefix = "${start}\"session_id\"\r\n\r\nsid-1\r\n" +
                "${start}\"operation_token\"\r\n\r\nop_1\r\n" +
                "${start}\"envelope\"\r\n\r\n${row(file)}\r\n" +
                "${start}\"file\"; filename=\"attachment\"\r\nContent-Type: application/octet-stream\r\n\r\n"
            val expected = prefix.encodeToByteArray() + bytes + "\r\n--$boundary--\r\n".encodeToByteArray()
            bytes.fill(42)
            request.body().fill(0)
            assertEquals("multipart/form-data; boundary=$boundary", request.contentType)
            assertEquals(expected.size, request.contentLength)
            assertArrayEquals(expected, request.body())
        }
    }

    @Test fun collisionsAndChangedPreparedBytesCannotSlipThrough() {
        val bytes = "x--${boundary}y".encodeToByteArray()
        val file = item(bytes)
        val choices = listOf(boundary, "b".repeat(70)).iterator()
        val request = codec.multipart(operation, file, bytes) { choices.next() }
        assertTrue(request.contentType.endsWith("b".repeat(70)))
        assertThrows(IllegalArgumentException::class.java) { codec.multipart(operation, file, bytes) { boundary } }
        val metadata = first.copy(filename = "x--$boundary")
        assertThrows(IllegalArgumentException::class.java) { codec.multipart(operation, metadata, empty) { boundary } }
        for (bad in listOf("a".repeat(15), "b".repeat(71), "c".repeat(16) + "\r")) {
            assertThrows(IllegalArgumentException::class.java) { codec.multipart(operation, first, empty) { bad } }
        }
        assertThrows(IllegalArgumentException::class.java) { codec.multipart(operation, second, empty) }
        assertThrows(IllegalArgumentException::class.java) { codec.multipart(operation, second, byteArrayOf(2)) }
        assertThrows(IllegalArgumentException::class.java) { codec.multipart(operation.copy(operationToken = "other"), first, empty) }
    }

    @Test fun onlyExactConfirmedReceiptMatches() {
        val request = codec.multipart(operation, first, empty)
        val valid = confirmed()
        val result = request.decode(200, valid.encodeToByteArray()) as AttachmentUploadResult.Confirmed
        assertEquals(AttachmentUploadReceipt(operation, first.identity, reference, 0L, first.identity.sha256), result.receipt)
        for (bad in listOf(
            valid.replaceFirst("sid-1", "other"), valid.replaceFirst("op_1", "other"),
            valid.replace(row(first), row(second)), valid.replace("file.bin", "other"),
            valid.replaceFirst(first.identity.sha256, second.identity.sha256),
            valid.replace("\"confirmed_size\":0", "\"confirmed_size\":1"),
            valid.replace("\"confirmed_sha256\":\"${first.identity.sha256}", "\"confirmed_sha256\":\"${second.identity.sha256}"),
            valid.replace(reference, reference.uppercase()), valid.replace(reference, reference.dropLast(1)),
            valid.replace(reference, "/tmp/file"), valid.substringBefore(",\"remote_reference\"") + "}",
            valid.replaceFirst("{", """{"status":"confirmed","""),
            valid.replaceFirst("\"size\":0", """"size":0,"s\u0069ze":0"""),
            valid.replaceFirst("{", """{"extra":0,"""), valid.replace("\"mime\"", "\"unknown\""),
            valid.replace("file.bin", """\ud800"""), valid.replace("file.bin", """\uZZZZ"""),
            valid.dropLast(1), "$valid{}", "[".repeat(500), """{"status":"confirmed"}""",
        ) + listOf("00", "-0", "0.0", "0e0", "\"0\"", "null", "false", "9223372036854775808").map {
            valid.replace("\"confirmed_size\":0", "\"confirmed_size\":$it")
        }) {
            val failure = request.decode(200, bad.encodeToByteArray()) as AttachmentUploadResult.Uncertain
            assertEquals(AttachmentFailureCode.UPLOAD_RECEIPT_INVALID, failure.code)
        }
    }

    @Test fun exactDenialsOnlyAndNoGuessingAfterDispatch() {
        val preflight = codec.preflight(operation, listOf(first))
        val upload = codec.multipart(operation, first, empty)
        val rejected = """{"status":"rejected"}""".encodeToByteArray()
        val unsupported = """{"status":"unsupported"}""".encodeToByteArray()
        for (status in listOf(400, 403, 404, 409, 413)) {
            assertTrue(preflight.decode(status, rejected) is AttachmentCapabilityResult.Rejected)
            assertTrue(upload.decode(status, rejected) is AttachmentUploadResult.Rejected)
        }
        assertTrue(preflight.decode(503, unsupported) is AttachmentCapabilityResult.Unsupported)
        val denial = upload.decode(503, unsupported) as AttachmentUploadResult.Rejected
        assertEquals(AttachmentFailureCode.CAPABILITY_UNSUPPORTED, denial.code)
        val padded = confirmed().padEnd(NativeAttachmentCodec.MAX_RESPONSE_BYTES).encodeToByteArray()
        assertTrue(upload.decode(200, padded) is AttachmentUploadResult.Confirmed)
        for ((status, body) in listOf(
            500 to """{"status":"uncertain"}""".encodeToByteArray(), 503 to rejected, 400 to unsupported,
            200 to rejected, 401 to rejected, 403 to """{"error":"denied"}""".encodeToByteArray(),
            409 to """{"status":"rejected","error":"extra"}""".encodeToByteArray(),
            409 to """{"status":"rejected","st\u0061tus":"rejected"}""".encodeToByteArray(),
            201 to confirmed().encodeToByteArray(), 200 to null, 200 to empty, 200 to byteArrayOf(-1),
            200 to (padded + byteArrayOf(32)), 200 to """{"ok":true}""".encodeToByteArray(),
        )) {
            assertThrows(IllegalStateException::class.java) { preflight.decode(status, body) }
            assertTrue(upload.decode(status, body) is AttachmentUploadResult.Uncertain)
        }
    }
}
