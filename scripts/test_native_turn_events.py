"""Source contracts only; the behavioral cases live in NativeTurnEventsTest.kt."""

import re
import unittest
from pathlib import Path


SRC = Path(__file__).resolve().parents[1] / "android/app/src"
UI = Path("java/io/github/hermesandroid/ui")


def source(tree: str, name: str) -> str:
    text = (SRC / tree / UI / name).read_text(encoding="utf-8")
    return re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)


class NativeTurnSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.code = source("main", "NativeTurnEvents.kt")
        cls.tests = source("test", "NativeTurnEventsTest.kt")
        cls.reducer = " ".join(cls.code.split("fun reduce(", 1)[1].split())

    def test_internal_reducer_uses_existing_presentation_types_only(self) -> None:
        self.assertNotRegex(self.code, r"(?m)^\s*import\s|\b(?:SendSucceeded|HermesFeaturePort|HermesUiRepository)\b")
        self.assertIn("internal sealed interface NativeTurnEvent", self.code)
        self.assertIn("val assistant: MessageState", self.code)
        self.assertEqual(self.code.count("MessageState("), 1)
        self.assertIn('MessageState(messageId, MessageRole.ASSISTANT, "", MessageStatus.PENDING)', self.code)
        self.assertNotRegex(self.reducer, r"\b(?:id|role|owner)\s*=(?!=)")

    def test_owner_and_replay_checks_precede_changes(self) -> None:
        owner = self.code.split("data class NativeTurnOwner(", 1)[1].split(")", 1)[0]
        for field in ("val fence: SessionFence", "val operationToken: String", "val streamOwner: String"):
            self.assertIn(field, owner)
        self.assertIn("if (source != owner || !running) return this return when (event)", self.reducer)
        self.assertIn("private val lastOrdinal: Long", self.code)
        self.assertIn("if (event.ordinal <= lastOrdinal) return this copy( lastOrdinal = event.ordinal", self.reducer)
        self.assertIn("text = assistant.text + event.text", self.reducer)

    def test_only_definitive_outcomes_end_running(self) -> None:
        self.assertIn("assistant.status == MessageStatus.PENDING || assistant.status == MessageStatus.STREAMING", self.code)
        self.assertIn("running && stopUncertain -> SessionStatus.STOPPING", self.code)
        branches = dict(re.findall(
            r"(?:is )?NativeTurnEvent\.(\w+) -> (.*?)(?= (?:is )?NativeTurnEvent\.| } } private fun)",
            self.reducer,
        ))
        for event, status in (("Accepted", "STREAMING"), ("Delta", "STREAMING"), ("Done", "STREAMING"),
                              ("Completed", "COMPLETE"), ("Failed", "FAILED"), ("Interrupted", "STOPPED")):
            with self.subTest(event=event):
                self.assertEqual(re.findall(r"MessageStatus\.(STREAMING|COMPLETE|FAILED|STOPPED)\b", branches[event]), [status])
        self.assertEqual(branches["StopUncertain"], "copy(stopUncertain = true)")
        for event in ("Done", "Completed"):
            self.assertIn("withSnapshot(", branches[event])
        self.assertIn("text = assistant.text.ifEmpty { fallbackText }", self.reducer)

    def test_synthetic_cases_exercise_production_types(self) -> None:
        self.assertIn("NativeTurn.pending(", self.tests)
        self.assertNotRegex(self.tests, r"\bfun\s+reduce\b|@Ignore\b")
        for event in ("Accepted", "Delta", "Done", "StopUncertain", "Completed", "Failed", "Interrupted"):
            self.assertIn(f".reduce(owner, NativeTurnEvent.{event}", self.tests)
        self.assertIn('assertEquals("haha", second.assistant.text)', self.tests)
        self.assertIn("assertSame(current, current.reduce(owner, late))", self.tests)


if __name__ == "__main__":
    unittest.main()
