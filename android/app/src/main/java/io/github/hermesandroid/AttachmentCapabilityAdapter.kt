package io.github.hermesandroid

import android.content.ContentResolver
import android.content.ContentResolver.SCHEME_CONTENT
import android.database.Cursor
import android.net.Uri
import android.provider.OpenableColumns
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.FilterInputStream
import java.io.IOException
import java.io.InputStream
import java.security.MessageDigest
import java.util.Collections
import java.util.UUID

const val ATTACHMENT_CONTRACT_SCHEMA_VERSION: Int = 1
const val DEFAULT_MAX_ATTACHMENT_BYTES: Long = 20_000_000L

private val ATTACHMENT_SHA256_PATTERN = Regex("[0-9a-f]{64}")

/** The exact operation identity carried by every attachment and turn. */
data class AttachmentOperation(
    val sessionId: String,
    val operationToken: String,
) {
    init {
        require(sessionId.isNotBlank()) { "sessionId must not be blank" }
        require(operationToken.isNotBlank()) { "operationToken must not be blank" }
    }
}

/** Stable attachment identity; attachment_id is the lowercase SHA-256 digest. */
data class AttachmentIdentity(
    val operation: AttachmentOperation,
    val attachmentId: String,
    val sha256: String,
    val size: Long,
) {
    init {
        require(ATTACHMENT_SHA256_PATTERN.matches(attachmentId)) {
            "attachmentId must be lowercase SHA-256"
        }
        require(attachmentId == sha256) { "attachmentId and sha256 must match" }
        require(size >= 0L) { "attachment size must not be negative" }
    }

    val key: AttachmentIdentityKey
        get() = AttachmentIdentityKey(
            sessionId = operation.sessionId,
            operationToken = operation.operationToken,
            attachmentId = attachmentId,
        )
}

/** Explicit duplicate-detection key. Size and display metadata are not identity. */
data class AttachmentIdentityKey(
    val sessionId: String,
    val operationToken: String,
    val attachmentId: String,
)

data class AttachmentMetadata(
    val filename: String,
    val mime: String,
    val declaredSize: Long? = null,
) {
    init {
        require(filename.isNotBlank()) { "filename must not be blank" }
        require(mime.isNotBlank()) { "mime must not be blank" }
        require(declaredSize == null || declaredSize >= 0L) {
            "declared attachment size must not be negative"
        }
    }
}

/** Metadata returned by a content URI provider before bytes are read. */
data class ContentUriMetadata(
    val filename: String,
    val mime: String,
    val declaredSize: Long? = null,
) {
    init {
        AttachmentMetadata(filename, mime, declaredSize)
    }

    fun asAttachmentMetadata(): AttachmentMetadata =
        AttachmentMetadata(filename, mime, declaredSize)
}

/** The canonical metadata envelope sent across the later typed composer port. */
data class AttachmentEnvelope(
    val operation: AttachmentOperation,
    val identity: AttachmentIdentity,
    val filename: String,
    val mime: String,
    val schemaVersion: Int = ATTACHMENT_CONTRACT_SCHEMA_VERSION,
) {
    init {
        require(identity.operation == operation) { "attachment operation identity mismatch" }
        require(schemaVersion == ATTACHMENT_CONTRACT_SCHEMA_VERSION) {
            "unsupported attachment schema version"
        }
        require(filename.isNotBlank()) { "filename must not be blank" }
        require(mime.isNotBlank()) { "mime must not be blank" }
    }

    fun toJson(): JSONObject = JSONObject().apply {
        put("schema_version", schemaVersion)
        put("attachment_id", identity.attachmentId)
        put("session_id", operation.sessionId)
        put("operation_token", operation.operationToken)
        put("filename", filename)
        put("mime", mime)
        put("size", identity.size)
        put("sha256", identity.sha256)
    }
}

/** Prepared immutable bytes. No file path or URI is used as the byte identity. */
class PreparedAttachment internal constructor(
    val envelope: AttachmentEnvelope,
    val sourceUri: Uri,
    private val payload: ByteArray,
) {
    init {
        require(sourceUri.scheme == SCHEME_CONTENT && !sourceUri.authority.isNullOrBlank()) {
            "prepared attachment must retain a content URI"
        }
        require(payload.size.toLong() == envelope.identity.size) {
            "prepared byte size does not match attachment identity"
        }
        require(sha256Hex(payload) == envelope.identity.sha256) {
            "prepared bytes do not match attachment identity"
        }
    }

    fun bytes(): ByteArray = payload.copyOf()

    fun openStream(): InputStream = ByteArrayInputStream(payload.copyOf())
}

class AttachmentSourceException(
    val code: AttachmentFailureCode,
    cause: Throwable? = null,
) : IOException(code.value, cause)

/** The only source surface used by the byte-verifying content URI adapter. */
interface ContentUriReader {
    fun metadata(uri: Uri): ContentUriMetadata

    fun open(uri: Uri): InputStream
}

