package io.github.hermesandroid

import java.security.MessageDigest
import java.util.UUID

/** V1 wire bodies only. Supply a smaller service limit when known. Encoding fails before dispatch. */
internal class NativeAttachmentCodec(maxUploadBytes: Long = DEFAULT_MAX_ATTACHMENT_BYTES + 8192L) {
    init {
        require(maxUploadBytes > 8192L)
    }

    private val fileLimit = minOf(DEFAULT_MAX_ATTACHMENT_BYTES, maxUploadBytes - 8192L)
    private val preflightLimit = minOf(65_536L, maxUploadBytes)

    interface Request<T> {
        val contentType: String
        val contentLength: Int
        fun body(): ByteArray

        /** Only pass a complete, bounded response. A missing response is not a denial. */
        fun decode(httpStatus: Int, response: ByteArray?): T
    }

    private class Encoded<T>(
        override val contentType: String,
        private val bytes: ByteArray,
        private val interpret: (Int, Map<String, Any>?) -> T,
    ) : Request<T> {
        override val contentLength: Int get() = bytes.size
        override fun body(): ByteArray = bytes.copyOf()
        override fun decode(httpStatus: Int, response: ByteArray?): T = interpret(httpStatus, parseReply(response))
    }

    fun preflight(operation: AttachmentOperation, attachments: List<AttachmentEnvelope>): Request<AttachmentCapabilityResult> {
        val count = attachments.size
        require(count in 1..20)
        val snapshot = List(count) { attachments[it] }
        val scope = scope(operation)
        val rows = snapshot.map { envelope(operation, it) }
        require(snapshot.map { it.identity.attachmentId }.distinct().size == count)
        val fields = scope + ("attachments" to rows)
        val body = json(fields).encodeToByteArray()
        require(body.size.toLong() <= preflightLimit)
        return Encoded<AttachmentCapabilityResult>("application/json", body) { http, reply ->
            when {
                http == 200 && reply == fields + ("status" to "supported") ->
                    AttachmentCapabilityResult.Supported(operation, snapshot)
                rejected(http, reply) -> AttachmentCapabilityResult.Rejected(operation, snapshot)
                unsupported(http, reply) -> AttachmentCapabilityResult.Unsupported(operation, snapshot)
                // The adapter records PREFLIGHT_UNCERTAIN on exception. Rejected would lose that distinction.
                else -> throw IllegalStateException("Unverified attachment preflight")
            }
        }
    }

    fun upload(operation: AttachmentOperation, prepared: PreparedAttachment): Request<AttachmentUploadResult> {
        require(prepared.envelope.identity.size in 0L..fileLimit)
        return multipart(operation, prepared.envelope, prepared.bytes())
    }

