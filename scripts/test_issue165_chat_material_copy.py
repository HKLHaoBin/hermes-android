#!/usr/bin/env python3
"""Issue #165 static regression contracts: chat material hierarchy, semantic error
colors, connection-status layout, enum/internal-name leakage, and localization.

Static source inspection only. No Gradle/Android SDK/APK/device/render coverage.
Each check targets a real production function body or call site; the detector
functions are exercised against in-memory counterexamples to prove they flag the
broken implementation instead of passing on a whole-file substring match.
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHAT = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/chat"
SESSION = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/session"
RES = ROOT / "android/app/src/main/res"

SHELL = (CHAT / "HermesChatShell.kt").read_text(encoding="utf-8")
CONTROLS = (CHAT / "HermesModelControls.kt").read_text(encoding="utf-8")
ACTIONS = (CHAT / "HermesSessionActions.kt").read_text(encoding="utf-8")
HOST = (CHAT / "HermesChatHost.kt").read_text(encoding="utf-8")
ATTACH = (CHAT / "HermesChatAttachments.kt").read_text(encoding="utf-8")
SIDEBAR = (SESSION / "SessionInfoSidebar.kt").read_text(encoding="utf-8")

EN_XML = RES / "values/strings.xml"
ZH_XML = RES / "values-zh-rCN/strings.xml"


def fail(label: str, detail: str) -> None:
    raise AssertionError(f"{label}: {detail}")


def function_body(source: str, signature: str) -> str:
    start = source.index(signature)
    body = source.index("{", start)
    depth = 0
    in_string = False
    escaped = False
    for index in range(body, len(source)):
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
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[body + 1:index]
    fail(signature, "unbalanced function body")
    return ""


# --- 1. Transcript must not be wrapped by a glass surface ---------------------

def transcript_has_no_glass(source: str) -> bool:
    body = function_body(source, "private fun Transcript(")
    return "MochiGlassSurface(" not in body


def check_transcript_not_glass_wrapped() -> None:
    if not transcript_has_no_glass(SHELL):
        fail("transcript glass hierarchy", "Transcript body contains a MochiGlassSurface")
    # Glass consumers must appear around header and composer, never around transcript.
    region = SHELL[SHELL.index("val chatContent:"):SHELL.index("HermesSessionInfoSidebarHost(")]
    header_glass = region.index("MochiGlassSurface(")
    transcript_call = region.index("Transcript(")
    composer_glass = region.index("MochiGlassSurface(", header_glass + 1)
    composer_call = region.index("Composer(", composer_glass)
    if not (header_glass < transcript_call < composer_glass < composer_call):
        fail("glass order", "glass surfaces must bracket header and composer, not transcript")
    if SHELL.count("MochiGlassSurface(") != 2:
        fail("glass count", "expected exactly header + composer glass surfaces")


# --- 2. Reduced transparency: solid fallback background on both bars ----------

def reduced_transparency_solid_bars(source: str) -> bool:
    if "solidBarBackground = if (reducedTransparency) surface else Color.Transparent" not in source:
        return False
    bars = source[source.index("val chatContent:"):]
    return bars.count(".background(solidBarBackground)") == 2


def check_reduced_transparency_solid() -> None:
    if not reduced_transparency_solid_bars(SHELL):
        fail("reduced transparency", "header and composer bars must use solid fallback background")


# --- 3. Error roles replace accent color in error surfaces --------------------

def check_error_semantic_colors() -> None:
    box_start = SHELL.index("if (!errorText.isNullOrBlank()) {")
    box_end = SHELL.index("Composer(", box_start)
    box = SHELL[box_start:box_end]
    if "colors.accentContainer" in box or "colors.accent" in box:
        fail("error box color", "error box must not reuse accent container/accent")
    for token in ("colors.errorContainer", "colors.onErrorContainer", "colors.error"):
        if token not in box:
            fail("error box color", f"missing semantic token {token}")
    banner = function_body(SHELL, "private fun StatusBanner(")
    if "colors.accentContainer" in banner:
        fail("banner color", "error banner must not reuse accent container")
    if "colors.errorContainer" not in banner or "colors.onErrorContainer" not in banner:
        fail("banner color", "error banner must use errorContainer/onErrorContainer")
    if "colors.onError" not in CONTROLS:
        fail("model error color", "model error text must use onError semantic role")


# --- 4. No enum name exposed as UI copy --------------------------------------

def enum_name_leak(source: str) -> bool:
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("//"):
            continue
        if ".name.lowercase()" in stripped and ("testTag" in stripped or "tag =" in stripped):
            continue  # test tag identifier, not user-facing copy
        if ".name.lowercase()" in stripped or ".name != " in stripped or ".name == " in stripped:
            return True
        if '"COMPLETE"' in stripped:
            return True
    return False


def check_no_enum_name_on_screen() -> None:
    for source in (SHELL, CONTROLS, ACTIONS, HOST, ATTACH):
        if enum_name_leak(source):
            fail("enum leak", f"enum name comparison/label found in {source[:40]}")
    if "MessageStatus.COMPLETE" not in SHELL:
        fail("enum comparison", "status must compare the real MessageStatus.COMPLETE enum value")


# --- 5. No internal interface/class name in a UI string literal ------------

def internal_name_in_literal(source: str) -> bool:
    for match in re.finditer(r'"((?:[^"\\]|\\.)*)"', source):
        literal = match.group(1) or ""
        if "HermesFeaturePort" in literal:
            return True
    return False


def check_no_internal_name_in_literals() -> None:
    for source in (SHELL, CONTROLS, ACTIONS, HOST, ATTACH, SIDEBAR):
        if internal_name_in_literal(source):
            fail("internal name", "internal interface name appears in a user-facing string literal")


# --- 6/7. Resource keys and format-parameter parity between en and zh --------

def load_strings(path: Path) -> dict[str, str]:
    return {item.attrib["name"]: (item.text or "") for item in ET.parse(path).getroot()}


def check_localization_parity() -> None:
    en = load_strings(EN_XML)
    zh = load_strings(ZH_XML)
    if set(en) != set(zh):
        fail("resource keys", f"missing={set(en) - set(zh)} extra={set(zh) - set(en)}")
    placeholder = re.compile(r"%\d+\$?[sd]")
    for key in en:
        if placeholder.findall(en[key]) != placeholder.findall(zh[key]):
            fail("format params", f"placeholder mismatch for {key}")
    # Every R.string reference in main Kotlin must resolve to a declared key.
    kotlin_sources = [SHELL, CONTROLS, ACTIONS, HOST, ATTACH, SIDEBAR]
    refs = set()
    for source in kotlin_sources:
        refs.update(re.findall(r"R\.string\.([A-Za-z0-9_]+)", source))
    undeclared = refs - set(en)
    if undeclared:
        fail("resource refs", f"undeclared R.string keys: {sorted(undeclared)}")
    if not zh:
        fail("localization", "zh-rCN resource file is empty")


# --- 8. Connected status does not occupy its own row --------------------------

def check_connected_status_compact() -> None:
    banner = function_body(SHELL, "private fun StatusBanner(")
    if "if (ready) return" not in banner:
        fail("connection banner", "ready state must skip the banner entirely")
    if '"Ready"' in banner:
        fail("connection banner", "resident Ready banner text must not return")
    header = function_body(SHELL, "private fun ChatHeader(")
    if "connectionStatus != ConnectionStatus.CONNECTED" not in header:
        fail("connection subtitle", "subtitle must be hidden for the connected state")


# --- Counterexample validation: detectors must flag broken implementations --

def counterexamples() -> None:
    bad_transcript = """
    private fun Transcript(state: HermesUiState, surface: Color, modifier: Modifier) {
        MochiGlassSurface(modifier = modifier, backdrop = backdrop) {
            LazyColumn { }
        }
    }
    """
    if transcript_has_no_glass(bad_transcript) is not False:
        fail("counterexample 1", "transcript glass detector missed a wrapped transcript")

    bad_solid = "val chatContent: @Composable ColumnScope.(ChatLayoutSpec) -> Unit = { layout -> }"
    if reduced_transparency_solid_bars(bad_solid) is not False:
        fail("counterexample 2", "solid-bar detector missed missing fallback background")

    if enum_name_leak('BasicText(message.status.name.lowercase())') is not True:
        fail("counterexample 4", "enum-name detector missed lowercase label leak")
    if enum_name_leak('message.status.name != "COMPLETE"') is not True:
        fail("counterexample 4b", "enum-name detector missed string comparison")

    if internal_name_in_literal('error = "deferred until a live HermesFeaturePort is wired."') is not True:
        fail("counterexample 5", "internal-name detector missed a leaked literal")


def main() -> int:
    check_transcript_not_glass_wrapped()
    check_reduced_transparency_solid()
    check_error_semantic_colors()
    check_no_enum_name_on_screen()
    check_no_internal_name_in_literals()
    check_localization_parity()
    check_connected_status_compact()
    counterexamples()
    en = load_strings(EN_XML)
    zh = load_strings(ZH_XML)
    print(
        f"ISSUE165_STATIC_OK glass=header_composer_only transcript=canvas_content "
        f"error=semantic_roles localization=en={len(en)} zh={len(zh)} compose_runtime=not_run",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
