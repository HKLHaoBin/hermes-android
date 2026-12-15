"""Source guards only. Behavioral coverage belongs to NativeAttachmentCustodyTest."""
from pathlib import Path
import re
import unittest


SRC = Path(__file__).resolve().parents[1] / 'android/app/src'
PACKAGE = 'java/io/github/hermesandroid'
MAIN = SRC / 'main' / PACKAGE
STORE = (MAIN / 'NativeAttachmentCustody.kt').read_text(encoding='utf-8')
ADAPTER = (MAIN / 'AttachmentCapabilityAdapter.kt').read_text(encoding='utf-8')
FIXTURES = (SRC / 'test' / PACKAGE / 'NativeAttachmentCustodyTest.kt').read_text(encoding='utf-8')


class NativeAttachmentCustodySource(unittest.TestCase):
    def test_both_injected_contracts_are_implemented(self):
        self.assertRegex(STORE, r'class NativeAttachmentCustody\b[^{]+:\s*AttachmentDraftStore,\s*AttachmentDeliveryStore\s*\{')
        pattern = r'fun\s+\w+\([^)]*\)(?:: [\w?]+)?'
        expected = []
        for slot, name in (('draftStore', 'AttachmentDraftStore'), ('deliveryStore', 'AttachmentDeliveryStore')):
            self.assertIn(f'private val {slot}: {name}', ADAPTER)
            interface = ADAPTER.split(f'interface {name} {{', 1)[1].split('\n}', 1)[0]
            expected.extend(re.findall(pattern, interface))
        actual = re.findall(r'override\s+(' + pattern + r')', STORE)
        self.assertEqual(len(expected), 8)
        self.assertCountEqual([' '.join(s.split()) for s in expected], [' '.join(s.split()) for s in actual])
        self.assertIn('fun readDraft(sessionId: String): DraftRead', STORE)
        self.assertIn('DraftRead.Unavailable', STORE)

    def test_private_metadata_only(self):
        self.assertIn('context.noBackupFilesDir', STORE)
        self.assertNotRegex(STORE, r'PreparedAttachment|ContentResolver|android\.net|androidx\.compose|'
                                   r'AttachmentTransport|WebView|SharedPreferences|InMemoryAttachment|'
                                   r'getExternal|cacheDir|ObjectInputStream|println\(|Log\.')
        for cap in ('MAX_DRAFTS', 'MAX_SLOTS', 'MAX_ITEMS', 'FIELD_BYTES', 'TEXT_BYTES', 'BODY_BYTES'):
            self.assertRegex(STORE, rf'private const val {cap} = [1-9]')
        self.assertIn('MessageDigest.isEqual', STORE)
        self.assertIn('throwOnInvalidSequence = true', STORE)

    def test_read_modify_publish_under_stable_lock(self):
        transaction = STORE.split('private fun <T> transaction', 1)[1].split('private fun commit', 1)[0]
        order = [transaction.index(marker) for marker in (
            'synchronized(processLock)', 'guard.channel.lock()', 'decode(state)',
            'snapshot.action()', 'if (snapshot.dirty) commit(snapshot)',
        )]
        self.assertEqual(sorted(order), order)
        self.assertNotIn('catch', transaction)
        self.assertIn('Os.rename(next.path, target.path)', STORE)
        self.assertLess(STORE.index('output.fd.sync()'), STORE.index('publish(next, state)'))
        self.assertIn('Os.fsync(fd)', STORE)

    def test_turn_size_is_independent_of_upload_size(self):
        writer = STORE.split('record.turnReference?.let { turn ->', 1)[1].split('text(turn.turnId)', 1)[0]
        reader = STORE.split('val turn = if (state == AttachmentDeliveryState.CONFIRMED)', 1)[1].split('AttachmentTurnReference(', 1)[0]
        self.assertIn('ids.indexOfFirst { it.key == id.key }', writer)
        self.assertIn('if (ids[index].size == id.size) { writeInt(index) } else { '
                      'writeInt(-1) writeInt(index) writeLong(id.size)', ' '.join(writer.split()))
        self.assertIn('-1 -> ids[count(ids.lastIndex)].copy(size = readLong())', reader)
        self.assertIn('in ids.indices -> ids[index]', reader)
        self.assertIn('ref.identities != turn.identities', STORE)

    def test_first_publication_retry_is_before_admission_only(self):
        transaction = STORE.split('private fun <T> transaction', 1)[1].split('private fun commit', 1)[0]
        bootstrap, admission = transaction.split('decode(state)', 1)
        self.assertIn('check(guard.readInt() == BOOTSTRAPPING)', bootstrap)
        self.assertIn('check(guard.read() == 1)', bootstrap)
        self.assertIn('const val BOOTSTRAPPING = 0x01494E49', STORE)
        self.assertIn('check(entries.singleOrNull() == state.name)', bootstrap)
        self.assertIn('check(snapshot.drafts.isEmpty() && snapshot.slots.isEmpty())', admission)
        markers = ['guard.channel.lock()', 'when (guard.length())', 'check(stores.isEmpty())',
                   'guard.writeInt(BOOTSTRAPPING)', 'guard.fd.sync()', 'if (initializing)', 'directory.list()',
                   'entries.all { it == BOOTSTRAP_STAGE }', 'commit(Snapshot(), bootstrap = true)',
                   'decode(state)', 'guard.setLength(1L)', 'snapshot.action()']
        positions = [transaction.index(marker) for marker in markers]
        self.assertEqual(sorted(positions), positions)
        self.assertLess(admission.index('guard.fd.sync()'), admission.index('snapshot.action()'))
        self.assertEqual(transaction.count('commit(Snapshot()'), 1)

    def test_recreated_guard_cannot_reclassify_ordinary_staging(self):
        bootstrap = STORE.split('guard.channel.lock().use {', 1)[1].split('decode(state)', 1)[0]
        self.assertNotIn('entries.all { it == "snapshot.next" }', bootstrap)
        self.assertIn('checkNotNull(root.list { _, name -> name == directory.name })', bootstrap)
        self.assertIn('const val BOOTSTRAP_STAGE = "snapshot.bootstrap"', STORE)
        self.assertIn('if (bootstrap) BOOTSTRAP_STAGE else "snapshot.next"', STORE)
        self.assertIn('assertTrue(lock.delete())', FIXTURES)
        self.assertIn('assertTrue(evidence.contentEquals(staging.readBytes()))', FIXTURES)

    def test_real_store_fixtures_present_not_executed(self):
        self.assertIn('NativeAttachmentCustody(folder.root)', FIXTURES)
        self.assertNotIn('InMemoryAttachmentDeliveryStore', FIXTURES)
        for case in (
            'twoOwnersRaceAndOnlyTheWinnerCanComplete',
            'explicitReleaseAndReconciliationAreKeyScoped',
            'draftReplacementIsSessionScopedAndDoesNotReleaseDelivery',
            'confirmedReferencesAndRetentionSurviveSeparateCommits',
            'turnSizeAndOrderSurviveReopenWithoutChangingUploadEvidence',
            'interruptedFirstPublicationCanRetryOnlyBeforeAdmission',
            'firstPublicationInterruptedAfterRenameResumesWithoutReset',
            'lostLockAndSnapshotCannotReplaceOrPromoteAnOrphanedDelivery',
            'existingEmptyDirectoryDoesNotProveFirstUse',
            'failedPublicationLeavesTheDurableClaimInPlace',
            'corruptOversizedOrMissingSnapshotCannotAuthorizeAnotherClaim',
            'limitsRejectWithoutTruncationOrEviction',
        ):
            self.assertIn(f'fun {case}()', FIXTURES)


if __name__ == '__main__':
    unittest.main()
