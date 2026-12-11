import json
import tempfile
import unittest
from pathlib import Path

from scripts.payload_identity import (canonical_json_bytes, pair_identity, payload_id,
                                      sha256_bytes, sha256_tree)


class IdentityTests(unittest.TestCase):
    def test_canonical_and_order_independent_tree(self):
        self.assertEqual(canonical_json_bytes({'b': 2, 'a': 1}), b'{"a":1,"b":2}')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / 'b').write_text('two'); (root / 'a').write_text('one')
            first = sha256_tree(root); (root / 'a').touch(); self.assertEqual(first, sha256_tree(root))

    def test_content_sensitivity_and_symlink_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); file = root / 'x'; file.write_text('x'); first = sha256_tree(root)
            file.write_text('y'); self.assertNotEqual(first, sha256_tree(root))
            link = root / 'link'
            try: link.symlink_to(file)
            except (OSError, NotImplementedError): self.skipTest('symlinks unavailable')
            with self.assertRaises(ValueError): sha256_tree(root)

    def test_pair_fields_bind_and_full_digest(self):
        a, b = 'a' * 64, 'b' * 64
        self.assertNotEqual(pair_identity(a, b), pair_identity(b, a))
        payload = {'manifest_version': '1', 'runtime_digest': a, 'webui_digest': b}
        self.assertEqual(payload_id(payload), sha256_bytes(canonical_json_bytes(payload)))
        with self.assertRaises(ValueError): payload_id({'runtime_digest': a, 'webui_digest': b})

    def test_secret_and_malformed_values_rejected(self):
        with self.assertRaises(ValueError): canonical_json_bytes({'api_token': 'x'})
        with self.assertRaises(ValueError): payload_id({'manifest_version': '1', 'runtime_digest': 'bad', 'webui_digest': 'b' * 64})


if __name__ == '__main__':
    unittest.main()
