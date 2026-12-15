"""Static wiring guards only; byte-level behavior belongs to the Kotlin fixtures."""
from pathlib import Path
import unittest


SRC = Path(__file__).resolve().parents[1] / 'android/app/src'
PACKAGE = Path('java/io/github/hermesandroid')
CODEC = (SRC / 'main' / PACKAGE / 'NativeAttachmentCodec.kt').read_text(encoding='utf-8')
FIXTURES = (SRC / 'test' / PACKAGE / 'NativeAttachmentCodecTest.kt').read_text(encoding='utf-8')
ADAPTER = (SRC / 'main' / PACKAGE / 'AttachmentCapabilityAdapter.kt').read_text(encoding='utf-8')


class NativeAttachmentCodecGuard(unittest.TestCase):
    def test_body_uses_the_prepared_snapshot_not_a_second_source(self):
        upload = CODEC.split('fun upload(', 1)[1].split('internal fun multipart(', 1)[0]
        self.assertIn('prepared: PreparedAttachment', upload)
        self.assertIn('multipart(operation, prepared.envelope, prepared.bytes())', upload)
        self.assertEqual(CODEC.count('prepared.bytes()'), 1)
        core = CODEC.split('internal fun multipart(', 1)[1].split('private fun envelope(', 1)[0]
        for marker in ('envelope(operation, attachment)', 'bytes.size.toLong() == identity.size',
                       'marker in it', 'overhead <= 8192', 'bytes.copyInto(body, prefix.size)',
                       'containsMarker(body, prefix.size', 'digest.update(body, prefix.size, bytes.size)',
                       'digest.digest().toHexString() == identity.sha256'):
            self.assertLess(core.index(marker), core.index('return Encoded<AttachmentUploadResult>'))
        self.assertIn('framed.encodeToByteArray().size <= 6144', CODEC)
        self.assertIn('fun body(): ByteArray = bytes.copyOf()', CODEC)

    def test_bound_typed_decisions_and_adapter_uncertainty(self):
        preflight = CODEC.split('fun preflight(', 1)[1].split('fun upload(', 1)[0]
        for marker in ('count in 1..20', 'snapshot.map { envelope(operation, it) }',
                       'distinct().size == count', 'body.size.toLong() <= preflightLimit',
                       'http == 200 && reply == fields + ("status" to "supported")',
                       'AttachmentCapabilityResult.Supported(operation, snapshot)',
                       'else -> throw IllegalStateException'):
            self.assertIn(marker, preflight)
        self.assertIn('transport.preflight(draft.operation, draft.attachments)', ADAPTER)
        self.assertIn('AttachmentDeliveryState.UNCERTAIN, AttachmentFailureCode.PREFLIGHT_UNCERTAIN', ADAPTER)
        for marker in ('"envelope" to row', '"confirmed_size" to identity.size',
                       '"confirmed_sha256" to identity.sha256', 'REFERENCE.matches(reference)',
                       'reply == expected + ("remote_reference" to reference)',
                       'AttachmentUploadReceipt(operation, identity, reference, identity.size, identity.sha256)',
                       'else -> AttachmentUploadResult.Uncertain()', 'reply == mapOf("status" to "rejected")',
                       'http == 503 && reply == mapOf("status" to "unsupported")'):
            self.assertIn(marker, CODEC)

    def test_bounded_strict_decoder_is_on_the_request_path(self):
        self.assertIn('interpret(httpStatus, parseReply(response))', CODEC)
        self.assertLess(CODEC.index('bytes.size !in 1..MAX_RESPONSE_BYTES'),
                        CODEC.index('ReplyReader(bytes.decodeToString(throwOnInvalidSequence = true)).parse()'))
        for marker in ('pos == text.length', 'key !in result', 'rows.size < 20', 'fields(root = false)',
                       'result.size < 8', 'text.substring(start, pos).toLong()', 'canEncode(it)'):
            self.assertIn(marker, CODEC)

    def test_codec_stays_below_transport_and_ui(self):
        for forbidden in ('import android.', 'import androidx.', 'java.net.', 'java.io.', 'org.json',
                          'SessionJson(', 'sourceUri', 'openStream(', 'AttachmentTransport', 'submitTurn',
                          'AttachmentDeliveryResult', 'clearIfMatches', 'println(', 'Log.', 'Base64'):
            self.assertNotIn(forbidden, CODEC)

    def test_fixtures_call_production_code(self):
        for case in ('canonicalPreflightBindsAnOrderedSnapshot', 'printableUtf8AndEscapedEchoAreExact',
                     'rejectInvalidScopeMetadataAndBudgetsBeforeDispatch', 'exactFourPartBodyPreservesEmptyAndBinaryBytes',
                     'collisionsAndChangedPreparedBytesCannotSlipThrough', 'onlyExactConfirmedReceiptMatches',
                     'exactDenialsOnlyAndNoGuessingAfterDispatch'):
            self.assertIn('@Test fun ' + case + '()', FIXTURES)
        for call in ('codec.preflight(', 'codec.multipart(', 'request.decode(', 'assertArrayEquals(expected, request.body())'):
            self.assertIn(call, FIXTURES)


if __name__ == '__main__':
    unittest.main()
