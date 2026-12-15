package io.github.hermesandroid

import android.content.Context
import android.system.Os
import android.system.OsConstants
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.RandomAccessFile
import java.security.MessageDigest
import java.util.Collections

/** Blocking native store. Supply the same instance to both AndroidAttachmentCapabilityAdapter slots. */
class NativeAttachmentCustody internal constructor(
    private val root: File,
    private val publish: (File, File) -> Unit,
) : AttachmentDraftStore, AttachmentDeliveryStore {
    constructor(context: Context) : this(context.noBackupFilesDir, { next, target ->
        Os.rename(next.path, target.path)
        val directory = requireNotNull(target.parentFile)
        syncDirectory(directory)
        syncDirectory(requireNotNull(directory.parentFile))
    })

    private val directory = File(root, "attachment-custody")
    private val state = File(directory, "snapshot")

    sealed interface DraftRead {
        class Found(val draft: AttachmentDraft) : DraftRead
        object Missing : DraftRead
        object Unavailable : DraftRead
    }

    /** Presentation metadata only. Neither absence nor restoration releases a delivery fence. */
    fun readDraft(sessionId: String): DraftRead = try {
        field(sessionId)
        transaction { drafts[sessionId]?.let { DraftRead.Found(it) } ?: DraftRead.Missing }
    } catch (_: Exception) {
        DraftRead.Unavailable
    }

    override fun save(draft: AttachmentDraft) {
        val copy = snapshotDraft(draft)
        transaction {
            drafts[copy.operation.sessionId] = copy
            dirty = true
        }
    }

    override fun clearIfMatches(draft: AttachmentDraft): Boolean {
        val expected = snapshotDraft(draft)
        return transaction {
            val session = expected.operation.sessionId
            if (drafts[session] != expected) return@transaction false
            drafts.remove(session)
            dirty = true
            true
        }
    }

    override fun load(operation: AttachmentOperation, identities: List<AttachmentIdentity>): AttachmentDeliveryRecord? {
        val batch = Batch(operation, identities)
        return transaction { lookup(batch)?.record }
    }

    override fun claim(
        operation: AttachmentOperation,
        identities: List<AttachmentIdentity>,
        claimToken: String,
    ): AttachmentDeliveryClaim {
        field(claimToken)
        val batch = Batch(operation, identities)
        return transaction {
            val slot = lookup(batch)
            when {
                slot == null -> {
                    slots[batch.key] = Slot(batch, owner = claimToken)
                    dirty = true
                    AttachmentDeliveryClaim.Acquired(claimToken)
                }
                slot.record != null -> AttachmentDeliveryClaim.Existing(slot.record)
                else -> AttachmentDeliveryClaim.InFlight
            }
        }
    }

    override fun save(record: AttachmentDeliveryRecord, claimToken: String) {
        field(claimToken)
        val batch = Batch(record.operation, record.identities)
        transaction {
            require(lookup(batch)?.owner == claimToken)
            slots[batch.key] = Slot(batch, record = record)
            dirty = true
        }
    }

    override fun release(operation: AttachmentOperation, identities: List<AttachmentIdentity>, claimToken: String): Boolean {
        field(claimToken)
        val batch = Batch(operation, identities)
        return transaction {
            if (lookup(batch)?.owner != claimToken) return@transaction false
            slots.remove(batch.key)
            dirty = true
            true
        }
    }

    /** Explicit reconciliation only. No lease expiration, retry or eviction on read. */
    override fun clear(operation: AttachmentOperation, identities: List<AttachmentIdentity>): Boolean {
        val batch = Batch(operation, identities)
        return transaction {
            if (lookup(batch) == null) return@transaction false
            slots.remove(batch.key)
            dirty = true
            true
        }
    }

    override fun markConfirmedDraftRetentionCleared(record: AttachmentDeliveryRecord): Boolean {
        if (record.state != AttachmentDeliveryState.CONFIRMED ||
            record.draftRetention != AttachmentDraftRetention.PRESERVED
        ) return false
        val batch = Batch(record.operation, record.identities)
        val turn = record.turnReference ?: return false
        return transaction {
            val stored = slots[batch.key]?.record ?: return@transaction false
            val ref = stored.turnReference ?: return@transaction false
            if (stored.state != record.state || stored.draftRetention != record.draftRetention ||
                stored.operation != record.operation || stored.identities != record.identities ||
                stored.uploadReceipts != record.uploadReceipts || ref.operation != turn.operation ||
                ref.identities != turn.identities || ref.turnId != turn.turnId || ref.streamId != turn.streamId
            ) return@transaction false
            val cleared = AttachmentDeliveryRecord(
                stored.operation, stored.identities, stored.state, null, stored.uploadReceipts, ref,
                AttachmentDraftRetention.CLEARED,
            )
            slots[batch.key] = Slot(batch, record = cleared)
            dirty = true
            true
        }
    }

    // JVM file locks overlap rather than queue. Serialize local callers before taking the
    // process lock on a stable inode, never the snapshot inode replaced by publication.
    private fun <T> transaction(action: Snapshot.() -> T): T = synchronized(processLock) {
        RandomAccessFile(File(root, "attachment-custody.lock"), "rw").use { guard ->
            guard.channel.lock().use {
                // Opening rw recreates a lost lock. Never infer first use from its length:
                // even an empty existing directory can belong to an admitted operation.
                val initializing = when (guard.length()) {
                    0L -> {
                        val stores = checkNotNull(root.list { _, name -> name == directory.name })
                        check(stores.isEmpty())
                        guard.writeInt(BOOTSTRAPPING)
                        guard.fd.sync()
                        true
                    }
                    4L -> {
                        check(guard.readInt() == BOOTSTRAPPING)
                        true
                    }
                    1L -> {
                        check(guard.read() == 1)
                        false
                    }
                    else -> error("Invalid custody guard")
                }
                if (initializing) {
                    check(directory.mkdir() || directory.isDirectory)
                    val entries = checkNotNull(directory.list())
                    // Only retry our own empty publication. A completed rename may also
                    // have preceded interruption; validate that snapshot without rewriting it.
                    if (entries.all { it == BOOTSTRAP_STAGE }) {
                        commit(Snapshot(), bootstrap = true)
                    } else {
                        check(entries.singleOrNull() == state.name)
                    }
                }
                val snapshot = decode(state)
                if (initializing) {
                    check(snapshot.drafts.isEmpty() && snapshot.slots.isEmpty())
                    // Truncation alone switches the marker to the legacy ready byte.
                    guard.setLength(1L)
                    guard.fd.sync()
                }
                val result = snapshot.action()
                if (snapshot.dirty) commit(snapshot)
                result
            }
        }
    }

    private fun commit(snapshot: Snapshot, bootstrap: Boolean = false) {
        val bytes = encode(snapshot)
        val next = File(directory, if (bootstrap) BOOTSTRAP_STAGE else "snapshot.next")
        FileOutputStream(next).use { output ->
            output.write(bytes)
            output.write(digest(bytes))
            output.fd.sync()
        }
        publish(next, state)
    }

    private companion object {
        const val BOOTSTRAPPING = 0x01494E49 // big-endian: ready byte + INI
        const val BOOTSTRAP_STAGE = "snapshot.bootstrap"
        val processLock = Any()

        fun syncDirectory(directory: File) {
            val fd = Os.open(directory.path, OsConstants.O_RDONLY, 0)
            try {
                Os.fsync(fd)
            } finally {
                Os.close(fd)
            }
        }
    }
}

