#!/usr/bin/env python3
"""Issue #77 source guard only. Kotlin owns all behavioral assertions."""

import re
import unittest
from pathlib import Path


SRC = Path(__file__).resolve().parents[1] / "android/app/src"
PACKAGE = Path("java/io/github/hermesandroid")


def kotlin(path):
    text = path.read_text(encoding="utf-8")
    return re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.S)


class NativeReasoningOptionsSourceTest(unittest.TestCase):
    def test_pure_projection_boundary(self):
        source = kotlin(SRC / "main" / PACKAGE / "NativeReasoningOptions.kt")
        self.assertIn("internal object NativeReasoningOptions", source)
        self.assertEqual(set(re.findall(r"^import (\S+)", source, re.M)), {
            "io.github.hermesandroid.ui.ModelInventoryState",
            "io.github.hermesandroid.ui.ModelRef",
            "io.github.hermesandroid.ui.ThinkingLength",
            "java.util.Collections",
        })
        for name, result in (("project", "Projection"), ("resolve", "Request?"), ("confirm", "Confirmation")):
            self.assertRegex(source, rf"\bfun {name}\([^)]*\): {re.escape(result)}\s")
        for marker in (
            'status["supports_reasoning_effort"]', 'status["supported_efforts"]', 'get("reasoning_effort")',
            "requested == selected", "requested.providerId != null", "supportedThinkingLengths = next",
            "Current.Unknown", "Current.Unavailable", "Confirmation.MISMATCH", "Confirmation.WRONG_MODEL",
        ):
            self.assertIn(marker, source)
        self.assertNotRegex(source, r"supports_thinking_toggle|show_reasoning|java\.(?:io|net)\.|\bandroidx?\.")

    def test_late_reply_preserves_independent_selection_fixture(self):
        source = kotlin(SRC / "main" / PACKAGE / "NativeReasoningOptions.kt")
        self.assertIn("requested == selected && option.ref == selected -> choices", source)
        self.assertIn("prior is ProjectedChoices -> emptySet()", source)
        tests = kotlin(SRC / "test" / PACKAGE / "NativeReasoningOptionsTest.kt")
        body = tests.partition("fun modelChangeDropsOldEnrichmentEvenOnLateReply() {")[2].partition("\n    }")[0]
        for marker in (
            "val independent = previous.copy(currentModel = other.ref)",
            "val stale = NativeReasoningOptions.project(independent, second,",
            "assertEquals(independent.copy(availableModels = base.availableModels), stale.inventory)",
            "assertEquals(setOf(MEDIUM), stale.inventory.availableModels.last().supportedThinkingLengths)",
            "assertTrue(stale.choices.isEmpty())",
            "assertNull(NativeReasoningOptions.resolve(other.ref, stale, MEDIUM))",
            "val unsupported = NativeReasoningOptions.project(independent, other.ref,",
            "assertTrue(unsupported.inventory.availableModels.last().supportedThinkingLengths.isEmpty())",
        ):
            self.assertIn(marker, body)

    def test_kotlin_cases_exercise_the_production_api(self):
        tests = kotlin(SRC / "test" / PACKAGE / "NativeReasoningOptionsTest.kt")
        self.assertNotRegex(tests, r"\b(?:object|class|val|typealias)\s+NativeReasoningOptions\b")
        self.assertNotRegex(tests, r"\bfun\s+(?:\w+\.)?(?:project|resolve|confirm)\s*\(")
        cases = {
            "onlyExactProviderGetsTheAdvertisedSubset": ("resolve",),
            "missingAmbiguousOrDifferentIdentityCannotGrantSupport": ("resolve",),
            "unavailableToggleOnlyOrMalformedStatusInvalidatesPreviousChoices": ("resolve",),
            "modelChangeDropsOldEnrichmentEvenOnLateReply": ("resolve",),
            "unknownCurrentIsNotRoundedOrMistakenForClear": ("resolve", "confirm"),
            "exactReadbackRequiredForSetAndClear": ("resolve", "confirm"),
        }
        for name, calls in cases.items():
            with self.subTest(case=name):
                case = re.search(rf"@Test\s+fun {name}\(\) \{{(.*?)\n    \}}", tests, re.S)
                if case is None:
                    self.fail(f"Missing Kotlin fixture: {name}")
                body = case.group(1)
                self.assertIn("assertEquals(", body)
                for method in ("project", *calls):
                    self.assertIn(f"NativeReasoningOptions.{method}(", body)


if __name__ == "__main__":
    unittest.main()