/** Android ContentResolver implementation; it never converts a URI to a path. */
class AndroidContentUriReader(
    private val resolver: ContentResolver,
) : ContentUriReader {
    override fun metadata(uri: Uri): ContentUriMetadata {
        val projection = arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE)
        val cursor: Cursor = resolver.query(uri, projection, null, null, null)
            ?: throw AttachmentSourceException(AttachmentFailureCode.URI_METADATA_UNAVAILABLE)
        try {
            if (!cursor.moveToFirst()) {
                throw AttachmentSourceException(AttachmentFailureCode.URI_METADATA_UNAVAILABLE)
            }
            val nameIndex = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
            val sizeIndex = cursor.getColumnIndex(OpenableColumns.SIZE)
            val filename = if (nameIndex >= 0 && !cursor.isNull(nameIndex)) {
                cursor.getString(nameIndex)
            } else {
                null
            }
            if (filename.isNullOrBlank()) {
                throw AttachmentSourceException(AttachmentFailureCode.URI_METADATA_UNAVAILABLE)
            }
            val declaredSize = if (sizeIndex >= 0 && !cursor.isNull(sizeIndex)) {
                cursor.getLong(sizeIndex).takeIf { it >= 0L }
            } else {
                null
            }
            return ContentUriMetadata(
                filename = filename,
                mime = resolver.getType(uri)?.takeIf { it.isNotBlank() }
                    ?: "application/octet-stream",
                declaredSize = declaredSize,
            )
        } finally {
            cursor.close()
        }
    }

    override fun open(uri: Uri): InputStream {
        val descriptor = resolver.openAssetFileDescriptor(uri, "r")
            ?: throw AttachmentSourceException(AttachmentFailureCode.URI_BYTES_UNAVAILABLE)
        val input = try {
            descriptor.createInputStream()
        } catch (error: IOException) {
            descriptor.close()
            throw error
        } catch (error: RuntimeException) {
            descriptor.close()
            throw error
        }
        return object : FilterInputStream(input) {
            override fun close() {
                try {
                    super.close()
                } finally {
                    descriptor.close()
                }
            }
        }
    }
}

/**
 * Reads a granted content URI once and derives the canonical size/hash from the
 * bytes actually read. A provider's metadata is advisory except for a declared
 * non-negative size, which must agree with the byte stream.
 */
class ContentUriAttachmentSource(
    private val reader: ContentUriReader,
    private val maxBytes: Long = DEFAULT_MAX_ATTACHMENT_BYTES,
) {
    init {
        require(maxBytes > 0L) { "maxBytes must be positive" }
    }

    fun prepare(operation: AttachmentOperation, uri: Uri): AttachmentPreparationResult {
        if (uri.scheme != SCHEME_CONTENT || uri.authority.isNullOrBlank()) {
            return AttachmentPreparationResult.Unsupported(
                operation = operation,
                code = AttachmentFailureCode.UNSUPPORTED_URI,
            )
        }
        return try {
            val metadata = reader.metadata(uri)
            if (metadata.declaredSize != null && metadata.declaredSize > maxBytes) {
                throw AttachmentSourceException(AttachmentFailureCode.ATTACHMENT_TOO_LARGE)
            }
            val bytes = readBytes(reader.open(uri), metadata.declaredSize)
            val digest = sha256Hex(bytes)
            val identity = AttachmentIdentity(
                operation = operation,
                attachmentId = digest,
                sha256 = digest,
                size = bytes.size.toLong(),
            )
            val envelope = AttachmentEnvelope(
                operation = operation,
                identity = identity,
                filename = metadata.filename,
                mime = metadata.mime,
            )
            AttachmentPreparationResult.Ready(
                operation = operation,
                attachment = PreparedAttachment(envelope, uri, bytes),
            )
        } catch (error: AttachmentSourceException) {
            AttachmentPreparationResult.Rejected(operation, error.code)
        } catch (_: SecurityException) {
            AttachmentPreparationResult.Rejected(
                operation,
                AttachmentFailureCode.URI_READ_REJECTED,
            )
        } catch (_: IOException) {
            AttachmentPreparationResult.Rejected(
                operation,
                AttachmentFailureCode.URI_BYTES_UNAVAILABLE,
            )
        } catch (_: RuntimeException) {
            // Provider failures are local rejection, never a fabricated success.
            AttachmentPreparationResult.Rejected(
                operation,
                AttachmentFailureCode.URI_METADATA_UNAVAILABLE,
            )
        }
    }

    private fun readBytes(input: InputStream, declaredSize: Long?): ByteArray {
        val output = ByteArrayOutputStream()
        var total = 0L
        input.use { stream ->
            val buffer = ByteArray(16 * 1024)
            while (true) {
                val read = stream.read(buffer)
                if (read < 0) break
                if (read == 0) continue
                total += read.toLong()
                if (total > maxBytes) {
                    throw AttachmentSourceException(AttachmentFailureCode.ATTACHMENT_TOO_LARGE)
                }
                output.write(buffer, 0, read)
            }
        }
        if (declaredSize != null && declaredSize != total) {
            throw AttachmentSourceException(AttachmentFailureCode.SIZE_MISMATCH)
        }
        return output.toByteArray()
    }
}

sealed interface AttachmentPreparationResult {
    val operation: AttachmentOperation

    class Ready(
        override val operation: AttachmentOperation,
        val attachment: PreparedAttachment,
    ) : AttachmentPreparationResult

    class Unsupported(
        override val operation: AttachmentOperation,
        val code: AttachmentFailureCode,
    ) : AttachmentPreparationResult

    class Rejected(
        override val operation: AttachmentOperation,
        val code: AttachmentFailureCode,
    ) : AttachmentPreparationResult
}