// UTF-8 byte budgets. No prefix truncation, destructive quota recovery or automatic pruning.
private const val FORMAT = 1
private const val MAX_DRAFTS = 128
private const val MAX_SLOTS = 512
private const val MAX_ITEMS = 32
private const val FIELD_BYTES = 4096
private const val TEXT_BYTES = 128 * 1024
private const val BODY_BYTES = 4 * 1024 * 1024
private const val DIGEST_BYTES = 32

private fun bounded(value: String, limit: Int): ByteArray {
    require(value.length <= limit)
    return value.encodeToByteArray(throwOnInvalidSequence = true).also { require(it.size <= limit) }
}

private fun field(value: String) {
    bounded(value, FIELD_BYTES)
    require(value.isNotBlank())
}

private fun AttachmentOperation.validateFields() {
    field(sessionId)
    field(operationToken)
}

private fun snapshotDraft(draft: AttachmentDraft): AttachmentDraft {
    draft.operation.validateFields()
    bounded(draft.text, TEXT_BYTES)
    require(draft.attachments.size <= MAX_ITEMS)
    val envelopes = draft.attachments.toList()
    require(envelopes.size <= MAX_ITEMS)
    envelopes.forEach { field(it.filename); field(it.mime) }
    return draft.copy(attachments = Collections.unmodifiableList(envelopes))
}

