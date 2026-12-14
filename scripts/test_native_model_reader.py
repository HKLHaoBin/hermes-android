"""Source contracts only. Never start Android, issue HTTP, or simulate the Kotlin projection."""
import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "android/app/src"
PACKAGE = "java/io/github/hermesandroid"
MAIN = SRC / "main" / PACKAGE
READER = (MAIN / "NativeModelReader.kt").read_text(encoding="utf-8")
SESSION = (MAIN / "NativeSessionReader.kt").read_text(encoding="utf-8")
TEST = (SRC / "test" / PACKAGE / "NativeModelReaderTest.kt").read_text(encoding="utf-8")
BINDING = SESSION.split("internal fun readModelInventory(", 1)[1].split("\n    }\n", 1)[0]


class NativeModelReaderSourceTest(unittest.TestCase):
    def test_typed_worker_and_fixed_transport_boundary(self):
        self.assertIn("private val sessions: NativeSessionReader", READER)
        self.assertRegex(READER, r"@WorkerThread\s+fun readModels\(intent: ReadSessionIntent\): "
                                 r"NativeModelReadResult = sessions.readModelInventory\(intent\)")
        self.assertRegex(SESSION, r"@WorkerThread\s+internal fun readModelInventory\(intent: ReadSessionIntent\): "
                                  r"NativeModelReadResult = read\(")
        for variant in ("Loaded", "Failed"):
            self.assertIn(f"NativeModelReadResult.{variant}(intent.fence, intent.operationToken,", BINDING)
        self.assertIn("val models: ModelInventoryState", READER)
        self.assertIn("val error: HermesFeatureError", READER)
        for marker in ("private fun <T> read(", "private fun get(", "private fun fetch(", "private class Request("):
            self.assertIn(marker, SESSION)
        for forbidden in ("/api/", "URL", "->", "Http", "WebView", "@Composable", "SessionReadSucceeded",
                          "SessionReadSnapshot", "HermesRuntime", "Log.", "println(", "ModelOption("):
            self.assertNotIn(forbidden, READER)

    def test_both_gets_share_one_fenced_request_in_order(self):
        metadata = "/api/session?session_id=$encoded&messages=0"
        job = (MAIN / "AgentJobClient.kt").read_text(encoding="utf-8")
        self.assertIn(f'request("GET", "{metadata}")', job)
        self.assertEqual(re.findall(r'\bget\(([^)]+)\)', BINDING),
                         [f'"{metadata}", request', '"/api/models", request'])
        order = ["validId(intent.sessionId)", 'URLEncoder.encode(id, "UTF-8")', metadata,
                 "selectedSession(root, id)", "NativeModelReader.selection(", "requireCurrent()",
                 'get("/api/models", request)', 'match(catalog.identity(), id)',
                 "NativeModelCatalog.project(catalog)", "require(inventory.error == null)",
                 "NativeModelReadResult.Loaded(", "inventory.copy(currentModel = current)"]
        positions = [BINDING.index(marker) for marker in order]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(BINDING.count("NativeModelCatalog.project("), 1)
        self.assertRegex(SESSION, r'requireCurrent\(\)\s+val result = project\(request\)\s+requireCurrent\(\)')
        self.assertRegex(SESSION, r'requireCurrent\(\)\s+request.remaining\(\)\s+check\(connection.responseCode')
        selection = SESSION.split("private fun selectedSession(", 1)[1].split("\n    }\n", 1)[0]
        for marker in ('match(root.identity(), id)', 'root["session"].record()', 'match(session.identity(), id)'):
            self.assertIn(marker, selection)

    def test_identity_and_disclosure_guards(self):
        mapper = (MAIN / "NativeModelCatalog.kt").read_text(encoding="utf-8")
        for field, key in (("model", "MODEL"), ("modelProvider", "PROVIDER"), ("provider", "PROVIDER")):
            limit, = re.findall(rf'const val MAX_{key} = (\d+)', mapper)
            self.assertIn(f"identity({field}, {limit})", READER)
        for marker in ("primary == null || alias == null || primary == alias", "it.isISOControl()",
                       "id?.let { ModelRef(modelId = it, providerId = primary) }"):
            self.assertIn(marker, READER)
        for marker in ('session.text("model")', 'session.text("model_provider")', 'session.text("provider")',
                       'safe(option.ref.modelId)', 'safe(requireNotNull(option.ref.providerId))', 'safe(option.displayName)'):
            self.assertIn(marker, BINDING)
        for forbidden in ("firstOrNull", "defaultModel", "substringAfter", "thinkingLength", "ModelOption(", "catch ("):
            self.assertNotIn(forbidden, READER + BINDING)

    def test_legacy_provider_only_when_canonical_key_is_absent(self):
        self.assertIn('val alias = session.text("provider")', BINDING)
        self.assertIn('val selectedProvider = if ("model_provider" in session) session.text("model_provider") else alias',
                      BINDING)
        self.assertIn('NativeModelReader.selection(session.text("model"), selectedProvider, alias)', BINDING)
        self.assertNotIn('primary ?: alias', READER)
        body = TEST.split('fun onlyOmittedCanonicalProviderAdmitsLegacyAlias()', 1)[1].split('@Test', 1)[0]
        for marker in ('read(SESSION.replace(canonical, alias))', 'ModelRef("shared", "a"), legacy.models.currentModel',
                       r'listOf("null", "\"\"", "\"   \"")', r'\"model_provider\":$value,$alias', 'read(mixed)',
                       'legacy.models.copy(currentModel = ModelRef("shared")), result.models',
                       'failed(read(SESSION.replace(canonical, "$canonical,$alias")), 1)'):
            self.assertIn(marker, body)

    def test_synthetic_fixtures_exercise_production_reader(self):
        self.assertIn('NativeSessionReader(admitted, { live }, timeout)', TEST)
        self.assertIn('NativeModelReader(sessions).readModels(intent)', TEST)
        self.assertIn('assertSame(intent.fence, result.fence)', TEST)
        self.assertIn('assertEquals(intent.operationToken, result.operationToken)', TEST)
        self.assertNotRegex(TEST, r'\b(class NativeModelReader\b|fun readModels\(|NativeModelCatalog.project\()')
        for name in ("readsOrderedAuthenticatedRoutesAndKeepsProviderScopedSelection",
                     "onlyOmittedCanonicalProviderAdmitsLegacyAlias",
                     "missingAndNonmemberSelectionsNeverFallBackToInventory", "wrongOrAmbiguousMetadataStopsBeforeCatalog",
                     "invalidOrFailedCatalogNeverReturnsPartialState", "runtimeIsFencedBeforeBetweenAndAfterReads",
                     "blockedCatalogDisconnectCannotReturnLateSuccess"):
            self.assertRegex(TEST, rf"@Test\s+fun {name}\(\)")
            self.assertIn("read(", TEST.split(f"fun {name}()", 1)[1].split("@Test", 1)[0])
        fixtures = {key: json.loads(body) for key, body in re.findall(r'const val (\w+) = """(.*?)"""', TEST, re.S)}
        current = fixtures["SESSION"]["session"]
        catalog = fixtures["CATALOG"]
        first, second = catalog["groups"]
        self.assertEqual(first["models"], second["models"])
        self.assertNotEqual(first["provider_id"], second["provider_id"])
        self.assertEqual(current["model_provider"], second["provider_id"])
        self.assertEqual(catalog["active_provider"], first["provider_id"])
        self.assertEqual(current["model"], catalog["default_model"])


if __name__ == "__main__":
    unittest.main()