data class AttachmentDraft(
    val operation: AttachmentOperation,
    val text: String,
    val attachments: List<AttachmentEnvelope>,
) {
    init {
        validateEnvelopeSet(operation, attachments, allowEmpty = true)
    }
}

/** Complete attachment input for the single send boundary. */
data class AttachmentSendRequest(
    val draft: AttachmentDraft,
    prepared: List<PreparedAttachment>,
) {
    val prepared: List<PreparedAttachment> = Collections.unmodifiableList(prepared.toList())

    init {
        require(draft.attachments.isNotEmpty()) { "attachment send requires attachments" }
        require(this.prepared.size == draft.attachments.size) {
            "attachment send prepared count mismatch"
        }
        require(this.prepared.map { it.envelope } == draft.attachments) {
            "attachment send prepared envelope mismatch"
        }
    }
}

enum class AttachmentFailureCode(val value: String) {
    INVALID_REQUEST("invalid_request"),
    UNSUPPORTED_URI("unsupported_uri"),
    URI_METADATA_UNAVAILABLE("uri_metadata_unavailable"),
    URI_BYTES_UNAVAILABLE("uri_bytes_unavailable"),
    URI_READ_REJECTED("uri_read_rejected"),
    ATTACHMENT_TOO_LARGE("attachment_too_large"),
    SIZE_MISMATCH("size_mismatch"),
    DUPLICATE_IDENTITY("duplicate_identity"),
    CAPABILITY_UNSUPPORTED("capability_unsupported"),
    CAPABILITY_REJECTED("capability_rejected"),
    PREFLIGHT_UNCERTAIN("preflight_uncertain"),
    UPLOAD_REJECTED("upload_rejected"),
    UPLOAD_UNCERTAIN("upload_uncertain"),
    UPLOAD_RECEIPT_INVALID("upload_receipt_invalid"),
    TURN_REJECTED("turn_rejected"),
    TURN_UNCERTAIN("turn_uncertain"),
    TURN_REFERENCE_INVALID("turn_reference_invalid"),
    DRAFT_SAVE_FAILED("draft_save_failed"),
    DRAFT_CLEAR_UNCONFIRMED("draft_clear_unconfirmed"),
    DELIVERY_STATE_UNAVAILABLE("delivery_state_unavailable"),
    DELIVERY_STATE_UNPERSISTED("delivery_state_unpersisted"),
    DELIVERY_IN_FLIGHT("delivery_in_flight"),
}

sealed interface AttachmentCapabilityResult {
    val operation: AttachmentOperation
    val attachments: List<AttachmentEnvelope>

    class Supported(
        override val operation: AttachmentOperation,
        attachments: List<AttachmentEnvelope>,
    ) : AttachmentCapabilityResult {
        override val attachments: List<AttachmentEnvelope> =
            Collections.unmodifiableList(attachments.toList())

        init {
            validateEnvelopeSet(operation, this.attachments, allowEmpty = false)
        }
    }

    class Unsupported(
        override val operation: AttachmentOperation,
        attachments: List<AttachmentEnvelope>,
        val code: AttachmentFailureCode = AttachmentFailureCode.CAPABILITY_UNSUPPORTED,
    ) : AttachmentCapabilityResult {
        override val attachments: List<AttachmentEnvelope> =
            Collections.unmodifiableList(attachments.toList())

        init {
            validateEnvelopeSet(operation, this.attachments, allowEmpty = false)
        }
    }

    class Rejected(
        override val operation: AttachmentOperation,
        attachments: List<AttachmentEnvelope>,
        val code: AttachmentFailureCode = AttachmentFailureCode.CAPABILITY_REJECTED,
    ) : AttachmentCapabilityResult {
        override val attachments: List<AttachmentEnvelope> =
            Collections.unmodifiableList(attachments.toList())

        init {
            validateEnvelopeSet(operation, this.attachments, allowEmpty = false)
        }
    }
}

data class AttachmentUploadReceipt(
    val operation: AttachmentOperation,
    val identity: AttachmentIdentity,
    val remoteReference: String,
    val confirmedSize: Long,
    val confirmedSha256: String,
) {
    init {
        require(identity.operation == operation) { "upload receipt operation mismatch" }
        require(remoteReference.isNotBlank()) { "upload receipt reference is required" }
        require(confirmedSize == identity.size) { "upload receipt size mismatch" }
        require(confirmedSha256 == identity.sha256) { "upload receipt hash mismatch" }
        require(ATTACHMENT_SHA256_PATTERN.matches(confirmedSha256)) {
            "upload receipt hash must be lowercase SHA-256"
        }
    }
}

sealed interface AttachmentUploadResult {
    class Confirmed(val receipt: AttachmentUploadReceipt) : AttachmentUploadResult

    class Rejected(
        val code: AttachmentFailureCode = AttachmentFailureCode.UPLOAD_REJECTED,
    ) : AttachmentUploadResult

    class Uncertain(
        val code: AttachmentFailureCode = AttachmentFailureCode.UPLOAD_UNCERTAIN,
    ) : AttachmentUploadResult
}

