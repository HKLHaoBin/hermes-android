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


def shell_viewport(source: str) -> tuple[str, str]:
    # Bounded shell viewport: the BoxWithConstraints root up to the sidebar host.
    root = source[source.index("BoxWithConstraints("):source.index("HermesSessionInfoSidebarHost(")]
    # The content Column that hosts `chatContent(layout)`; its modifier is the
    # only place the conditional compact-landscape scroll may live.
    column_start = root.index("Column(")
    column = root[column_start:]
    return root, column


def root_modifier_argument(root: str) -> str:
    # Extract the `modifier = ...` argument of the BoxWithConstraints root,
    # balancing parens so nested modifier calls do not truncate the argument.
    start = root.index("modifier =") + len("modifier =")
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(root)):
        ch = root[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and ch == ",":
            return root[start:index]
    return root[start:]


def root_has_outer_scroll(root: str) -> bool:
    return ".verticalScroll(" in root_modifier_argument(root)


def column_has_gated_scroll(column: str) -> bool:
    normalized = "".join(column.split())
    gated = (
        ".then(if(layout.compactLandscape)"
        "Modifier.verticalScroll(rememberScrollState())elseModifier)"
    )
    return gated in normalized


def _balanced_end(source: str, open_index: int, open: str, close: str) -> int:
    depth = 0
    in_string = False
    escaped = False
    for index in range(open_index, len(source)):
        ch = source[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == open:
            depth += 1
        elif ch == close:
            depth -= 1
            if depth == 0:
                return index
    return len(source)


def transcript_wrapped_in_glass(region: str) -> bool:
    # Match each MochiGlassSurface( to its balanced closing paren, then check the
    # Transcript call position against every glass block range. A wrapper opened
    # before `Transcript(` (the previous token) would be missed by a slice that
    # ends at the next glass opener, so the block range, not a substring slice,
    # decides whether the transcript sits inside a glass surface.
    transcript_index = region.index("Transcript(")
    cursor = 0
    while True:
        glass = region.find("MochiGlassSurface(", cursor)
        if glass == -1:
            break
        open_paren = region.index("(", glass)
        block_end = _balanced_end(region, open_paren, "(", ")")
        brace = region.find("{", block_end)
        if brace != -1 and brace - block_end <= 2:
            block_end = _balanced_end(region, brace, "{", "}")
        if glass < transcript_index < block_end:
            return True
        cursor = block_end + 1
    return False


def check_chat_viewport(source: str) -> None:
    # Issue #165: the transcript lives directly on the canvas content layer. Glass
    # surfaces wrap only the header bar and the composer bar; the transcript must
    # not sit inside a glass container, and scrolling stays on the content column.
    root, column = shell_viewport(source)
    region = source[source.index("val chatContent:"):source.index("BoxWithConstraints(")]
    backdrop = "Spacer(Modifier.matchParentSize().mochiBackdropSource(backdrop).background(colors.canvas))"
    require(root, backdrop, "unique backdrop source before glass consumers")
    if "mochiBackdropSource" in region:
        raise AssertionError("glass region must not declare its own backdrop source")

    glass_count = region.count("MochiGlassSurface(")
    if glass_count != 2:
        raise AssertionError(f"expected exactly header + composer glass surfaces, found {glass_count}")
    if region.count("backdrop = backdrop") != 2:
        raise AssertionError("both glass bars must reuse the shared backdrop")

    if transcript_wrapped_in_glass(region):
        raise AssertionError("transcript must not be wrapped in a glass surface")

    # The BoxWithConstraints root itself must not scroll: an outer vertical scroll
    # hands the content unbounded height, so the `maxHeight < 600.dp` compact
    # landscape predicate cannot hold and the fixed-height transcript branch is
    # bypassed. The conditional scroll belongs only to the chatContent Column.
    if root_has_outer_scroll(root):
        raise AssertionError("BoxWithConstraints root must not apply an outer verticalScroll")
    require(column, "content = { chatContent(layout) },", "chat placed in the scrolling content column")
    # The scroll belongs to the compact-landscape branch only: the content Column
    # gates `.verticalScroll(rememberScrollState())` behind
    # `if (layout.compactLandscape) ... else Modifier`. An unconditional scroll on
    # the Column must be rejected even though the `.verticalScroll(` substring still
    # appears, because the non-compact layout must not inherit the compact scroll.
    if not column_has_gated_scroll(column):
        raise AssertionError(
            "content column must gate the verticalScroll on the compact-landscape branch; "
            "a non-compact layout must not receive an unconditional scroll"
        )

    stack = region
    for child in ("ChatHeader(", "modelControls?.invoke(", "StatusBanner(", "Transcript("):
        require(stack, child, "ordered chat child")
        stack = stack.split(child, 1)[1]
    transcript_body, _ = stack.split("Composer(", 1)
    require(
        "".join(transcript_body.split()),
        "modifier=if(layout.compactLandscape){Modifier.height(layout.transcriptHeight).fillMaxWidth()}"
        "else{Modifier.weight(1f).fillMaxWidth()}",
        "finite compact transcript and weighted portrait transcript",
    )
    rows = source.split("private fun Transcript(", 1)[1].split("private fun MessageBubble(", 1)[0]
    require("".join(rows.split()), "LazyColumn(modifier=modifier.", "transcript consumes its constraints")
    for marker in (
        "state.messages.isEmpty()", "text = stringResource(R.string.transcript_empty)",
        "items = state.messages", "MessageBubble(message = message)",
    ):
        require(rows, marker, "empty and populated transcript rows")


def counterexamples() -> None:
    # Counterexample: keep the inner conditional scroll on the content Column but
    # add an extra outer verticalScroll to the BoxWithConstraints root modifier.
    # The root guard must reject this; the old whole-screen glass container is
    # not restored.
    outer_only_scroll = """
    BoxWithConstraints(
        modifier = modifier.fillMaxSize().background(colors.canvas).alpha(shellAlpha)
            .verticalScroll(rememberScrollState()),
    ) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .then(if (layout.compactLandscape) Modifier.verticalScroll(rememberScrollState()) else Modifier),
            content = { chatContent(layout) },
        )
        HermesSessionInfoSidebarHost(state = state, isOpen = sessionInfoOpen, onDismissRequest = { })
    }
    """
    bad_root, bad_column = shell_viewport(outer_only_scroll)
    if not root_has_outer_scroll(bad_root):
        raise AssertionError("counterexample fixture: outer scroll missing from root modifier")
    if ".verticalScroll(" not in bad_column:
        raise AssertionError("counterexample fixture: inner scroll missing from content Column")
    if not root_has_outer_scroll(bad_root):
        raise AssertionError("counterexample: root guard missed an outer verticalScroll")

    # Good fixture: the production source must keep the scroll on the Column only.
    good_source = SHELL.read_text(encoding="utf-8")
    good_root, good_column = shell_viewport(good_source)
    if root_has_outer_scroll(good_root):
        raise AssertionError("counterexample: root guard rejected the production bounded viewport")
    if not column_has_gated_scroll(good_column):
        raise AssertionError("counterexample: production content Column lost its gated compact scroll")

    # Counterexample: the Column scroll becomes unconditional (no
    # `if (layout.compactLandscape)` gate). The gated-scroll detector must reject
    # this even though the `.verticalScroll(` substring is still present.
    unconditional_scroll = """
    Column(
        modifier = Modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState()),
        content = { chatContent(layout) },
    )
    """
    if column_has_gated_scroll(unconditional_scroll):
        raise AssertionError("counterexample: detector accepted an unconditional Column verticalScroll")

    # Counterexample: the Transcript sits inside its own MochiGlassSurface while
    # the total glass count stays two (header/composer glass dropped). The slice
    # guard must fire over the transcript-to-composer range rather than stopping at
    # the glass token it searches for.
    bad_transcript_region = """
    MochiGlassSurface(backdrop = backdrop) { ChatHeader(title = title) }
    StatusBanner(state = state, surface = surface)
    MochiGlassSurface(backdrop = backdrop) {
        Transcript(state = state, surface = surface, modifier = modifier)
    }
    Composer(draft = draft)
    """
    if not transcript_wrapped_in_glass(bad_transcript_region):
        raise AssertionError("counterexample: transcript guard missed a glass-wrapped Transcript")
    good_transcript_region = """
    MochiGlassSurface(backdrop = backdrop) { ChatHeader(title = title) }
    StatusBanner(state = state, surface = surface)
    Transcript(state = state, surface = surface, modifier = modifier)
    Composer(draft = draft)
    """
    if transcript_wrapped_in_glass(good_transcript_region):
        raise AssertionError("counterexample: transcript guard rejected the production unwrapped transcript")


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
    counterexamples()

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