    /** Checked framing core, also usable without an Android Uri in plain JVM fixtures. */
    internal fun multipart(
        operation: AttachmentOperation,
        attachment: AttachmentEnvelope,
        bytes: ByteArray,
        nextBoundary: () -> String = { UUID.randomUUID().toString() },
    ): Request<AttachmentUploadResult> {
        val scope = scope(operation)
        val row = envelope(operation, attachment)
        val identity = attachment.identity
        require(bytes.size.toLong() == identity.size)
        val parts = listOf(
            part("session_id", operation.sessionId),
            part("operation_token", operation.operationToken),
            part("envelope", json(row)),
        )
        val fileHeader = "\r\nContent-Disposition: form-data; name=\"file\"; filename=\"attachment\"\r\n" +
            "Content-Type: application/octet-stream\r\n\r\n"
        repeat(4) {
            val boundary = nextBoundary()
            require(boundary.length in 16..70 && BOUNDARY.matches(boundary))
            val marker = "--$boundary"
            if (parts.any { marker in it } || marker in fileHeader) return@repeat
            val prefix = (parts.joinToString("") { marker + it } + marker + fileHeader).encodeToByteArray()
            val suffix = "\r\n$marker--\r\n".encodeToByteArray()
            val overhead = prefix.size + suffix.size
            require(overhead <= 8192 && bytes.size.toLong() + overhead <= fileLimit + 8192L)
            val body = ByteArray(bytes.size + overhead)
            prefix.copyInto(body)
            bytes.copyInto(body, prefix.size)
            suffix.copyInto(body, prefix.size + bytes.size)
            // Check the owned file span, not an array the caller can still mutate. CRLF separates spans.
            if (containsMarker(body, prefix.size, bytes.size, marker.encodeToByteArray())) return@repeat
            val digest = MessageDigest.getInstance("SHA-256")
            digest.update(body, prefix.size, bytes.size)
            require(digest.digest().toHexString() == identity.sha256)
            val expected = scope + mapOf(
                "status" to "confirmed", "envelope" to row,
                "confirmed_size" to identity.size, "confirmed_sha256" to identity.sha256,
            )
            return Encoded<AttachmentUploadResult>("multipart/form-data; boundary=$boundary", body) { http, reply ->
                val reference = reply?.get("remote_reference") as? String
                when {
                    http == 200 && reference != null && REFERENCE.matches(reference) &&
                        reply == expected + ("remote_reference" to reference) -> AttachmentUploadResult.Confirmed(
                        AttachmentUploadReceipt(operation, identity, reference, identity.size, identity.sha256),
                    )
                    rejected(http, reply) -> AttachmentUploadResult.Rejected()
                    unsupported(http, reply) -> AttachmentUploadResult.Rejected(AttachmentFailureCode.CAPABILITY_UNSUPPORTED)
                    http == 200 -> AttachmentUploadResult.Uncertain(AttachmentFailureCode.UPLOAD_RECEIPT_INVALID)
                    else -> AttachmentUploadResult.Uncertain()
                }
            }
        }
        throw IllegalArgumentException("No safe multipart boundary")
    }

    private fun envelope(operation: AttachmentOperation, item: AttachmentEnvelope): Map<String, Any> {
        require(item.operation == operation && item.identity.operation == operation)
        require(item.schemaVersion == 1 && item.identity.size in 0L..fileLimit)
        require(item.identity.attachmentId == item.identity.sha256 && HASH.matches(item.identity.sha256))
        printable(item.filename, 255)
        require(item.filename != "." && item.filename != ".." && item.filename.none { it in "/\\:" })
        printable(item.mime, 255)
        return linkedMapOf(
            "schema_version" to item.schemaVersion.toLong(), "attachment_id" to item.identity.attachmentId,
            "session_id" to operation.sessionId, "operation_token" to operation.operationToken,
            "filename" to item.filename, "mime" to item.mime,
            "size" to item.identity.size, "sha256" to item.identity.sha256,
        )
    }