private class Batch(val operation: AttachmentOperation, source: List<AttachmentIdentity>) {
    init {
        operation.validateFields()
        require(source.size in 1..MAX_ITEMS)
    }
    val identities = source.toList()
    val key = identities.map { it.key }.toSet()
    init {
        require(identities.size in 1..MAX_ITEMS && key.size == identities.size)
        require(identities.all { it.operation == operation })
    }
}

private class Slot(val batch: Batch, val owner: String? = null, val record: AttachmentDeliveryRecord? = null) {
    init { require((owner == null) != (record == null)) }
}

private class Snapshot {
    val drafts = mutableMapOf<String, AttachmentDraft>()
    val slots = mutableMapOf<Set<AttachmentIdentityKey>, Slot>()
    var dirty = false

    fun lookup(batch: Batch): Slot? = slots[batch.key]?.also {
        // Size is not a second key. Conflicting metadata cannot bypass an existing fence.
        require(it.batch.identities.toSet() == batch.identities.toSet())
    }
}

private fun digest(bytes: ByteArray) = MessageDigest.getInstance("SHA-256").digest(bytes)

private fun DataOutputStream.text(value: String, limit: Int = FIELD_BYTES) {
    val bytes = bounded(value, limit)
    require(size() <= BODY_BYTES - 4 - bytes.size)
    writeInt(bytes.size)
    write(bytes)
}

private fun DataOutputStream.operation(op: AttachmentOperation) {
    text(op.sessionId)
    text(op.operationToken)
}

// AttachmentIdentity requires attachmentId == sha256. Receipt size and hash are also
// constructor-verified, so encode references as indices into the exact ordered batch.
private fun DataOutputStream.identity(id: AttachmentIdentity) {
    text(id.attachmentId)
    writeLong(id.size)
}

private fun DataOutputStream.writeSlot(slot: Slot) {
    val ids = slot.batch.identities
    operation(slot.batch.operation)
    writeInt(ids.size)
    ids.forEach { identity(it) }
    val record = slot.record
    if (record == null) {
        writeByte(0)
        text(requireNotNull(slot.owner))
        return
    }
    writeByte(1)
    text(record.state.name)
    text(record.failureCode?.name.orEmpty())
    text(record.draftRetention.name)
    writeInt(record.uploadReceipts.size)
    for (receipt in record.uploadReceipts) {
        writeInt(ids.indexOf(receipt.identity).also { require(it >= 0) })
        text(receipt.remoteReference)
    }
    record.turnReference?.let { turn ->
        // Old snapshots use plain batch indices. Only turn keys, not sizes, must match
        // the uploads. Escape a differing size with -1 followed by the index and size.
        for (id in turn.identities) {
            val index = ids.indexOfFirst { it.key == id.key }
            require(index >= 0)
            if (ids[index].size == id.size) {
                writeInt(index)
            } else {
                writeInt(-1)
                writeInt(index)
                writeLong(id.size)
            }
        }
        text(turn.turnId)
        text(turn.streamId.orEmpty())
    }
}