class AttachmentTurnRequest(
    val operation: AttachmentOperation,
    val text: String,
    receipts: List<AttachmentUploadReceipt>,
) {
    val receipts: List<AttachmentUploadReceipt> =
        Collections.unmodifiableList(receipts.toList())

    init {
        require(this.receipts.isNotEmpty()) { "attachment turn requires receipts" }
        require(this.receipts.all { it.operation == operation }) {
            "turn receipt operation mismatch"
        }
        require(this.receipts.map { it.identity.key }.distinct().size == this.receipts.size) {
            "duplicate attachment identity in turn"
        }
    }
}

class AttachmentTurnReference(
    val operation: AttachmentOperation,
    identities: List<AttachmentIdentity>,
    val turnId: String,
    val streamId: String? = null,
) {
    val identities: List<AttachmentIdentity> =
        Collections.unmodifiableList(identities.toList())

    init {
        require(turnId.isNotBlank()) { "turn reference id is required" }
        require(this.identities.isNotEmpty()) { "turn reference needs attachment identities" }
        require(this.identities.all { it.operation == operation }) {
            "turn reference operation mismatch"
        }
        require(this.identities.map { it.key }.distinct().size == this.identities.size) {
            "duplicate attachment identity in turn reference"
        }
        require(streamId == null || streamId.isNotBlank()) {
            "stream reference must not be blank"
        }
    }
}

sealed interface AttachmentTurnResult {
    class Confirmed(val reference: AttachmentTurnReference) : AttachmentTurnResult

    class Rejected(
        val code: AttachmentFailureCode = AttachmentFailureCode.TURN_REJECTED,
    ) : AttachmentTurnResult

    class Uncertain(
        val code: AttachmentFailureCode = AttachmentFailureCode.TURN_UNCERTAIN,
    ) : AttachmentTurnResult
}

/** Transport-facing port. No implementation is implied or defaulted. */
interface AttachmentTransport {
    fun preflight(
        operation: AttachmentOperation,
        attachments: List<AttachmentEnvelope>,
    ): AttachmentCapabilityResult

    fun upload(
        operation: AttachmentOperation,
        attachment: PreparedAttachment,
    ): AttachmentUploadResult

    fun submitTurn(request: AttachmentTurnRequest): AttachmentTurnResult
}

enum class AttachmentDeliveryState(val value: String) {
    UNSUPPORTED("unsupported"),
    REJECTED("rejected"),
    UNCERTAIN("uncertain"),
    CONFIRMED("confirmed"),
}

enum class AttachmentDraftRetention {
    PRESERVED,
    CLEARED,
    UNKNOWN,
}

/** Durable identity record required to prevent automatic resend after uncertainty. */
class AttachmentDeliveryRecord(
    val operation: AttachmentOperation,
    identities: List<AttachmentIdentity>,
    val state: AttachmentDeliveryState,
    val failureCode: AttachmentFailureCode?,
    uploadReceipts: List<AttachmentUploadReceipt> = emptyList(),
    val turnReference: AttachmentTurnReference? = null,
    val draftRetention: AttachmentDraftRetention = AttachmentDraftRetention.PRESERVED,
) {
    val identities: List<AttachmentIdentity> =
        Collections.unmodifiableList(identities.toList())
    val uploadReceipts: List<AttachmentUploadReceipt> =
        Collections.unmodifiableList(uploadReceipts.toList())

    init {
        validateIdentitySet(operation, this.identities, allowEmpty = false)
        require(this.uploadReceipts.all { it.operation == operation }) {
            "delivery receipt operation mismatch"
        }
        require(this.uploadReceipts.map { it.identity.key }.distinct().size == this.uploadReceipts.size) {
            "duplicate upload receipt identity"
        }
        require(this.uploadReceipts.all { receipt ->
            this.identities.any { it.key == receipt.identity.key && it == receipt.identity }
        }) { "upload receipt is not owned by delivery record" }
        when (state) {
            AttachmentDeliveryState.CONFIRMED -> {
                require(failureCode == null) { "confirmed delivery cannot carry a failure" }
                require(turnReference != null) { "confirmed delivery needs a turn reference" }
                require(turnReference.operation == operation) { "turn reference operation mismatch" }
                require(sameIdentityKeys(this.identities, turnReference.identities)) {
                    "turn reference identity mismatch"
                }
                require(this.uploadReceipts.size == this.identities.size) {
                    "confirmed delivery needs every upload receipt"
                }
            }

            AttachmentDeliveryState.UNSUPPORTED,
            AttachmentDeliveryState.REJECTED,
            AttachmentDeliveryState.UNCERTAIN,
            -> {
                require(failureCode != null) { "non-confirmed delivery needs a failure code" }
                require(turnReference == null) { "non-confirmed delivery cannot carry a turn reference" }
            }
        }
    }
}

sealed interface AttachmentDeliveryResult {
    val operation: AttachmentOperation
    val identities: List<AttachmentIdentity>
    val state: AttachmentDeliveryState
    val draftRetention: AttachmentDraftRetention
    val uploadReceipts: List<AttachmentUploadReceipt>

    class Unsupported(
        override val operation: AttachmentOperation,
        identities: List<AttachmentIdentity>,
        val code: AttachmentFailureCode,
        override val draftRetention: AttachmentDraftRetention = AttachmentDraftRetention.PRESERVED,
    ) : AttachmentDeliveryResult {
        override val identities: List<AttachmentIdentity> =
            Collections.unmodifiableList(identities.toList())
        override val state = AttachmentDeliveryState.UNSUPPORTED
        override val uploadReceipts: List<AttachmentUploadReceipt> = emptyList()
    }

