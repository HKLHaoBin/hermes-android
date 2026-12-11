import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from scripts.payload_identity import (canonical_json_bytes, pair_identity, payload_id,
                                      sha256_bytes, sha256_tree)


class IdentityTests(unittest.TestCase):
    @staticmethod
    def _payload():
        return {
            'manifest_version': '1',
            'runtime_digest': 'a' * 64,
            'webui_digest': 'b' * 64,
            'package_identity': {'package': 'hermes-agent', 'version': '1'},
            'compatibility_identity': {'schema_version': 1, 'webui_resolution': 'locked'},
            'webui_lock_identity': {'lock_version': 1, 'resolution': 'disabled'},
        }

    def test_lock_and_compatibility_bind_the_same_pinned_webui(self):
        root = Path(__file__).resolve().parents[1]
        lock = json.loads((root / 'webui.lock.json').read_text(encoding='utf-8'))
        compatibility = json.loads((root / 'compatibility.json').read_text(encoding='utf-8'))
        expected = {
            'repository': 'nesquena/hermes-webui',
            'commit': '21426ee7ffcd620f5e9d53401ee21c4c6dbb9c9d',
        }
        for metadata in (lock, compatibility):
            self.assertEqual({key: metadata.get(key) for key in expected}, expected)
        self.assertEqual(lock['repository'], compatibility['repository'])
        self.assertEqual(lock['commit'], compatibility['commit'])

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
        payload = self._payload()
        original = dict(payload)
        self.assertEqual(payload_id(payload), sha256_bytes(canonical_json_bytes(payload)))
        self.assertEqual(payload, original)
        for field in ('manifest_version', 'runtime_digest', 'webui_digest',
                      'package_identity', 'compatibility_identity', 'webui_lock_identity'):
            changed = dict(payload)
            if field == 'runtime_digest':
                changed[field] = 'c' * 64
            elif field == 'webui_digest':
                changed[field] = 'd' * 64
            elif field == 'manifest_version':
                changed[field] = '2'
            else:
                changed[field] = {**payload[field], 'changed': True}
            self.assertNotEqual(payload_id(payload), payload_id(changed), field)
        with self.assertRaises(ValueError): payload_id({'runtime_digest': a, 'webui_digest': b})

    def test_required_identity_dimensions_are_objects(self):
        payload = self._payload()
        for field in ('package_identity', 'compatibility_identity', 'webui_lock_identity'):
            for invalid in (None, '', [], {}):
                changed = dict(payload); changed[field] = invalid
                with self.subTest(field=field, invalid=invalid), self.assertRaises(ValueError):
                    payload_id(changed)
        for invalid in ('', '   ', None, 1):
            changed = dict(payload); changed['manifest_version'] = invalid
            with self.subTest(manifest_version=invalid), self.assertRaises(ValueError):
                payload_id(changed)
        for field in ('package_identity', 'compatibility_identity', 'webui_lock_identity'):
            changed = dict(payload); changed[field] = {'value': ' '}
            with self.subTest(empty_value=field), self.assertRaises(ValueError):
                payload_id(changed)

    def test_digest_case_is_canonicalized_before_hashing(self):
        lower = self._payload()
        upper = dict(lower)
        upper['runtime_digest'] = lower['runtime_digest'].upper()
        upper['webui_digest'] = lower['webui_digest'].upper()
        self.assertEqual(payload_id(lower), payload_id(upper))
        upper['runtime_digest'] = 'not-a-digest'
        with self.assertRaises(ValueError): payload_id(upper)

    def test_secret_and_malformed_values_rejected(self):
        with self.assertRaises(ValueError): canonical_json_bytes({'api_token': 'x'})
        for scalar in ('api_key=abc', 'token: abc', 'password=abc', '-----BEGIN PRIVATE KEY-----'):
            with self.subTest(scalar=scalar), self.assertRaises(ValueError):
                canonical_json_bytes({'nested': [scalar]})
        for neutral in ('tokenized', 'ordinary secretive wording', '0' * 64, '1.2.3'):
            canonical_json_bytes({'value': neutral})
        with self.assertRaises(ValueError):
            bad = self._payload(); bad['runtime_digest'] = 'bad'; payload_id(bad)

    def test_tree_traversal_errors_fail_closed(self):
        def failing_walk(*args, **kwargs):
            kwargs['onerror'](OSError('enumeration denied'))
            return iter(())

        with tempfile.TemporaryDirectory() as tmp, mock.patch('scripts.payload_identity.os.walk', failing_walk):
            with self.assertRaisesRegex(ValueError, '^tree traversal failed$'):
                sha256_tree(tmp)


if __name__ == '__main__':
    unittest.main()
