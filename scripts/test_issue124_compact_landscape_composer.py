#!/usr/bin/env python3
"""Focused source/static regression for Issue #124 compact-landscape composer controls.

Static source inspection only. This does not claim Compose runtime, Kotlin/Gradle
compilation, APK, ADB or device coverage.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/chat/HermesChatShell.kt"


def require(text: str, needle: str, label: str) -> None:
    if needle not in text:
        raise AssertionError(f"missing {label}: {needle!r}")


def main() -> int:
    source = SHELL.read_text(encoding="utf-8").replace("\r\n", "\n")

    spec = source[source.index("internal fun chatLayoutSpec("):source.index("@Composable\nprivate fun ChatHeader(")]
    require(spec, "val compactLandscape = maxWidth > maxHeight && maxHeight < 600.dp", "compact landscape predicate")
    require(
        spec,
        "transcriptHeight = if (compactLandscape) 120.dp else 0.dp",
        "positive compact landscape transcript height",
    )

    require(source, "val layout = chatLayoutSpec(maxWidth, maxHeight)", "resolved shell layout")
    require(
        source,
        ".then(if (layout.compactLandscape) Modifier.verticalScroll(rememberScrollState()) else Modifier),",
        "compact landscape outer scrolling",
    )
    require(source, "content = { chatContent(layout) },", "layout forwarded to chat content")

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
    require(composer, 'tag = "hermes-chat-attachment"', "paperclip control retained")
    require(composer, 'tag = "hermes-chat-send"', "send control retained")

    print(
        "ISSUE124_STATIC_OK compact_landscape=unweighted_input_row portrait=weighted_input_row "
        "transcript=120dp outer_scroll=true compose_runtime=not_run",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
