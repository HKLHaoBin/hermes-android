"""Static guard for the real picker viewport and its two chat layout paths."""
from pathlib import Path
import re
import unittest

CHAT = Path(__file__).resolve().parents[1] / 'android/app/src/main/java/io/github/hermesandroid/ui/chat'


class ModelPickerLayout(unittest.TestCase):
    def test_only_expanded_inventory_scrolls_with_a_finite_outer_cap(self):
        controls = (CHAT / 'HermesModelControls.kt').read_text(encoding='utf-8')
        header, expanded = controls.split('if (expanded && controlsAvailable) {')
        viewport, options = expanded.split('state.models.availableModels.forEach { option ->')
        self.assertNotIn('.verticalScroll(', header)
        self.assertIn('tag = "hermes-model-default"', expanded)
        self.assertIn('hermes-thinking-', expanded)
        self.assertNotIn('tag = "hermes-model-default"', header)
        self.assertRegex(viewport, r'^\s*Column\(\s*modifier = Modifier')
        cap = re.search(r'\.heightIn\(max = (\d+)\.dp\)', viewport)
        if cap is None:
            raise AssertionError('Expanded options need a finite maximum height')
        self.assertTrue(64 <= int(cap[1]) <= 144)
        self.assertLess(cap.end(), viewport.index('.verticalScroll(rememberScrollState())'))
        self.assertIn('SelectModelIntent(session.fence, nextOperationToken(), option.ref)', options)

    def test_portrait_flexible_transcript_and_compact_scroll_keep_composer_separate(self):
        shell = (CHAT / 'HermesChatShell.kt').read_text(encoding='utf-8')
        content = shell.split('modelControls?.invoke(surface)', 1)[1].split('Composer(', 1)
        self.assertEqual(len(content), 2)
        self.assertRegex(content[0], r'if \(layout.compactLandscape\) \{\s*Modifier.height\(layout.transcriptHeight\).fillMaxWidth\(\)\s*\} else \{\s*Modifier.weight\(1f\)')
        self.assertIn('if (layout.compactLandscape) Modifier.verticalScroll(rememberScrollState())', shell)
        self.assertIn('draft = draft,', content[1])


if __name__ == '__main__':
    unittest.main()