private fun encode(snapshot: Snapshot): ByteArray {
    require(snapshot.drafts.size <= MAX_DRAFTS && snapshot.slots.size <= MAX_SLOTS)
    val bytes = ByteArrayOutputStream()
    DataOutputStream(bytes).use { out ->
        out.writeInt(FORMAT)
        out.writeInt(snapshot.drafts.size)
        for (draft in snapshot.drafts.values) {
            out.operation(draft.operation)
            out.text(draft.text, TEXT_BYTES)
            out.writeInt(draft.attachments.size)
            for (envelope in draft.attachments) {
                out.identity(envelope.identity)
                out.text(envelope.filename)
                out.text(envelope.mime)
                out.writeInt(envelope.schemaVersion)
            }
        }
        out.writeInt(snapshot.slots.size)
        snapshot.slots.values.forEach { out.writeSlot(it) }
    }
    require(bytes.size() <= BODY_BYTES)
    return bytes.toByteArray()
}

private fun DataInputStream.count(max: Int): Int = readInt().also { require(it in 0..max) }

private fun DataInputStream.text(limit: Int = FIELD_BYTES): String {
    val length = count(limit)
    require(length <= available())
    val bytes = ByteArray(length)
    readFully(bytes)
    return bytes.decodeToString(throwOnInvalidSequence = true)
}

private fun DataInputStream.identity(op: AttachmentOperation): AttachmentIdentity {
    val hash = text()
    return AttachmentIdentity(op, hash, hash, readLong())
}

private fun DataInputStream.readSlot(): Slot {
    val op = AttachmentOperation(text(), text())
    val ids = List(count(MAX_ITEMS)) { identity(op) }
    val batch = Batch(op, ids)
    when (readUnsignedByte()) {
        0 -> return Slot(batch, owner = text().also { field(it) })
        1 -> Unit
        else -> error("Unsupported custody entry")
    }
    val state = AttachmentDeliveryState.valueOf(text())
    val failure = text().takeIf { it.isNotEmpty() }?.let { AttachmentFailureCode.valueOf(it) }
    val retention = AttachmentDraftRetention.valueOf(text())
    val receipts = List(count(ids.size)) {
        val id = ids[count(ids.lastIndex)]
        AttachmentUploadReceipt(op, id, text(), id.size, id.sha256)
    }
    val turn = if (state == AttachmentDeliveryState.CONFIRMED) {
        val ordered = List(ids.size) {
            when (val index = readInt()) {
                -1 -> ids[count(ids.lastIndex)].copy(size = readLong())
                in ids.indices -> ids[index]
                else -> error("Invalid turn identity index")
            }
        }
        AttachmentTurnReference(op, ordered, text(), text().takeIf { it.isNotEmpty() })
    } else null
    return Slot(batch, record = AttachmentDeliveryRecord(op, ids, state, failure, receipts, turn, retention))
}

private fun decode(file: File): Snapshot {
    val body = FileInputStream(file).use { input ->
        val length = input.channel.size() - DIGEST_BYTES
        require(length in 1L..BODY_BYTES.toLong())
        val bytes = ByteArray(length.toInt())
        val checksum = ByteArray(DIGEST_BYTES)
        val data = DataInputStream(input)
        data.readFully(bytes)
        data.readFully(checksum)
        require(data.read() == -1 && MessageDigest.isEqual(checksum, digest(bytes)))
        bytes
    }
    val snapshot = Snapshot()
    DataInputStream(ByteArrayInputStream(body)).use { data ->
        require(data.readInt() == FORMAT)
        repeat(data.count(MAX_DRAFTS)) {
            val op = AttachmentOperation(data.text(), data.text())
            val text = data.text(TEXT_BYTES)
            val envelopes = List(data.count(MAX_ITEMS)) {
                AttachmentEnvelope(op, data.identity(op), data.text(), data.text(), data.readInt())
            }
            val draft = AttachmentDraft(op, text, Collections.unmodifiableList(envelopes))
            require(snapshot.drafts.put(op.sessionId, draft) == null)
        }
        repeat(data.count(MAX_SLOTS)) {
            val slot = data.readSlot()
            require(snapshot.slots.put(slot.batch.key, slot) == null)
        }
        require(data.read() == -1)
    }
    return snapshot
}
