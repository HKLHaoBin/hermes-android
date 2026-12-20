"""Source-only regression for the Issue #59 chat-to-session-info connection."""

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui"


def source(relative_path: str) -> str:
    text = (UI / relative_path).read_text(encoding="utf-8")
    code = re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)
    return " ".join(code.split()).replace(" .", ".")


class ChatSidebarEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        shell = source("chat/HermesChatShell.kt")
        cls.root = shell.split("fun HermesChatShell(", 1)[1].split("private fun nextOperationToken", 1)[0]
        cls.header = shell.split("private fun ChatHeader(", 1)[1].split("private fun StatusBanner", 1)[0]
        cls.sidebar = source("session/SessionInfoSidebar.kt")

    def test_header_has_accessible_info_and_preserves_console(self) -> None:
        header_call = self.root.split("ChatHeader(", 1)[1].split("modelControls?.invoke", 1)[0]
        self.assertIn("onOpenSessionInfo = { sessionInfoOpen = true }", header_call)
        self.assertIn("onOpenConsole = onOpenConsole", header_call)
        for tag, description, callback in (
            ("session-info", "Open session information", "onOpenSessionInfo"),
            ("console", "Open Hermes console", "onOpenConsole"),
        ):
            with self.subTest(tag=tag):
                expected = f'tag = "hermes-chat-{tag}"'
                buttons = [args for args in self.header.split("ActionButton(")[1:] if expected in args]
                self.assertEqual(len(buttons), 1)
                self.assertIn(f'description = "{description}"', buttons[0])
                self.assertIn("enabled = true", buttons[0])
                self.assertIn(
                    f"onClick = {{ menuOpen = false {callback}() }},",
                    buttons[0],
                )

    def test_same_snapshot_and_session_scoped_close(self) -> None:
        self.assertIn("var sessionInfoOpen by remember(state.sessionFence) { mutableStateOf(false) }", self.root)
        self.assertEqual(self.root.count("HermesSessionInfoSidebarHost("), 1)
        self.assertIn(
            "HermesSessionInfoSidebarHost( state = state, isOpen = sessionInfoOpen, "
            "onDismissRequest = { sessionInfoOpen = false }, )",
            self.root,
        )
        self.assertIn('tag = "hermes-session-info-sidebar-close", onClick = onDismissRequest', self.sidebar)

    def test_full_width_host_and_only_wide_open_chat_reserves_panel(self) -> None:
        wide = self.sidebar.split("private fun WideSidebarSurface(", 1)[1].split("private fun SidebarPanel", 1)[0]
        width = re.search(r"widthIn\(min = \d+\.dp, max = (\d+\.dp)\)", wide)
        if width is None:
            self.fail("WideSidebarSurface must declare its panel width limit")
        self.assertIn("val SessionInfoSidebarBreakpoint = 600.dp", self.sidebar)
        self.assertIn("if (maxWidth < SessionInfoSidebarBreakpoint) { Dialog(", self.sidebar)
        self.assertIn("} else { WideSidebarSurface(", self.sidebar)
        layout = self.root.split("BoxWithConstraints(", 1)[1]
        container, children = layout.split(") { val sidebarSpace = ", 1)
        self.assertIn("modifier.fillMaxSize()", container)
        self.assertNotIn(".padding(", container)
        self.assertIn(
            "if (sessionInfoOpen && maxWidth >= SessionInfoSidebarBreakpoint) "
            f"{{ {width.group(1)} }} else {{ 0.dp }} "
            "Column( modifier = Modifier.fillMaxSize().padding(end = sidebarSpace)",
            children,
        )
        self.assertIn("content = chatContent, ) HermesSessionInfoSidebarHost(", children)

    def test_chat_keeps_one_composition_site_across_width_and_visibility_changes(self) -> None:
        # The attachment composer now owns the draft. Keep its owner and value
        # outside the width-dependent layout and the sidebar's visibility state.
        before_chat = self.root.split("val chatContent:", 1)[0]
        self.assertIn("val attachmentCoordinator = actions.attachmentsFor(state.sessionFence)", before_chat)
        self.assertEqual(before_chat.count("val draft = "), 1)
        self.assertNotRegex(before_chat, r"remember\([^)]*(sessionInfoOpen|maxWidth)")
        self.assertNotRegex(before_chat.split("val draft = ", 1)[1].split("var actionError", 1)[0],
                            r"sessionInfoOpen|maxWidth")
        self.assertEqual(self.root.count("chatContent"), 2)
        content, layout = self.root.split("BoxWithConstraints(", 1)
        self.assertIn("val chatContent: @Composable ColumnScope.() -> Unit = { ChatHeader(", content)
        for marker in ("Transcript( state = state,", "Composer( draft = draft,"):
            self.assertEqual(content.count(marker), 1)
        self.assertIn("content = chatContent,", layout)
        self.assertNotIn("key(", layout)


if __name__ == "__main__":
    unittest.main()
