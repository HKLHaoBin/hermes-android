#!/usr/bin/env python3
"""Static boundary guard for #65. Behavioral fixtures live in Kotlin, not here."""

import re
import unittest
from pathlib import Path


SRC = Path(__file__).resolve().parents[1] / "android/app/src"
PACKAGE = Path("java/io/github/hermesandroid")
MAPPER = SRC / "main" / PACKAGE / "NativeModelCatalog.kt"
FIXTURES = SRC / "test" / PACKAGE / "NativeModelCatalogTest.kt"


class NativeModelCatalogSourceTest(unittest.TestCase):
    def test_projection_uses_existing_types_and_only_catalog_evidence(self):
        source = MAPPER.read_text(encoding="utf-8")
        imports = set(re.findall(r"^import (\S+)", source, re.MULTILINE))
        self.assertEqual(imports, {
            "io.github.hermesandroid.ui.ModelInventoryState",
            "io.github.hermesandroid.ui.ModelOption",
            "io.github.hermesandroid.ui.ModelRef",
            "java.util.Collections",
        })
        for marker in (
            'catalog["groups"] as? List<*> ?: return malformed',
            'catalog["active_provider"]', 'catalog["default_model"]',
            'text(group["provider_id"], MAX_PROVIDER)', 'group["models"] as? List<*>',
            'text(model["id"], MAX_MODEL)', 'text(model["label"], MAX_LABEL)',
            'groups.size > MAX_GROUPS', 'models.size > MAX_OPTIONS - options.size',
            'value.length !in 1..limit', 'ModelRef(modelId = id, providerId = provider)',
            'char.isLowSurrogate()', 'char.isHighSurrogate()', '!value[index].isLowSurrogate()',
            'if (!identities.add(ref)) return duplicate',
            'ModelOption(ref = ref, displayName = label)',
            'if (provider == active && id == default) defaultRef = ref',
            'availableModels = Collections.unmodifiableList(options)', 'defaultModel = defaultRef',
        ):
            self.assertIn(marker, source)
        self.assertNotRegex(source, r"\b(currentModel|supportedThinkingLengths|thinkingLength|ThinkingLength)\b")
        self.assertNotRegex(source, r"\.(substring\w*|split|trim|lowercase|uppercase|take)\(")
        errors = re.findall(r"\berror\s*=\s*([^\n)]+)", source)
        self.assertEqual(3, len(set(errors)))
        for error in errors:
            self.assertRegex(error, r'^"[^"$]+"$')

    def test_contract_fixtures_call_production_projection(self):
        tests = FIXTURES.read_text(encoding="utf-8")
        self.assertNotRegex(tests, r"\b(?:class|object)\s+NativeModelCatalog\b|\bfun\s+project\(")
        for case in (
            "sameNameAndLabelRemainProviderScoped",
            "prefixedWireIdIsOpaqueAndDoesNotProveThinkingSupport",
            "absentOrUnprovenDefaultDoesNotInvalidateOptions",
            "validEmptyIsNotMalformedOrPartialInventory",
            "unpairedSurrogatesRejectTheWholeCatalogEvenForMatchingDefaults",
            "validSurrogatePairsPreserveOpaqueIdentityAndLabel",
            "duplicateIdentityRejectsTheWholeCatalogEvenAcrossGroups",
            "inputAndOutputMutationCannotChangeSnapshot",
            "rejectsOversizeFieldsAndAggregateCountsWithoutEchoOrTruncation",
        ):
            with self.subTest(case=case):
                signature = f"@Test\n    fun {case}() {{"
                self.assertIn(signature, tests)
                body = tests.split(signature, 1)[1].split("\n    }", 1)[0]
                self.assertIn("NativeModelCatalog.project(", body)
                self.assertIn("assertEquals(", body)


if __name__ == "__main__":
    unittest.main()