    class Rejected(
        override val operation: AttachmentOperation,
        identities: List<AttachmentIdentity>,
        val code: AttachmentFailureCode,
        override val uploadReceipts: List<AttachmentUploadReceipt> = emptyList(),
        override val draftRetention: AttachmentDraftRetention = AttachmentDraftRetention.PRESERVED,
    ) : AttachmentDeliveryResult {
        override val identities: List<AttachmentIdentity> =
            Collections.unmodifiableList(identities.toList())
        override val state = AttachmentDeliveryState.REJECTED
    }

    class Uncertain(
        override val operation: AttachmentOperation,
        identities: List<AttachmentIdentity>,
        val code: AttachmentFailureCode,
        override val uploadReceipts: List<AttachmentUploadReceipt> = emptyList(),
        override val draftRetention: AttachmentDraftRetention = AttachmentDraftRetention.PRESERVED,
        val observedTurnReference: AttachmentTurnReference? = null,
    ) : AttachmentDeliveryResult {
        override val identities: List<AttachmentIdentity> =
            Collections.unmodifiableList(identities.toList())
        override val state = AttachmentDeliveryState.UNCERTAIN
    }

    class Confirmed(
        override val operation: AttachmentOperation,
        identities: List<AttachmentIdentity>,
        override val uploadReceipts: List<AttachmentUploadReceipt>,
        val turnReference: AttachmentTurnReference,
        override val draftRetention: AttachmentDraftRetention,
    ) : AttachmentDeliveryResult {
        override val identities: List<AttachmentIdentity> =
            Collections.unmodifiableList(identities.toList())
        override val state = AttachmentDeliveryState.CONFIRMED

        init {
            require(this.identities.isNotEmpty()) { "confirmed delivery cannot be empty" }
            require(turnReference.operation == operation) { "confirmed turn operation mismatch" }
            require(sameIdentityKeys(this.identities, turnReference.identities)) {
                "confirmed turn identity mismatch"
            }
            require(this.uploadReceipts.size == this.identities.size) {
                "confirmed delivery needs every upload receipt"
            }
        }
    }
}

/** Draft persistence is compare-and-clear, so delivery failures cannot erase text/files. */
interface AttachmentDraftStore {
    fun save(draft: AttachmentDraft)

    fun clearIfMatches(draft: AttachmentDraft): Boolean
}

/**
 * The delivery store must survive a reconnect/process boundary in production.
 * In particular, an UNCERTAIN record must be returned unchanged until an
 * explicit reconciliation action clears or replaces it; the adapter never
 * retries it implicitly.
 */
interface AttachmentDeliveryStore {
    fun load(operation: AttachmentOperation, identities: List<AttachmentIdentity>): AttachmentDeliveryRecord?

    /**
     * Atomically installs a durable claim before any remote side effect. A
     * claim remains until its owner records a result or explicit reconciliation
     * clears it; it is not an expiring retry lease.
     */
    fun claim(
        operation: AttachmentOperation,
        identities: List<AttachmentIdentity>,
        claimToken: String,
    ): AttachmentDeliveryClaim

    /** Completes the claim owned by claimToken and releases the operation fence. */
    fun save(record: AttachmentDeliveryRecord, claimToken: String)

    /**
     * Atomically updates only draftRetention on the exact durable CONFIRMED
     * record matching record's operation, identities, receipts and turn
     * reference. Returns false and leaves the durable record unchanged when
     * the exact confirmed record is missing or does not match.
     */
    fun markConfirmedDraftRetentionCleared(record: AttachmentDeliveryRecord): Boolean

    /** Releases an owner claim only before any remote side effect has started. */
    fun release(operation: AttachmentOperation, identities: List<AttachmentIdentity>, claimToken: String): Boolean

    fun clear(operation: AttachmentOperation, identities: List<AttachmentIdentity>): Boolean
}

sealed interface AttachmentDeliveryClaim {
    class Acquired(val claimToken: String) : AttachmentDeliveryClaim

    class Existing(val record: AttachmentDeliveryRecord) : AttachmentDeliveryClaim

    object InFlight : AttachmentDeliveryClaim
}

/** Small deterministic fake/runtime store used by focused contract tests. */
class InMemoryAttachmentDeliveryStore : AttachmentDeliveryStore {
    private data class Key(
        val operation: AttachmentOperation,
        val identities: Set<AttachmentIdentityKey>,
    )

    private val records = mutableMapOf<Key, AttachmentDeliveryRecord>()
    private val claims = mutableMapOf<Key, String>()

    @Synchronized
    override fun load(
        operation: AttachmentOperation,
        identities: List<AttachmentIdentity>,
    ): AttachmentDeliveryRecord? = records[key(operation, identities)]

    @Synchronized
    override fun claim(
        operation: AttachmentOperation,
        identities: List<AttachmentIdentity>,
        claimToken: String,
    ): AttachmentDeliveryClaim {
        require(claimToken.isNotBlank()) { "claimToken must not be blank" }
        val operationKey = key(operation, identities)
        records[operationKey]?.let { return AttachmentDeliveryClaim.Existing(it) }
        if (claims.containsKey(operationKey)) return AttachmentDeliveryClaim.InFlight
        claims[operationKey] = claimToken
        return AttachmentDeliveryClaim.Acquired(claimToken)
    }

