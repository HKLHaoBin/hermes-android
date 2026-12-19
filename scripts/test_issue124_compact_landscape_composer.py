#!/usr/bin/env python3
"""Focused source/static regression for Issue #124 compact-landscape chat layout.

Static source inspection only. This does not claim Compose runtime, Kotlin/Gradle
compilation, APK, ADB or device coverage.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/chat/HermesChatShell.kt"


def require(text: str, needle: str, label: str) -> None:
    if needle not in text:
        raise AssertionError(f"missing {label}: {needle!r}")


def check_chat_viewport(source: str) -> None:
    # The glass implementation measures its content with matchParentSize. A
    # scroll above it loses the height even with a fixed-height transcript.
    root = source[source.index("BoxWithConstraints("):source.index("HermesSessionInfoSidebarHost(")]
    parent, panel = root.split("MochiGlassSurface(", 1)
    glass, content = panel.split(") {", 1)
    if ".verticalScroll(" in parent + glass:
        raise AssertionError("scrolling outside the glass gives it unbounded height")
    require(parent, "modifier = modifier.fillMaxSize()", "finite shell viewport")
    require("".join(parent.split()), "Column(modifier=Modifier.fillMaxSize().padding(", "bounded panel parent")
    require(glass, "modifier = Modifier.fillMaxSize(),", "glass fills the bounded parent")
    require(
        "".join(content.split()),
        "Column(modifier=Modifier.fillMaxSize().then(if(layout.compactLandscape)"
        "Modifier.verticalScroll(rememberScrollState())elseModifier),",
        "compact scroll on the sized content column inside the glass",
    )
    require(content, "content = { chatContent(layout) },", "chat placed in the scrolling column")

    stack = source[source.index("val chatContent:"):source.index("val backdrop =")]
    for child in ("ChatHeader(", "modelControls?.invoke(", "StatusBanner(", "Transcript("):
        require(stack, child, "ordered chat child")
        stack = stack.split(child, 1)[1]
    transcript, _ = stack.split("Composer(", 1)
    require(
        "".join(transcript.split()),
        "modifier=if(layout.compactLandscape){Modifier.height(layout.transcriptHeight).fillMaxWidth()}"
        "else{Modifier.weight(1f).fillMaxWidth()}",
        "finite compact transcript and weighted portrait transcript",
    )
    rows = source.split("private fun Transcript(", 1)[1].split("private fun MessageBubble(", 1)[0]
    require("".join(rows.split()), "LazyColumn(modifier=modifier.", "transcript consumes its constraints")
    for marker in (
        "state.messages.isEmpty()", 'text = "No messages yet."',
        "items = state.messages", "MessageBubble(message = message)",
    ):
        require(rows, marker, "empty and populated transcript rows")


def main() -> int:
    source = re.sub(r"//[^\n]*|/\*.*?\*/", "", SHELL.read_text(encoding="utf-8"), flags=re.S)

    spec = source[source.index("internal fun chatLayoutSpec("):source.index("@Composable\nprivate fun ChatHeader(")]
    require(spec, "val compactLandscape = maxWidth > maxHeight && maxHeight < 600.dp", "compact landscape predicate")
    require(
        spec,
        "transcriptHeight = if (compactLandscape) 120.dp else 0.dp",
        "positive compact landscape transcript height",
    )

    require(source, "val layout = chatLayoutSpec(maxWidth, maxHeight)", "resolved shell layout")
    check_chat_viewport(source)

    call_start = source.index("        Composer(\n")
    call = source[call_start:source.index("\n        )", call_start)]
    require(call, "draft = draft,", "composer bound to draft")
    require(call, "compactLandscape = layout.compactLandscape,", "layout mode passed to composer")

    declaration_start = source.index("private fun Composer(")
    declaration_end = source.index("\n) {", declaration_start)
    composer_end = source.index("@Composable\ninternal fun ActionButton(", declaration_start)
    declaration = source[declaration_start:declaration_end]
    require(declaration, "compactLandscape: Boolean,", "composer layout mode parameter")

    composer = source[declaration_start:composer_end]
    modifier_start = composer.index("val inputRowModifier = if (compactLandscape) {")
    compact_end = composer.index("} else {", modifier_start)
    compact_branch = composer[modifier_start:compact_end]
    require(compact_branch, "Modifier.fillMaxWidth()", "compact input row width-only modifier")
    if "weight(" in compact_branch:
        raise AssertionError("compact landscape composer input row must not apply ColumnScope.weight")

    else_end = composer.index("\n        }", compact_end)
    else_branch = composer[compact_end:else_end]
    require(
        else_branch,
        "Modifier.weight(1f, fill = false).fillMaxWidth()",
        "finite-height portrait weighted composer path",
    )
    require(
        composer,
        "Row(\n            modifier = inputRowModifier\n",
        "composer input Row consumes conditional modifier",
    )
    require(composer, "BasicTextField(", "composer text input retained")
    require(
        composer,
        ".heightIn(min = 56.dp, max = if (compactLandscape) 72.dp else 160.dp)",
        "compact editor cap, portrait unchanged",
    )
    require(composer, 'tag = "hermes-chat-attachment"', "paperclip control retained")
    require(composer, 'tag = "hermes-chat-send"', "send control retained")
    require(composer, 'tag = "hermes-chat-stop"', "stop control retained")

    print(
        "ISSUE124_STATIC_OK compact_landscape=unweighted_input_row portrait=weighted_input_row "
        "glass=bounded scroll=inside_glass transcript=120dp_empty_and_populated compose_runtime=not_run",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