    companion object {
        const val MAX_RESPONSE_BYTES = 131_072
        private val SESSION = Regex("[A-Za-z0-9_-]{1,120}")
        private val HASH = Regex("[0-9a-f]{64}")
        private val REFERENCE = Regex("a1-[0-9a-f]{64}")
        private val BOUNDARY = Regex("[A-Za-z0-9_-]{16,70}")

        private fun scope(operation: AttachmentOperation): Map<String, Any> {
            require(operation.sessionId.length in 1..120 && SESSION.matches(operation.sessionId))
            printable(operation.operationToken, 256)
            return linkedMapOf("session_id" to operation.sessionId, "operation_token" to operation.operationToken)
        }

        // Python isprintable excludes Unicode Other and Separator categories except ordinary space.
        private fun printable(text: String, limit: Int) {
            require(text.length in 1..limit && text.first() != ' ' && text.last() != ' ')
            require(Charsets.UTF_8.newEncoder().canEncode(text) && text.encodeToByteArray().size <= limit)
            var index = 0
            while (index < text.length) {
                val point = text.codePointAt(index)
                if (point != 32) {
                    when (Character.getType(point).toByte()) {
                        Character.CONTROL, Character.FORMAT, Character.PRIVATE_USE, Character.SURROGATE,
                        Character.UNASSIGNED, Character.LINE_SEPARATOR, Character.PARAGRAPH_SEPARATOR,
                        Character.SPACE_SEPARATOR -> throw IllegalArgumentException("Non-printable attachment field")
                    }
                }
                index += Character.charCount(point)
            }
        }

        // Only validated printable strings, fixed keys, integer fields and ordered lists reach this writer.
        private fun json(value: Any): String = when (value) {
            is String -> "\"" + value.replace("\\", "\\\\").replace("\"", "\\\"") + "\""
            is Long -> value.toString()
            is List<*> -> value.joinToString(",", "[", "]") { json(requireNotNull(it)) }
            is Map<*, *> -> value.entries.joinToString(",", "{", "}") {
                json(it.key as String) + ":" + json(requireNotNull(it.value))
            }
            else -> error("Invalid attachment field")
        }

        private fun part(name: String, value: String): String {
            val framed = "\r\nContent-Disposition: form-data; name=\"$name\"\r\n\r\n$value\r\n"
            require(framed.encodeToByteArray().size <= 6144)
            return framed
        }

        private fun containsMarker(body: ByteArray, start: Int, size: Int, marker: ByteArray): Boolean {
            for (offset in start..(start + size - marker.size)) {
                if (body[offset] != marker[0]) continue
                var matched = 1
                while (matched < marker.size && body[offset + matched] == marker[matched]) matched++
                if (matched == marker.size) return true
            }
            return false
        }

        private fun rejected(http: Int, reply: Map<String, Any>?): Boolean =
            http in setOf(400, 403, 404, 409, 413) && reply == mapOf("status" to "rejected")

        private fun unsupported(http: Int, reply: Map<String, Any>?): Boolean =
            http == 503 && reply == mapOf("status" to "unsupported")

        private fun parseReply(bytes: ByteArray?): Map<String, Any>? {
            if (bytes == null || bytes.size !in 1..MAX_RESPONSE_BYTES) return null
            return try {
                ReplyReader(bytes.decodeToString(throwOnInvalidSequence = true)).parse()
            } catch (_: Exception) {
                null
            }
        }
    }

    /** Closed JSON subset: root, optional envelope or envelope list, strings and nonnegative Longs. */
    private class ReplyReader(private val text: String) {
        private var pos = 0

        fun parse(): Map<String, Any> {
            val root = fields(root = true)
            space()
            require(pos == text.length)
            return root
        }

        private fun fields(root: Boolean): Map<String, Any> {
            require(take('{'))
            val result = mutableMapOf<String, Any>()
            do {
                require(result.size < 8)
                val key = string()
                require(key !in result && take(':'))
                space()
                result[key] = when {
                    root && key == "attachments" -> rows()
                    root && key == "envelope" -> fields(root = false)
                    text[pos] == '"' -> string()
                    else -> integer()
                }
            } while (take(','))
            require(take('}'))
            return result
        }

        private fun rows(): List<Map<String, Any>> {
            require(take('['))
            val rows = mutableListOf<Map<String, Any>>()
            do {
                require(rows.size < 20)
                rows.add(fields(root = false))
            } while (take(','))
            require(take(']'))
            return rows
        }

        private fun integer(): Long {
            val start = pos
            require(text[pos] in '0'..'9')
            while (pos < text.length && text[pos] in '0'..'9') pos++
            require(pos - start <= 19 && (pos - start == 1 || text[start] != '0'))
            return text.substring(start, pos).toLong()
        }

        private fun string(): String {
            require(take('"'))
            val result = StringBuilder()
            while (true) {
                val c = text[pos++]
                require(c >= ' ')
                if (c == '"') break
                if (c != '\\') {
                    result.append(c)
                    continue
                }
                result.append(when (val escape = text[pos++]) {
                    '"', '\\', '/' -> escape
                    'b' -> '\b'
                    'f' -> '\u000c'
                    'n' -> '\n'
                    'r' -> '\r'
                    't' -> '\t'
                    'u' -> {
                        val hex = text.substring(pos, pos + 4)
                        require(hex.all { it in "0123456789abcdefABCDEF" })
                        pos += 4
                        hex.toInt(16).toChar()
                    }
                    else -> error("Invalid JSON escape")
                })
            }
            return result.toString().also { require(Charsets.UTF_8.newEncoder().canEncode(it)) }
        }

        private fun space() {
            while (pos < text.length && text[pos] in " \t\r\n") pos++
        }

        private fun take(char: Char): Boolean {
            space()
            if (text.getOrNull(pos) != char) return false
            pos++
            return true
        }
    }
}