    @Synchronized
    override fun save(record: AttachmentDeliveryRecord, claimToken: String) {
        val operationKey = key(record.operation, record.identities)
        require(claims[operationKey] == claimToken) { "delivery claim is not owned by caller" }
        records[operationKey] = record
        claims.remove(operationKey)
    }

    @Synchronized
    override fun markConfirmedDraftRetentionCleared(record: AttachmentDeliveryRecord): Boolean {
        if (record.state != AttachmentDeliveryState.CONFIRMED ||
            record.draftRetention != AttachmentDraftRetention.PRESERVED
        ) return false
        val operationKey = key(record.operation, record.identities)
        val existing = records[operationKey] ?: return false
        if (existing.state != AttachmentDeliveryState.CONFIRMED ||
            existing.failureCode != null ||
            existing.operation != record.operation ||
            existing.identities != record.identities ||
            existing.uploadReceipts != record.uploadReceipts ||
            !sameTurnReference(existing.turnReference, record.turnReference) ||
            existing.draftRetention != AttachmentDraftRetention.PRESERVED
        ) return false
        records[operationKey] = AttachmentDeliveryRecord(
            operation = existing.operation,
            identities = existing.identities,
            state = existing.state,
            failureCode = existing.failureCode,
            uploadReceipts = existing.uploadReceipts,
            turnReference = existing.turnReference,
            draftRetention = AttachmentDraftRetention.CLEARED,
        )
        return true
    }

    @Synchronized
    override fun release(
        operation: AttachmentOperation,
        identities: List<AttachmentIdentity>,
        claimToken: String,
    ): Boolean {
        val operationKey = key(operation, identities)
        if (claims[operationKey] != claimToken) return false
        claims.remove(operationKey)
        return true
    }

    @Synchronized
    override fun clear(
        operation: AttachmentOperation,
        identities: List<AttachmentIdentity>,
    ): Boolean {
        val operationKey = key(operation, identities)
        val removedRecord = records.remove(operationKey) != null
        val removedClaim = claims.remove(operationKey) != null
        return removedRecord || removedClaim
    }

    private fun key(operation: AttachmentOperation, identities: List<AttachmentIdentity>): Key =
        Key(operation, identities.map { it.key }.toSet())
}

interface AttachmentCapabilityAdapter {
    fun prepare(operation: AttachmentOperation, uri: Uri): AttachmentPreparationResult

    /** The sole attachment send operation; it submits at most one turn. */
    fun send(request: AttachmentSendRequest): AttachmentDeliveryResult
}

/**
 * Native adapter contract for the later Compose composer. It performs no UI
 * work and has no default transport: every remote success must be supplied by
 * a typed capability preflight, upload receipt and turn reference.
 */
