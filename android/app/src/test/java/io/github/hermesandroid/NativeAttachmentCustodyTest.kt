package io.github.hermesandroid

import java.io.File
import java.io.IOException
import java.io.RandomAccessFile
import java.nio.file.Files
import java.nio.file.StandardCopyOption.ATOMIC_MOVE
import java.nio.file.StandardCopyOption.REPLACE_EXISTING
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class NativeAttachmentCustodyTest {
    @get:Rule val folder = TemporaryFolder()

    // Replace only the Android rename/directory-sync primitive on the host JVM.
    private fun reopen() = NativeAttachmentCustody(folder.root) { next, target ->
        Files.move(next.toPath(), target.toPath(), ATOMIC_MOVE, REPLACE_EXISTING)
    }

    private val op = AttachmentOperation("session α ", "operation ")
    private val ids = listOf("a", "b").mapIndexed { index, digit ->
        val digest = digit.repeat(64)
        AttachmentIdentity(op, digest, digest, index.toLong() + 1)
    }
    private val files = ids.map { AttachmentEnvelope(op, it, "sample.txt", "text/plain") }
    private val draft = AttachmentDraft(op, " draft\n🌙 ", files)
    private val receipts = ids.mapIndexed { index, id ->
        AttachmentUploadReceipt(op, id, "ref-$index", id.size, id.sha256)
    }
    private val uncertain = AttachmentDeliveryRecord(
        op, ids, AttachmentDeliveryState.UNCERTAIN, AttachmentFailureCode.UPLOAD_UNCERTAIN, receipts.take(1),
    )

    private fun confirmed(
        stream: String? = "stream",
        uploads: List<AttachmentUploadReceipt> = receipts,
        ordered: List<AttachmentIdentity> = ids.reversed(),
    ) = AttachmentDeliveryRecord(
        op, ids, AttachmentDeliveryState.CONFIRMED, null, uploads,
        AttachmentTurnReference(op, ordered, "turn", stream),
    )

    private fun restored(session: String) =
        (reopen().readDraft(session) as NativeAttachmentCustody.DraftRead.Found).draft

    @Test
    fun twoOwnersRaceAndOnlyTheWinnerCanComplete() {
        val owners = listOf(reopen(), reopen())
        val start = CountDownLatch(1)
        val pool = Executors.newFixedThreadPool(2)
        try {
            val tasks = owners.mapIndexed { index, store ->
                pool.submit<AttachmentDeliveryClaim> {
                    start.await()
                    store.claim(op, if (index == 0) ids else ids.reversed(), "owner-$index")
                }
            }
            start.countDown()
            val results = tasks.map { it.get(10, TimeUnit.SECONDS) }
            val winner = results.filterIsInstance<AttachmentDeliveryClaim.Acquired>().single().claimToken
            assertEquals(1, results.count { it === AttachmentDeliveryClaim.InFlight })
            assertFalse(reopen().release(op, ids, "not-owner"))
            assertThrows(IllegalArgumentException::class.java) { reopen().save(uncertain, "not-owner") }
            assertSame(AttachmentDeliveryClaim.InFlight, reopen().claim(op, ids, winner))
            reopen().save(uncertain, winner)
            val existing = reopen().claim(op, ids.reversed(), "later") as AttachmentDeliveryClaim.Existing
            assertEquals(AttachmentDeliveryState.UNCERTAIN, existing.record.state)
            assertEquals(AttachmentFailureCode.UPLOAD_UNCERTAIN, existing.record.failureCode)
            assertEquals(receipts.take(1), existing.record.uploadReceipts)
            assertFalse(reopen().release(op, ids, winner))
            assertThrows(IllegalArgumentException::class.java) { reopen().save(confirmed(), winner) }
            assertEquals(AttachmentDeliveryState.UNCERTAIN, reopen().load(op, ids)?.state)
        } finally {
            pool.shutdownNow()
        }
    }

    @Test
    fun explicitReleaseAndReconciliationAreKeyScoped() {
        val store: AttachmentDeliveryStore = reopen()
        store.claim(op, ids, "first")
        store.claim(op, ids.take(1), "other")
        assertTrue(reopen().release(op, ids.reversed(), "first"))
        assertTrue(store.claim(op, ids, "second") is AttachmentDeliveryClaim.Acquired)
        assertFalse(store.release(op, ids, "first"))
        store.save(uncertain, "second")
        assertThrows(IllegalArgumentException::class.java) {
            reopen().claim(op, listOf(ids.first().copy(size = 99), ids.last()), "wrong-size")
        }
        assertTrue(store.clear(op, ids))
        assertFalse(store.clear(op, ids))
        assertNull(reopen().load(op, ids))
        assertSame(AttachmentDeliveryClaim.InFlight, store.claim(op, ids.take(1), "later"))
        assertTrue(store.clear(op, ids.take(1)))
    }

    @Test
    fun draftReplacementIsSessionScopedAndDoesNotReleaseDelivery() {
        val store: AttachmentDraftStore = reopen()
        val mutable = files.toMutableList()
        store.save(draft.copy(attachments = mutable))
        mutable.clear()
        assertEquals(draft, restored(op.sessionId))
        val other = AttachmentDraft(op.copy(sessionId = op.sessionId.trim()), "other", emptyList())
        store.save(other)
        reopen().claim(op, ids, "owner")
        store.save(draft.copy(text = "edited"))
        assertFalse(store.clearIfMatches(draft))
        store.save(draft.copy(attachments = files.reversed()))
        assertFalse(store.clearIfMatches(draft))
        val next = AttachmentDraft(op.copy(operationToken = "next"), "new", emptyList())
        store.save(next)
        assertSame(AttachmentDeliveryClaim.InFlight, reopen().claim(op, ids, "other"))
        reopen().save(uncertain, "owner")
        assertFalse(store.clearIfMatches(draft))
        assertTrue(store.clearIfMatches(next))
        assertSame(NativeAttachmentCustody.DraftRead.Missing, reopen().readDraft(op.sessionId))
        assertEquals(other, restored(other.operation.sessionId))
        assertTrue(reopen().claim(op, ids, "again") is AttachmentDeliveryClaim.Existing)
    }

    @Test
    fun confirmedReferencesAndRetentionSurviveSeparateCommits() {
        reopen().claim(op, ids, "owner")
        reopen().save(draft)
        reopen().save(confirmed(), "owner")
        assertTrue(reopen().clearIfMatches(draft))
        val before = requireNotNull(reopen().load(op, ids))
        assertEquals(AttachmentDraftRetention.PRESERVED, before.draftRetention)
        assertEquals(receipts, before.uploadReceipts)
        val ref = requireNotNull(before.turnReference)
        assertEquals(ids.reversed(), ref.identities)
        assertEquals("turn", ref.turnId)
        assertEquals("stream", ref.streamId)
        assertFalse(reopen().markConfirmedDraftRetentionCleared(confirmed(stream = null)))
        assertFalse(reopen().markConfirmedDraftRetentionCleared(confirmed(ordered = ids)))
        val changed = listOf(receipts.first().copy(remoteReference = "changed"), receipts.last())
        assertFalse(reopen().markConfirmedDraftRetentionCleared(confirmed(uploads = changed)))
        assertTrue(reopen().markConfirmedDraftRetentionCleared(confirmed()))
        assertFalse(reopen().markConfirmedDraftRetentionCleared(confirmed()))
        val result = reopen().claim(op, ids, "later") as AttachmentDeliveryClaim.Existing
        assertEquals(AttachmentDraftRetention.CLEARED, result.record.draftRetention)
        assertEquals(receipts, result.record.uploadReceipts)
        assertEquals("turn", result.record.turnReference?.turnId)
    }

    @Test
    fun turnSizeAndOrderSurviveReopenWithoutChangingUploadEvidence() {
        val ordered = listOf(ids.last().copy(size = Long.MAX_VALUE), ids.first())
        val record = confirmed(ordered = ordered)
        reopen().claim(op, ids, "owner")
        reopen().save(record, "owner")
        val restored = reopen().claim(op, ids.reversed(), "later") as AttachmentDeliveryClaim.Existing
        assertEquals(ids, restored.record.identities)
        assertEquals(receipts, restored.record.uploadReceipts)
        assertEquals(ordered, restored.record.turnReference?.identities)
        assertFalse(reopen().markConfirmedDraftRetentionCleared(confirmed()))
        assertEquals(AttachmentDraftRetention.PRESERVED, reopen().load(op, ids)?.draftRetention)
        assertTrue(reopen().markConfirmedDraftRetentionCleared(record))
        val cleared = requireNotNull(reopen().load(op, ids))
        assertEquals(AttachmentDraftRetention.CLEARED, cleared.draftRetention)
        assertEquals(ordered, cleared.turnReference?.identities)
        assertEquals("stream", cleared.turnReference?.streamId)
    }

    @Test
    fun interruptedFirstPublicationCanRetryOnlyBeforeAdmission() {
        val interrupted = NativeAttachmentCustody(folder.root) { _, _ -> throw IOException() }
        val directory = File(folder.root, "attachment-custody")
        val staging = File(directory, "snapshot.bootstrap")
        val state = File(directory, "snapshot")
        assertThrows(IOException::class.java) { interrupted.claim(op, ids, "failed") }
        assertFalse(state.exists())
        assertTrue(staging.isFile)
        assertTrue(staging.delete())
        // Retry from an empty directory, then interrupt again and leave a partial staging file.
        assertThrows(IOException::class.java) { interrupted.claim(op, ids, "failed-again") }
        assertTrue(staging.isFile)
        RandomAccessFile(staging, "rw").use { it.setLength(1) }
        assertTrue(reopen().claim(op, ids, "owner") is AttachmentDeliveryClaim.Acquired)
        assertSame(AttachmentDeliveryClaim.InFlight, reopen().claim(op, ids, "later"))
        // An ordinary orphan after admission must not reset the store.
        assertFalse(staging.exists())
        assertThrows(IOException::class.java) { interrupted.save(confirmed(), "owner") }
        assertTrue(File(directory, "snapshot.next").isFile)
        assertTrue(state.delete())
        assertThrows(Exception::class.java) { reopen().claim(op, ids, "later") }
        assertSame(NativeAttachmentCustody.DraftRead.Unavailable, reopen().readDraft(op.sessionId))
        assertFalse(state.exists())
    }

    @Test
    fun firstPublicationInterruptedAfterRenameResumesWithoutReset() {
        val interrupted = NativeAttachmentCustody(folder.root) { next, target ->
            Files.move(next.toPath(), target.toPath(), ATOMIC_MOVE, REPLACE_EXISTING)
            throw IOException()
        }
        assertThrows(IOException::class.java) { interrupted.claim(op, ids, "failed") }
        val reader = NativeAttachmentCustody(folder.root) { _, _ -> error("unexpected publication") }
        assertSame(NativeAttachmentCustody.DraftRead.Missing, reader.readDraft(op.sessionId))
        assertTrue(reopen().claim(op, ids, "owner") is AttachmentDeliveryClaim.Acquired)
        assertSame(AttachmentDeliveryClaim.InFlight, reopen().claim(op, ids, "later"))
    }

    @Test
    fun lostLockAndSnapshotCannotReplaceOrPromoteAnOrphanedDelivery() {
        val directory = File(folder.root, "attachment-custody")
        val state = File(directory, "snapshot")
        val staging = File(directory, "snapshot.next")
        val lock = File(folder.root, "attachment-custody.lock")
        assertTrue(reopen().claim(op, ids, "owner") is AttachmentDeliveryClaim.Acquired)
        val interrupted = NativeAttachmentCustody(folder.root) { _, _ -> throw IOException() }
        assertThrows(IOException::class.java) { interrupted.save(confirmed(), "owner") }
        val evidence = staging.readBytes()
        assertTrue(evidence.isNotEmpty())
        assertTrue(state.delete())
        assertTrue(lock.delete())
        repeat(2) {
            assertThrows(Exception::class.java) { reopen().claim(op, ids, "later") }
            assertSame(NativeAttachmentCustody.DraftRead.Unavailable, reopen().readDraft(op.sessionId))
            assertThrows(Exception::class.java) { reopen().save(draft) }
            assertTrue(evidence.contentEquals(staging.readBytes()))
            assertFalse(state.exists())
        }
    }

    @Test
    fun existingEmptyDirectoryDoesNotProveFirstUse() {
        assertTrue(reopen().claim(op, ids, "owner") is AttachmentDeliveryClaim.Acquired)
        val state = File(folder.root, "attachment-custody/snapshot")
        assertTrue(state.delete())
        assertTrue(File(folder.root, "attachment-custody.lock").delete())
        assertThrows(Exception::class.java) { reopen().claim(op, ids, "later") }
        assertFalse(state.exists())
    }

    @Test
    fun failedPublicationLeavesTheDurableClaimInPlace() {
        reopen().claim(op, ids, "owner")
        val interrupted = NativeAttachmentCustody(folder.root) { _, _ -> throw IOException() }
        assertThrows(IOException::class.java) { interrupted.save(confirmed(), "owner") }
        assertSame(AttachmentDeliveryClaim.InFlight, reopen().claim(op, ids, "later"))
        assertNull(reopen().load(op, ids))
    }

    @Test
    fun corruptOversizedOrMissingSnapshotCannotAuthorizeAnotherClaim() {
        reopen().claim(op, ids, "owner")
        reopen().save(uncertain, "owner")
        val file = File(folder.root, "attachment-custody/snapshot")
        fun unavailable() {
            assertSame(NativeAttachmentCustody.DraftRead.Unavailable, reopen().readDraft(op.sessionId))
            assertThrows(Exception::class.java) { reopen().claim(op, ids, "later") }
            assertThrows(Exception::class.java) { reopen().save(draft) }
        }
        RandomAccessFile(file, "rw").use { it.writeByte(42) }
        unavailable()
        RandomAccessFile(file, "rw").use { it.setLength(5L * 1024 * 1024) }
        unavailable()
        RandomAccessFile(file, "rw").use { it.setLength(2) }
        unavailable()
        assertTrue(file.delete())
        unavailable()
    }

    @Test
    fun limitsRejectWithoutTruncationOrEviction() {
        val store = reopen()
        store.save(draft)
        store.claim(op, ids, "owner")
        assertThrows(IllegalArgumentException::class.java) { store.save(draft.copy(text = "界".repeat(50000))) }
        assertThrows(IllegalArgumentException::class.java) { store.claim(op, List(33) { ids.first() }, "later") }
        assertThrows(IllegalArgumentException::class.java) {
            store.save(confirmed(stream = "x".repeat(4097)), "owner")
        }
        assertSame(AttachmentDeliveryClaim.InFlight, reopen().claim(op, ids, "later"))
        assertEquals(draft, restored(op.sessionId))
    }
}