class AndroidAttachmentCapabilityAdapter(
    private val source: ContentUriAttachmentSource,
    private val transport: AttachmentTransport,
    private val draftStore: AttachmentDraftStore,
    private val deliveryStore: AttachmentDeliveryStore,
) : AttachmentCapabilityAdapter {
    override fun prepare(
        operation: AttachmentOperation,
        uri: Uri,
    ): AttachmentPreparationResult = source.prepare(operation, uri)

    override fun send(request: AttachmentSendRequest): AttachmentDeliveryResult = sendLocked(request)

    private fun sendLocked(request: AttachmentSendRequest): AttachmentDeliveryResult {
        val draft = request.draft
        val prepared = request.prepared
        val identities = draft.attachments.map { it.identity }
        val validationError = validatePrepared(draft, prepared)
        if (validationError != null) {
            return AttachmentDeliveryResult.Rejected(
                operation = draft.operation,
                identities = identities,
                code = validationError,
                draftRetention = AttachmentDraftRetention.UNKNOWN,
            )
        }

        val requestedClaimToken = UUID.randomUUID().toString()
        val claim = try {
            deliveryStore.claim(draft.operation, identities, requestedClaimToken)
        } catch (_: Exception) {
            return AttachmentDeliveryResult.Uncertain(
                operation = draft.operation,
                identities = identities,
                code = AttachmentFailureCode.DELIVERY_STATE_UNAVAILABLE,
                draftRetention = AttachmentDraftRetention.UNKNOWN,
            )
        }
        when (claim) {
            is AttachmentDeliveryClaim.Existing -> return recordResult(claim.record)
            AttachmentDeliveryClaim.InFlight -> return AttachmentDeliveryResult.Uncertain(
                operation = draft.operation,
                identities = identities,
                code = AttachmentFailureCode.DELIVERY_IN_FLIGHT,
                draftRetention = AttachmentDraftRetention.UNKNOWN,
            )
            is AttachmentDeliveryClaim.Acquired -> {
                val claimToken = claim.claimToken
                return sendClaimed(request, identities, claimToken)
            }
        }
    }

    private fun sendClaimed(
        request: AttachmentSendRequest,
        identities: List<AttachmentIdentity>,
        claimToken: String,
    ): AttachmentDeliveryResult {
        val draft = request.draft
        val prepared = request.prepared
        try {
            draftStore.save(draft)
        } catch (_: Exception) {
            val released = try {
                deliveryStore.release(draft.operation, identities, claimToken)
            } catch (_: Exception) {
                false
            }
            if (!released) {
                return AttachmentDeliveryResult.Uncertain(
                    operation = draft.operation,
                    identities = identities,
                    code = AttachmentFailureCode.DELIVERY_STATE_UNAVAILABLE,
                    draftRetention = AttachmentDraftRetention.UNKNOWN,
                )
            }
            return AttachmentDeliveryResult.Rejected(
                operation = draft.operation,
                identities = identities,
                code = AttachmentFailureCode.DRAFT_SAVE_FAILED,
                draftRetention = AttachmentDraftRetention.UNKNOWN,
            )
        }

        val capability = try {
            transport.preflight(draft.operation, draft.attachments)
        } catch (_: Exception) {
            return remember(record(draft, AttachmentDeliveryState.UNCERTAIN, AttachmentFailureCode.PREFLIGHT_UNCERTAIN), claimToken)
        }
        when (capability) {
            is AttachmentCapabilityResult.Supported -> {
                if (capability.operation != draft.operation || capability.attachments != draft.attachments) {
                    return remember(record(draft, AttachmentDeliveryState.UNCERTAIN, AttachmentFailureCode.PREFLIGHT_UNCERTAIN), claimToken)
                }
            }
            is AttachmentCapabilityResult.Unsupported -> return remember(record(draft, AttachmentDeliveryState.UNSUPPORTED, capability.code), claimToken)
            is AttachmentCapabilityResult.Rejected -> return remember(record(draft, AttachmentDeliveryState.REJECTED, capability.code), claimToken)
        }

        val receipts = mutableListOf<AttachmentUploadReceipt>()
        for (attachment in prepared) {
            val upload = try {
                transport.upload(draft.operation, attachment)
            } catch (_: Exception) {
                return remember(record(draft, AttachmentDeliveryState.UNCERTAIN, AttachmentFailureCode.UPLOAD_UNCERTAIN, receipts), claimToken)
            }
            when (upload) {
                is AttachmentUploadResult.Confirmed -> {
                    val receipt = upload.receipt
                    val valid = receipt.operation == draft.operation && receipt.identity == attachment.envelope.identity
                    if (!valid) {
                        return remember(record(draft, AttachmentDeliveryState.UNCERTAIN, AttachmentFailureCode.UPLOAD_RECEIPT_INVALID, receipts), claimToken)
                    }
                    receipts += receipt
                }
                is AttachmentUploadResult.Rejected -> return remember(record(draft, AttachmentDeliveryState.REJECTED, upload.code, receipts), claimToken)
                is AttachmentUploadResult.Uncertain -> return remember(record(draft, AttachmentDeliveryState.UNCERTAIN, upload.code, receipts), claimToken)
            }
        }

        val turn = try {
            transport.submitTurn(AttachmentTurnRequest(draft.operation, draft.text, receipts))
        } catch (_: Exception) {
            return remember(record(draft, AttachmentDeliveryState.UNCERTAIN, AttachmentFailureCode.TURN_UNCERTAIN, receipts), claimToken)
        }
        when (turn) {
            is AttachmentTurnResult.Rejected -> return remember(record(draft, AttachmentDeliveryState.REJECTED, turn.code, receipts), claimToken)
            is AttachmentTurnResult.Uncertain -> return remember(record(draft, AttachmentDeliveryState.UNCERTAIN, turn.code, receipts), claimToken)
            is AttachmentTurnResult.Confirmed -> {
                val reference = turn.reference
                val valid = reference.operation == draft.operation && sameIdentityKeys(identities, reference.identities)
                if (!valid) {
                    return remember(record(draft, AttachmentDeliveryState.UNCERTAIN, AttachmentFailureCode.TURN_REFERENCE_INVALID, receipts), claimToken)
                }
                val confirmedRecord = record(
                    draft,
                    AttachmentDeliveryState.CONFIRMED,
                    failureCode = null,
                    uploadReceipts = receipts,
                    turnReference = reference,
                    // Persist the confirmed remote side effect before clearing
                    // the draft; the durable record is the reconciliation anchor.
                    draftRetention = AttachmentDraftRetention.PRESERVED,
                )
                val persisted = remember(confirmedRecord, claimToken)
                if (persisted !is AttachmentDeliveryResult.Confirmed) return persisted
                val draftCleared = try {
                    draftStore.clearIfMatches(draft)
                } catch (_: Exception) {
                    false
                }
                if (!draftCleared) return persisted
                val retentionUpdated = try {
                    deliveryStore.markConfirmedDraftRetentionCleared(confirmedRecord)
                } catch (_: Exception) {
                    false
                }
                if (!retentionUpdated) return persisted
                return AttachmentDeliveryResult.Confirmed(
                    operation = confirmedRecord.operation,
                    identities = confirmedRecord.identities,
                    uploadReceipts = confirmedRecord.uploadReceipts,
                    turnReference = requireNotNull(confirmedRecord.turnReference),
                    draftRetention = AttachmentDraftRetention.CLEARED,
                )
            }
        }
    }

    private fun validatePrepared(
        draft: AttachmentDraft,
        prepared: List<PreparedAttachment>,
    ): AttachmentFailureCode? {
        if (draft.attachments.isEmpty() || prepared.isEmpty()) {
            return AttachmentFailureCode.INVALID_REQUEST
        }
        if (prepared.map { it.envelope.identity.key }.distinct().size != prepared.size) {
            return AttachmentFailureCode.DUPLICATE_IDENTITY
        }
        if (prepared.size != draft.attachments.size ||
            prepared.map { it.envelope } != draft.attachments
        ) {
            return AttachmentFailureCode.INVALID_REQUEST
        }
        return null
    }

    private fun record(
        draft: AttachmentDraft,
        state: AttachmentDeliveryState,
        failureCode: AttachmentFailureCode?,
        uploadReceipts: List<AttachmentUploadReceipt> = emptyList(),
        turnReference: AttachmentTurnReference? = null,
        draftRetention: AttachmentDraftRetention = AttachmentDraftRetention.PRESERVED,
    ): AttachmentDeliveryRecord = AttachmentDeliveryRecord(
        operation = draft.operation,
        identities = draft.attachments.map { it.identity },
        state = state,
        failureCode = failureCode,
        uploadReceipts = uploadReceipts,
        turnReference = turnReference,
        draftRetention = draftRetention,
    )

    private fun remember(
        record: AttachmentDeliveryRecord,
        claimToken: String,
    ): AttachmentDeliveryResult {
        return try {
            deliveryStore.save(record, claimToken)
            recordResult(record)
        } catch (_: Exception) {
            // A result that cannot be durably recorded cannot be replayed
            // safely. Treat even a local rejection as uncertain custody rather
            // than allowing a later caller to upload it a second time.
            AttachmentDeliveryResult.Uncertain(
                operation = record.operation,
                identities = record.identities,
                code = AttachmentFailureCode.DELIVERY_STATE_UNPERSISTED,
                uploadReceipts = record.uploadReceipts,
                draftRetention = if (record.draftRetention == AttachmentDraftRetention.CLEARED) {
                    AttachmentDraftRetention.UNKNOWN
                } else {
                    record.draftRetention
                },
                observedTurnReference = record.turnReference,
            )
        }
    }

    private fun recordResult(record: AttachmentDeliveryRecord): AttachmentDeliveryResult = when (record.state) {
        AttachmentDeliveryState.UNSUPPORTED -> AttachmentDeliveryResult.Unsupported(
            operation = record.operation,
            identities = record.identities,
            code = requireNotNull(record.failureCode),
            draftRetention = record.draftRetention,
        )

        AttachmentDeliveryState.REJECTED -> AttachmentDeliveryResult.Rejected(
            operation = record.operation,
            identities = record.identities,
            code = requireNotNull(record.failureCode),
            uploadReceipts = record.uploadReceipts,
            draftRetention = record.draftRetention,
        )

        AttachmentDeliveryState.UNCERTAIN -> AttachmentDeliveryResult.Uncertain(
            operation = record.operation,
            identities = record.identities,
            code = requireNotNull(record.failureCode),
            uploadReceipts = record.uploadReceipts,
            draftRetention = record.draftRetention,
        )

        AttachmentDeliveryState.CONFIRMED -> AttachmentDeliveryResult.Confirmed(
            operation = record.operation,
            identities = record.identities,
            uploadReceipts = record.uploadReceipts,
            turnReference = requireNotNull(record.turnReference),
            draftRetention = record.draftRetention,
        )
    }
}

typealias NativeAttachmentCapabilityAdapter = AndroidAttachmentCapabilityAdapter

typealias NativeAttachmentCapabilityAdapterPort = AttachmentCapabilityAdapter

private fun validateEnvelopeSet(
    operation: AttachmentOperation,
    attachments: List<AttachmentEnvelope>,
    allowEmpty: Boolean,
) {
    if (!allowEmpty) require(attachments.isNotEmpty()) { "attachment set must not be empty" }
    require(attachments.all { it.operation == operation }) {
        "attachment envelope operation mismatch"
    }
    require(attachments.map { it.identity.key }.distinct().size == attachments.size) {
        "duplicate attachment identity"
    }
}

private fun validateIdentitySet(
    operation: AttachmentOperation,
    identities: List<AttachmentIdentity>,
    allowEmpty: Boolean,
) {
    if (!allowEmpty) require(identities.isNotEmpty()) { "identity set must not be empty" }
    require(identities.all { it.operation == operation }) { "identity operation mismatch" }
    require(identities.map { it.key }.distinct().size == identities.size) {
        "duplicate attachment identity"
    }
}

private fun sameIdentityKeys(
    left: List<AttachmentIdentity>,
    right: List<AttachmentIdentity>,
): Boolean = left.map { it.key }.toSet() == right.map { it.key }.toSet()

private fun sameTurnReference(
    left: AttachmentTurnReference?,
    right: AttachmentTurnReference?,
): Boolean = left != null && right != null &&
    left.operation == right.operation &&
    left.identities == right.identities &&
    left.turnId == right.turnId &&
    left.streamId == right.streamId

private fun sha256Hex(bytes: ByteArray): String {
    val digest = MessageDigest.getInstance("SHA-256").digest(bytes)
    val digits = "0123456789abcdef"
    val result = CharArray(digest.size * 2)
    for (index in digest.indices) {
        val value = digest[index].toInt() and 0xff
        result[index * 2] = digits[value ushr 4]
        result[index * 2 + 1] = digits[value and 0x0f]
    }
    return String(result)
}
