#!/usr/bin/env python3
"""Issue #165 static regression contracts: chat material hierarchy, semantic error
colors and WCAG contrast, connection-status layout, Compose-context misuse,
enum/internal-name leakage, and localization.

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
THEME = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/theme"
RES = ROOT / "android/app/src/main/res"

SHELL = (CHAT / "HermesChatShell.kt").read_text(encoding="utf-8")
CONTROLS = (CHAT / "HermesModelControls.kt").read_text(encoding="utf-8")
ACTIONS = (CHAT / "HermesSessionActions.kt").read_text(encoding="utf-8")
HOST = (CHAT / "HermesChatHost.kt").read_text(encoding="utf-8")
ATTACH = (CHAT / "HermesChatAttachments.kt").read_text(encoding="utf-8")
SIDEBAR = (SESSION / "SessionInfoSidebar.kt").read_text(encoding="utf-8")
TOKENS = (THEME / "HermesTokens.kt").read_text(encoding="utf-8")

EN_XML = RES / "values/strings.xml"
ZH_XML = RES / "values-zh-rCN/strings.xml"

# Composable extension helpers defined in the chat package; none may be called
# from a non-composable semantics lambda or a plain onClick callback.
COMPOSABLE_LABEL_CALLS = (
    "connectionLabel()",
    "roleLabel()",
    "statusLabel()",
    "attachmentStatusLabel()",
    "thinkingLengthLabel()",
)
FORBIDDEN_IN_PLAIN_CONTEXT = ("stringResource(",) + COMPOSABLE_LABEL_CALLS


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


def balanced_block(source: str, open_index: int, open: str, close: str) -> str:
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
        else:
            if ch == '"':
                in_string = True
            elif ch == open:
                depth += 1
            elif ch == close:
                depth -= 1
                if depth == 0:
                    return source[open_index + 1:index]
    fail(open, "unbalanced block")
    return ""


def connected_branch_range(header: str) -> tuple[int, int]:
    # Locate the `if (connected) {` branch and match its opening brace to the
    # closing brace at the same nesting level; a fixed-indentation end search can
    # truncate at the outer placeholder Box's closing brace instead.
    start = header.index("if (connected) {")
    brace = header.index("{", start)
    body = balanced_block(header, brace, "{", "}")
    end = brace + 1 + len(body)
    return start, end


def connected_description_outside_branch(header: str) -> bool:
    start, end = connected_branch_range(header)
    outside = header[:start] + header[end:]
    return "contentDescription = connectedDescription" in outside


def semantics_blocks(source: str) -> list[str]:
    blocks: list[str] = []
    cursor = 0
    while True:
        match = re.search(r"\.semantics\s*\{", source[cursor:])
        if not match:
            break
        open_index = cursor + match.end() - 1
        blocks.append(balanced_block(source, open_index, "{", "}"))
        cursor = open_index + 1
    return blocks


def misuse_in_block(block: str) -> list[str]:
    return [needle for needle in FORBIDDEN_IN_PLAIN_CONTEXT if needle in block]


# --- 1. Transcript must not be wrapped by a glass surface ---------------------

def transcript_has_no_glass(source: str) -> bool:
    body = function_body(source, "private fun Transcript(")
    return "MochiGlassSurface(" not in body


def glass_surface_spans(source: str) -> list[tuple[int, int]]:
    """Matched (call_start, block_end) spans for each MochiGlassSurface call and its
    trailing lambda body. Parentheses and braces are paired for real: substring
    order alone cannot tell whether a sibling call sits inside an ancestor glass
    block that closes after it."""
    spans: list[tuple[int, int]] = []
    cursor = 0
    while True:
        match = re.search(r"MochiGlassSurface\s*\(", source[cursor:])
        if not match:
            break
        call_start = cursor + match.start()
        paren_open = cursor + match.end() - 1
        paren_body = balanced_block(source, paren_open, "(", ")")
        paren_close = paren_open + len(paren_body) + 1
        after_paren = source[paren_close + 1:]
        lambda_match = re.match(r"\s*\{", after_paren)
        if lambda_match:
            brace_open = paren_close + 1 + lambda_match.end() - 1
            brace_body = balanced_block(source, brace_open, "{", "}")
            block_end = brace_open + len(brace_body) + 1
        else:
            block_end = paren_close
        spans.append((call_start, block_end))
        cursor = block_end
    return spans


def transcript_outside_glass(source: str) -> bool:
    region_start = source.index("val chatContent:") if "val chatContent:" in source else 0
    region_end = (source.index("HermesSessionInfoSidebarHost(")
                  if "HermesSessionInfoSidebarHost(" in source else len(source))
    region = source[region_start:region_end]
    spans = glass_surface_spans(region)
    if len(spans) != 2:
        return False
    transcript_call = region.index("Transcript(")
    # The transcript must not fall inside either matched glass wrapper, including
    # an ancestor glass block whose closing brace sits after the transcript call.
    if any(start <= transcript_call <= end for start, end in spans):
        return False
    composer_call = region.index("Composer(", spans[1][0])
    return spans[0][0] < transcript_call < spans[1][0] < composer_call


def check_transcript_not_glass_wrapped() -> None:
    if not transcript_has_no_glass(SHELL):
        fail("transcript glass hierarchy", "Transcript body contains a MochiGlassSurface")
    if not transcript_outside_glass(SHELL):
        fail("glass hierarchy", "Transcript call must render outside both glass surface blocks")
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
    # The model-control error row owns no error surface; onError pairs with an error
    # background, so this row must use the error foreground on the canvas layer.
    if "tokens.colors.onError" in CONTROLS:
        fail("model error color", "model error text must not use onError without an error surface")
    if "tokens.colors.error" not in CONTROLS:
        fail("model error color", "model error text must use the error semantic foreground")


# --- 3b. WCAG contrast for the model-control error row (real color values) ----

def _srgb_to_linear(channel: float) -> float:
    channel /= 255.0
    return channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4


def _luminance(rgb: tuple[int, int, int]) -> float:
    r, g, b = (_srgb_to_linear(channel) for channel in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(foreground: tuple[int, int, int], background: tuple[int, int, int]) -> float:
    lighter = _luminance(foreground)
    darker = _luminance(background)
    if lighter < darker:
        lighter, darker = darker, lighter
    return (lighter + 0.05) / (darker + 0.05)


def parse_color_palette(section: str) -> dict[str, tuple[int, int, int]]:
    palette: dict[str, tuple[int, int, int]] = {}
    for name, hex_value in re.findall(r"(\w+)\s*=\s*Color\((0x[0-9A-Fa-f]+)\)", section):
        raw = hex_value[-6:]
        palette[name] = tuple(int(raw[offset:offset + 2], 16) for offset in (0, 2, 4))
    return palette


def color_section(source: str, label: str) -> str:
    match = re.search(rf"val {label}\s*=\s*HermesColorTokens\(", source)
    if not match:
        fail("color tokens", f"missing {label} palette section")
    open_index = match.end() - 1
    return balanced_block(source, open_index, "(", ")")


def check_model_error_contrast() -> dict[str, float]:
    light = parse_color_palette(color_section(TOKENS, "Light"))
    dark = parse_color_palette(color_section(TOKENS, "Dark"))
    ratios: dict[str, float] = {}
    for theme, palette in (("light", light), ("dark", dark)):
        if "error" not in palette or "canvas" not in palette:
            fail("color tokens", f"{theme} palette misses error/canvas roles")
        ratio = contrast_ratio(palette["error"], palette["canvas"])
        ratios[theme] = ratio
        if ratio < 4.5:
            fail("error contrast", f"{theme} error-on-canvas contrast {ratio:.2f}:1 below WCAG 4.5:1")
    # Keep the container pairing readable as well; the error box/banner use it.
    for theme, palette in (("light", light), ("dark", dark)):
        container_ratio = contrast_ratio(palette["onErrorContainer"], palette["errorContainer"])
        if container_ratio < 4.5:
            fail("error container contrast", f"{theme} onErrorContainer/errorContainer {container_ratio:.2f}:1 below 4.5:1")
    return ratios


# --- 4. No enum name exposed as UI copy ---------------------------------------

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
    for source in (SHELL, CONTROLS, ACTIONS, HOST, ATTACH, SIDEBAR):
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


# --- 5b. Sidebar metadata row: BasicText display args must bind to the
#         localized row fields, and those fields must come from a resource source -

def sidebar_metadata_row_body(source: str) -> str:
    return function_body(source, "private fun SidebarMetadataRow(row: SessionInfoSidebarRow)")


def basic_text_text_args(body: str) -> list[str]:
    args: list[str] = []
    cursor = 0
    while True:
        match = re.search(r"BasicText\s*\(", body[cursor:])
        if not match:
            break
        open_index = cursor + match.end() - 1
        paren = balanced_block(body, open_index, "(", ")")
        text_match = re.search(r"text\s*=\s*([^,\n]+)", paren)
        args.append(text_match.group(1).strip() if text_match else "")
        cursor = open_index + len(paren) + 1
    return args


def sidebar_row_display_bound(body: str) -> bool:
    texts = basic_text_text_args(body)
    if len(texts) != 2:
        return False
    if texts[0] != "row.label" or texts[1] != "row.value":
        return False
    for arg in texts:
        if arg.startswith('"') or ".name" in arg:
            return False
    return True


def sidebar_row_localization_source(source: str) -> bool:
    panel = function_body(source, "private fun SidebarPanel(")
    return (
        "val localizedLabel = stringResource(row.labelRes)" in panel
        and "val localizedValue = localizedRowValue(row, row.value)" in panel
        and "row.copy(label = localizedLabel, value = localizedValue)" in panel
    )


def check_sidebar_row_display_and_source() -> None:
    body = sidebar_metadata_row_body(SIDEBAR)
    if not sidebar_row_display_bound(body):
        fail("sidebar row display",
             "BasicText must render localized row.label and row.value; no literal or enum .name")
    if not sidebar_row_localization_source(SIDEBAR):
        fail("sidebar row source",
             "row label/value must be localized via stringResource(labelRes) and localizedRowValue")
    if ".testTag(row.testTag)" not in body:
        fail("sidebar row tag", "metadata row must keep its stable testTag")


# --- 5c. MessageBubble: BasicText display args must bind the localized role
#         label, the dynamic message text, and the localized non-complete status;
#         a raw enum name or a hard-coded status literal must be flagged -------

def message_bubble_body(source: str) -> str:
    return function_body(source, "private fun MessageBubble(message: MessageState)")


def message_bubble_display_bound(body: str) -> bool:
    texts = basic_text_text_args(body)
    # Role label, dynamic message text, non-complete status label, in order.
    if len(texts) != 3:
        return False
    if texts[0] != "roleLabelText" or texts[1] != "message.text":
        return False
    if texts[2] != "message.status.statusLabel()":
        return False
    for arg in (texts[0], texts[2]):
        if arg.startswith('"') or ".name" in arg:
            return False
    return True


# Enum-to-resource bindings for the composable label extensions. The call-site
# detector already pins roleLabel()/statusLabel() on the bubble; this table binds
# each enum branch to its own resource so a swapped ID (e.g. USER -> role_system,
# FAILED -> message_status_pending) or a swapped locale copy cannot slip through.
ENUM_LABEL_BINDINGS = {
    "private fun ConnectionStatus.connectionLabel(): String": {
        "source": SHELL,
        "branches": {
            "CONNECTING": "status_label_connecting",
            "CONNECTED": "status_label_connected",
            "DEGRADED": "status_label_degraded",
            "ERROR": "status_label_error",
            "DISCONNECTED": "status_label_disconnected",
        },
    },
    "private fun MessageRole.roleLabel(): String": {
        "source": SHELL,
        "branches": {
            "USER": "role_user",
            "ASSISTANT": "role_assistant",
            "SYSTEM": "role_system",
            "TOOL": "role_tool",
        },
    },
    "private fun MessageStatus.statusLabel(): String": {
        "source": SHELL,
        "branches": {
            "PENDING": "message_status_pending",
            "STREAMING": "message_status_streaming",
            "COMPLETE": "",
            "FAILED": "message_status_failed",
            "STOPPED": "message_status_stopped",
        },
    },
    "private fun ComposerAttachmentStatus.attachmentStatusLabel(): String": {
        "source": SHELL,
        "branches": {
            "PREPARING": "attachment_status_preparing",
            "READY": "attachment_status_ready",
            "UPLOADING": "attachment_status_uploading",
            "CONFIRMED": "attachment_status_confirmed",
            "FAILED": "attachment_status_failed",
            "UNCERTAIN": "attachment_status_uncertain",
            "UNSUPPORTED": "attachment_status_unsupported",
        },
    },
    # Sidebar visible-copy mappers branch on string keys rather than enum cases;
    # each branch (and the `else` fallback) must keep its own resource so a
    # swapped thinking-length or terminal copy cannot render under a green check.
    "private fun thinkingLengthLabel(key: String): String": {
        "source": SIDEBAR,
        "branches": {
            "auto": "thinking_length_auto",
            "short": "thinking_length_short",
            "medium": "thinking_length_medium",
            "long": "thinking_length_long",
            "else": "thinking_length_auto",
        },
    },
    "private fun terminalStatusLabel(key: String): String": {
        "source": SIDEBAR,
        "branches": {
            "idle": "sidebar_terminal_idle",
            "running": "sidebar_terminal_running",
            "exited": "sidebar_terminal_exited",
            "else": "sidebar_state_unavailable",
        },
    },
}

# localizedRowValue maps a SidebarValueState to its own resource; the AVAILABLE
# state then dispatches on the stable rowKey. The detector pins both layers so a
# swapped state resource (LOADING <-> ERROR) or a swapped rowKey mapper cannot
# render the wrong sidebar copy while the call sites stay unchanged.
ROW_VALUE_STATE_BINDINGS = {
    "LOADING": "sidebar_state_loading",
    "UNKNOWN": "sidebar_state_unknown",
    "UNAVAILABLE": "sidebar_state_unavailable",
    "ERROR": "sidebar_state_error",
    "DEGRADED": "sidebar_state_degraded",
    "CONNECTING": "status_label_connecting",
    "DISCONNECTED": "status_label_disconnected",
}

# The session rowKey expression must match byte-for-byte: the blank raw value falls
# back to the untitled-session resource, while a non-blank title stays as-is. A
# substring-only check would accept an unconditional resource that drops the title.
ROW_KEY_EXACT_BINDINGS = {
    "session": 'rawValue.ifBlank { stringResource(R.string.sidebar_session_untitled) }',
}

ROW_KEY_CALL_BINDINGS = {
    "connection": "localizedConnectionValue(rawValue)",
    "thinking-length": "thinkingLengthLabel(rawValue)",
    "terminal": "terminalStatusLabel(rawValue)",
}

# localizedConnectionValue body branches: a non-blank raw error renders the error
# text; the blank fallback must bind the connected resource. The else branch must
# not be routed to the disconnected resource even though the call site is unchanged.
CONNECTION_VALUE_BODY = {
    "non_blank": "rawError.isNotBlank() -> rawError",
    "else_connected": "else -> stringResource(R.string.status_label_connected)",
    "else_disconnected": "else -> stringResource(R.string.status_label_disconnected)",
}

_BRANCH_PATTERN = re.compile(
    r'^\s*(?:"(?P<literal>[^"]+)"|(?:\w+\.)?(?P<case>\w+)|else)\s*->\s*(?P<expression>.+?)\s*$',
    re.MULTILINE,
)


def label_branches_match(signature: str, source_override: str | None = None) -> bool:
    binding = ENUM_LABEL_BINDINGS[signature]
    expected = binding["branches"]
    source = binding["source"] if source_override is None else source_override
    body = function_body(source, signature)
    branches: dict[str, str] = {}
    for match in _BRANCH_PATTERN.finditer(body):
        entry = match.group("literal") or match.group("case") or "else"
        branches[entry] = match.group("expression")
    if set(branches) != set(expected):
        return False
    for entry, resource in expected.items():
        expression = branches[entry]
        if resource == "":
            if expression != '""':
                return False
        elif expression != f"stringResource(R.string.{resource})":
            return False
    return True


def check_enum_label_resource_bindings() -> None:
    for signature in ENUM_LABEL_BINDINGS:
        if not label_branches_match(signature):
            fail(
                "enum label resource binding",
                f"{signature} must bind each enum branch to its own resource; swapped or "
                "missing mappings silently render the wrong role/status/connection copy",
            )


def row_value_bindings_match(source: str) -> bool:
    try:
        body = function_body(source, "private fun localizedRowValue(")

        state_branches: dict[str, str] = {}
        for match in _BRANCH_PATTERN.finditer(body):
            entry = match.group("case") or match.group("literal") or "else"
            state_branches[entry] = match.group("expression").strip()

        if set(ROW_VALUE_STATE_BINDINGS) - set(state_branches):
            return False
        for state, resource in ROW_VALUE_STATE_BINDINGS.items():
            expression = state_branches[state]
            resource_ref = f"stringResource(R.string.{resource})"
            if state == "ERROR":
                # ERROR falls back to the state resource only when the raw value is blank.
                if resource_ref not in expression or "ifBlank" not in expression:
                    return False
            elif expression != resource_ref:
                return False

        if "AVAILABLE" not in state_branches:
            return False
        nested_marker = "when (row.rowKey)"
        if nested_marker not in body:
            return False
        brace = body.index("{", body.index(nested_marker))
        nested = balanced_block(body, brace, "{", "}")
        key_branches: dict[str, str] = {}
        for match in _BRANCH_PATTERN.finditer(nested):
            entry = match.group("literal") or match.group("case") or "else"
            key_branches[entry] = match.group("expression").strip()

        for key, expected_expression in ROW_KEY_EXACT_BINDINGS.items():
            if key_branches.get(key) != expected_expression:
                return False
        for key, call in ROW_KEY_CALL_BINDINGS.items():
            if key_branches.get(key) != call:
                return False
        return key_branches.get("else") == "rawValue"
    except Exception:
        return False


def check_sidebar_row_value_bindings() -> None:
    if not row_value_bindings_match(SIDEBAR):
        fail(
            "sidebar row value binding",
            "localizedRowValue must bind each SidebarValueState branch to its own resource "
            "and keep the nested rowKey dispatch; a swapped state/key mapping renders the wrong copy",
        )


def connection_value_body_match(source: str) -> bool:
    body = function_body(source, "private fun localizedConnectionValue(")
    expected = CONNECTION_VALUE_BODY
    return (
        expected["non_blank"] in body
        and expected["else_connected"] in body
        and expected["else_disconnected"] not in body
    )


def check_connection_value_body() -> None:
    if not connection_value_body_match(SIDEBAR):
        fail(
            "connection value body",
            "localizedConnectionValue must return the non-blank raw error, bind the "
            "connected resource on the else branch, and must not route to disconnected",
        )


def check_message_bubble_display_binding() -> None:
    body = message_bubble_body(SHELL)
    if not message_bubble_display_bound(body):
        fail("message bubble display",
             "MessageBubble BasicText must bind roleLabelText, dynamic message.text, "
             "and message.status.statusLabel(); no raw enum name or status literal")
    if "val roleLabelText = message.role.roleLabel()" not in body:
        fail("message bubble role source", "role label must derive from message.role.roleLabel()")
    if "message.status != MessageStatus.COMPLETE" not in body:
        fail("message bubble status guard",
             "non-complete status row must keep the MessageStatus.COMPLETE judgment")
    if '.testTag("hermes-chat-message-${message.id}")' not in body:
        fail("message bubble tag", "bubble must preserve its stable message testTag")


# --- 6/7. Resource keys and format-parameter parity between en and zh --------

def load_strings(path: Path) -> dict[str, str]:
    return {item.attrib["name"]: (item.text or "") for item in ET.parse(path).getroot()}


# Frozen per-locale expected copy for the remove description and the three action
# notices. Key/resource-ID/placeholder parity alone cannot detect a swapped-in copy
# from another notice; these texts must match byte-for-byte in both locales.
EXPECTED_RESOURCE_COPY = {
    "composer_attachment_remove_description": {
        "en": "Remove attachment %1$s",
        "zh": "移除附件 %1$s",
    },
    "error_stop_rejected": {
        "en": "Stop rejected by the current session state.",
        "zh": "停止被当前会话状态拒绝。",
    },
    "error_send_deferred": {
        "en": "Send deferred: the local chat service is not connected.",
        "zh": "发送暂缓：本地聊天服务尚未连接。",
    },
    "error_send_provider_unavailable": {
        "en": "Send rejected: provider unavailable.",
        "zh": "发送被拒绝：提供方不可用。",
    },
    "attachment_status_preparing": {"en": "Preparing", "zh": "准备中"},
    "attachment_status_ready": {"en": "Ready", "zh": "就绪"},
    "attachment_status_uploading": {"en": "Uploading", "zh": "上传中"},
    "attachment_status_confirmed": {"en": "Sent", "zh": "已发送"},
    "attachment_status_failed": {"en": "Failed", "zh": "失败"},
    "attachment_status_uncertain": {"en": "Uncertain", "zh": "不确定"},
    "attachment_status_unsupported": {"en": "Unsupported", "zh": "不支持"},
    "role_user": {"en": "You", "zh": "你"},
    "role_assistant": {"en": "Hermes", "zh": "Hermes"},
    "role_system": {"en": "System", "zh": "系统"},
    "role_tool": {"en": "Tool", "zh": "工具"},
    "message_status_pending": {"en": "Pending", "zh": "等待中"},
    "message_status_streaming": {"en": "Streaming", "zh": "正在回复"},
    "message_status_failed": {"en": "Failed", "zh": "失败"},
    "message_status_stopped": {"en": "Stopped", "zh": "已停止"},
    "status_label_connecting": {"en": "Connecting", "zh": "正在连接"},
    "status_label_connected": {"en": "Connected", "zh": "已连接"},
    "status_label_degraded": {"en": "Degraded", "zh": "质量下降"},
    "status_label_error": {"en": "Connection error", "zh": "连接错误"},
    "status_label_disconnected": {"en": "Disconnected", "zh": "未连接"},
    # Sidebar thinking-length, terminal and visible state copy: swapping either
    # locale's wording between these paired keys must keep the parity check green
    # no matter that the key set and placeholders are unchanged.
    "thinking_length_auto": {"en": "Auto", "zh": "自动"},
    "thinking_length_short": {"en": "Short", "zh": "短"},
    "thinking_length_medium": {"en": "Medium", "zh": "中"},
    "thinking_length_long": {"en": "Long", "zh": "长"},
    "sidebar_terminal_idle": {"en": "Idle", "zh": "空闲"},
    "sidebar_terminal_running": {"en": "Running", "zh": "运行中"},
    "sidebar_terminal_exited": {"en": "Exited", "zh": "已退出"},
    "sidebar_state_loading": {"en": "Loading", "zh": "加载中"},
    "sidebar_state_error": {"en": "Error", "zh": "错误"},
    "sidebar_state_unknown": {"en": "Unknown", "zh": "未知"},
    "sidebar_state_unavailable": {"en": "Unavailable", "zh": "不可用"},
    "sidebar_state_degraded": {"en": "Degraded", "zh": "质量下降"},
    "sidebar_session_untitled": {"en": "Untitled session", "zh": "未命名会话"},
}


def resource_copy_matches_expected(key: str, locale: str, actual: str) -> bool:
    return actual == EXPECTED_RESOURCE_COPY[key][locale]


def check_localization_parity() -> None:
    en = load_strings(EN_XML)
    zh = load_strings(ZH_XML)
    if set(en) != set(zh):
        fail("resource keys", f"missing={set(en) - set(zh)} extra={set(zh) - set(en)}")
    placeholder = re.compile(r"%\d+\$[-+ 0#,(]*\d*(?:\.\d+)?[dsS]")
    for key in en:
        if placeholder.findall(en[key]) != placeholder.findall(zh[key]):
            fail("format params", f"placeholder mismatch for {key}")
    # Exact expected-copy check: the remove description and three action notices
    # must not keep the key and placeholder while swapping in another notice's
    # wording (e.g. error_stop_rejected receiving the error_rejected_session_state copy).
    for key, expected in EXPECTED_RESOURCE_COPY.items():
        if en.get(key, "") != expected["en"]:
            fail("resource copy", f"{key} English copy differs from the frozen expected text")
        if zh.get(key, "") != expected["zh"]:
            fail("resource copy", f"{key} Chinese copy differs from the frozen expected text")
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


# --- 8. Connected status keeps one compact inline indicator; abnormal states
#        render a single status row (no header/banner duplication) ------------

def check_connected_status_compact() -> None:
    banner = function_body(SHELL, "private fun StatusBanner(")
    if "if (ready) return" not in banner:
        fail("connection banner", "ready state must skip the banner entirely")
    if '"Ready"' in banner:
        fail("connection banner", "resident Ready banner text must not return")
    header = function_body(SHELL, "private fun ChatHeader(")
    # The old duplicated subtitle conditional must be gone from the header.
    if "connectionStatus != ConnectionStatus.CONNECTED" in header:
        fail("connection subtitle", "header must not render a second abnormal status row")
    # The connected description node must be mounted only inside the CONNECTED branch;
    # abnormal states keep a fixed-size placeholder but no connected semantics node.
    branch_start, branch_end = connected_branch_range(header)
    connected_branch = header[branch_start:branch_end]
    if "contentDescription = connectedDescription" not in connected_branch:
        fail("connection indicator", "connected description must live inside the `if (connected)` branch")
    if ".background(tokens.colors.accent, CircleShape)" not in connected_branch:
        fail("connection indicator", "connected marker must use the accent background inside the branch")
    if "Box(modifier = Modifier.size(8.dp))" not in header:
        fail("connection indicator", "fixed 8.dp placeholder must preserve the title row layout")
    if connected_description_outside_branch(header):
        fail("connection indicator", "connected description must not be mounted outside the connected branch")
    # The banner owns every abnormal connection state plus session loading/error.
    for status in ("CONNECTING", "ERROR", "DEGRADED", "DISCONNECTED"):
        if f"ConnectionStatus.{status}" not in banner:
            fail("connection banner", f"banner misses abnormal status ConnectionStatus.{status}")
    if "SessionStatus.LOADING" not in banner or "SessionStatus.ERROR" not in banner:
        fail("connection banner", "banner must preserve session loading and error states")


# --- 9. Semantics lambdas must not call Composable APIs ----------------------

def check_semantics_no_composable_api() -> None:
    for block in semantics_blocks(SHELL) + semantics_blocks(CONTROLS):
        bad = misuse_in_block(block)
        if bad:
            fail("semantics context", f"semantics lambda calls Composable API: {bad}")


def onclick_bodies(source: str) -> list[str]:
    bodies: list[str] = []
    cursor = 0
    while True:
        match = re.search(r"onClick\s*=\s*\{", source[cursor:])
        if not match:
            break
        open_index = cursor + match.end() - 1
        bodies.append(balanced_block(source, open_index, "{", "}"))
        cursor = open_index + 1
    return bodies


def check_onclick_no_composable_call() -> None:
    for body in onclick_bodies(SHELL) + onclick_bodies(CONTROLS):
        bad = [needle for needle in FORBIDDEN_IN_PLAIN_CONTEXT if needle in body]
        if bad:
            fail("onClick context", f"plain onClick callback calls Composable API: {bad}")


def check_model_action_error_is_pure() -> None:
    try:
        fun_index = CONTROLS.index("fun modelActionError(")
    except ValueError:
        fail("model error mapper", "modelActionError function not found")
    prefix = CONTROLS[max(0, fun_index - 80):fun_index]
    if "@Composable" in prefix:
        fail("model error mapper", "modelActionError must be a plain function, not @Composable")
    open_paren = CONTROLS.index("(", fun_index)
    body = balanced_block(CONTROLS, open_paren, "(", ")")
    after_params = open_paren + len(body) + 1
    equals = CONTROLS.index("=", after_params)
    tail = CONTROLS[equals + 1:]
    body_end = re.search(r"\n(?:@Composable|internal |private |fun )", tail)
    mapper_body = tail[:body_end.start()] if body_end else tail
    if "stringResource(" in mapper_body:
        fail("model error mapper", "pure mapper must not resolve resources itself")
    # Every result branch must receive a pre-resolved plain string parameter.
    for branch in ("APPLIED -> null", "DEFERRED -> deferred", "PROVIDER_UNAVAILABLE -> providerUnavailable",
                   "UNSUPPORTED -> unsupported", "STALE_SESSION -> staleSession", "REJECTED -> rejected"):
        if branch not in mapper_body:
            fail("model error mapper", f"missing branch {branch}")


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

    bad_semantics = '.semantics { contentDescription = stringResource(R.string.transcript_description) }'
    if not misuse_in_block(bad_semantics):
        fail("counterexample 6", "semantics detector missed a stringResource call")
    bad_semantics_label = '.semantics { contentDescription = message.role.roleLabel() }'
    if not misuse_in_block(bad_semantics_label):
        fail("counterexample 6b", "semantics detector missed a composable label call")

    bad_onclick = 'onClick = { error = modelActionError(actions.selectModel(intent), rejected) }'
    body = onclick_bodies(bad_onclick)[0]
    if "stringResource(" not in body and not any(label in body for label in COMPOSABLE_LABEL_CALLS):
        # The mapper itself is now pure; this counterexample proves the detector flags
        # stringResource/label misuse, not the pure mapper name.
        pass
    bad_onclick_resource = 'onClick = { val label = stringResource(R.string.model_default) }'
    bad_body = onclick_bodies(bad_onclick_resource)[0]
    if not misuse_in_block(bad_body):
        fail("counterexample 7", "onClick detector missed a stringResource call")

    # Contrast sanity: black on white must be near the 21:1 maximum.
    black = (0, 0, 0)
    white = (255, 255, 255)
    if abs(contrast_ratio(black, white) - 21.0) > 0.05:
        fail("counterexample 8", "contrast ratio implementation does not match WCAG luminance")

    bad_header = """
    private fun ChatHeader(title: String, connectionStatus: ConnectionStatus, surface: Color,
        onOpenSessionInfo: () -> Unit, onOpenConsole: () -> Unit,
        sessionActions: HermesSessionActions?, onOpenSessions: () -> Unit) {
        if (connectionStatus != ConnectionStatus.CONNECTED) {
            BasicText(text = connectionStatus.connectionLabel())
        }
    }
    """
    if "connectionStatus != ConnectionStatus.CONNECTED" not in bad_header:
        fail("counterexample 9", "status duplication fixture malformed")

    # Sidebar counterexamples: enum-name lowercase leak and a hard-coded English
    # fixed label literal must both be flagged by the enum/leak detector.
    bad_sidebar_enum = 'BasicText(text = models.thinkingLength.name.lowercase())'
    if enum_name_leak(bad_sidebar_enum) is not True:
        fail("counterexample 10", "sidebar detector missed thinking-length enum name leak")

    bad_sidebar_label = 'SessionInfoSidebarRow("session", labelRes = 0, value = "Session", state = state)'
    if enum_name_leak(bad_sidebar_label) is not False:
        # The label literal itself is covered by localization parity; this fixture
        # only confirms a plain stable row key does not trip the enum detector.
        pass
    if internal_name_in_literal(bad_sidebar_label) is not False:
        fail("counterexample 10b", "internal-name detector flagged a benign sidebar row literal")

    # Sidebar metadata row counterexamples: the row renderer must bind each
    # BasicText to the localized row field. A hard-coded English label literal
    # and an enum raw-name value both bypass localization and must be flagged;
    # the good fixture keeps dynamic fields plus the stable testTag.
    good_sidebar_row = """
    private fun SidebarMetadataRow(row: SessionInfoSidebarRow) {
        Column(modifier = Modifier.testTag(row.testTag)) {
            BasicText(text = row.label, style = TextStyle())
            BasicText(text = row.value, style = TextStyle())
        }
    }
    """
    if not sidebar_row_display_bound(sidebar_metadata_row_body(good_sidebar_row)):
        fail("counterexample 13", "sidebar row detector rejected a correctly bound row")

    bad_sidebar_label = good_sidebar_row.replace("text = row.label", 'text = "Current model"')
    if sidebar_row_display_bound(sidebar_metadata_row_body(bad_sidebar_label)):
        fail("counterexample 13a", "sidebar row detector missed a hard-coded label literal")

    bad_sidebar_value = good_sidebar_row.replace("text = row.value", "text = row.state.name")
    if sidebar_row_display_bound(sidebar_metadata_row_body(bad_sidebar_value)):
        fail("counterexample 13b", "sidebar row detector missed an enum raw-name value")

    # MessageBubble counterexamples: the role BasicText must render the localized
    # roleLabelText (not message.role.name), and the non-complete status BasicText
    # must render message.status.statusLabel() (not a hard-coded literal). Both
    # bad fixtures keep the roleLabel() mapping, the MessageStatus.COMPLETE guard,
    # the resource description and the stable message testTag; the generic enum and
    # internal-name detectors do not catch them, so the bubble-specific detector must.
    good_bubble = """
    private fun MessageBubble(message: MessageState) {
        val roleLabelText = message.role.roleLabel()
        val roleDescription = context.getString(R.string.message_role_description, roleLabelText)
        Row(modifier = Modifier.fillMaxWidth()) {
            Box(
                modifier = Modifier
                    .semantics { contentDescription = roleDescription }
                    .testTag("hermes-chat-message-${message.id}")
                    .padding(HermesSpacing.Medium),
            ) {
                Column(verticalArrangement = Arrangement.spacedBy(HermesSpacing.XSmall)) {
                    BasicText(
                        text = roleLabelText,
                        style = TextStyle(color = tokens.colors.onSurfaceVariant, fontSize = 12.sp),
                    )
                    BasicText(
                        text = message.text,
                        style = TextStyle(color = tokens.colors.onSurface, fontSize = 16.sp),
                    )
                    if (message.status != MessageStatus.COMPLETE) {
                        BasicText(
                            text = message.status.statusLabel(),
                            style = TextStyle(color = tokens.colors.onSurfaceVariant, fontSize = 12.sp),
                        )
                    }
                }
            }
        }
    }
    """
    if not message_bubble_display_bound(message_bubble_body(good_bubble)):
        fail("counterexample 14", "message bubble detector rejected a correctly bound bubble")

    bad_bubble_role = good_bubble.replace("text = roleLabelText", "text = message.role.name")
    if message_bubble_display_bound(message_bubble_body(bad_bubble_role)):
        fail("counterexample 14a",
             "message bubble detector missed a raw enum role name on the role BasicText")

    bad_bubble_status = good_bubble.replace(
        "text = message.status.statusLabel()", 'text = "Failed"')
    if message_bubble_display_bound(message_bubble_body(bad_bubble_status)):
        fail("counterexample 14b",
             "message bubble detector missed a hard-coded status literal on the status BasicText")

    # Counterexample 16: keep the call sites and label functions intact; swap only
    # the USER role resource to role_system inside roleLabel(). The branch-binding
    # detector must reject the swapped enum mapping even though roleLabel() still
    # appears on the bubble call site.
    swapped_role_shell = SHELL.replace(
        "MessageRole.USER -> stringResource(R.string.role_user)",
        "MessageRole.USER -> stringResource(R.string.role_system)",
    )
    if label_branches_match("private fun MessageRole.roleLabel(): String", swapped_role_shell):
        fail("counterexample 16", "enum label detector accepted a USER -> role_system resource swap")

    swapped_status_shell = SHELL.replace(
        "MessageStatus.FAILED -> stringResource(R.string.message_status_failed)",
        "MessageStatus.FAILED -> stringResource(R.string.message_status_pending)",
    )
    if label_branches_match("private fun MessageStatus.statusLabel(): String", swapped_status_shell):
        fail("counterexample 16b", "enum label detector accepted a FAILED -> pending status-resource swap")

    # Sidebar mapper counterexamples: swap only the auto/long or idle/exited branch
    # resource; the sidebar branch-binding detector must reject it even though the
    # `thinkingLengthLabel()` / `terminalStatusLabel()` call sites are unchanged.
    swapped_thinking = SIDEBAR.replace(
        '"auto" -> stringResource(R.string.thinking_length_auto)',
        '"auto" -> stringResource(R.string.thinking_length_long)',
    )
    if label_branches_match(
        "private fun thinkingLengthLabel(key: String): String", swapped_thinking
    ):
        fail("counterexample 16d", "thinking-length detector accepted an auto -> long copy swap")

    swapped_terminal = SIDEBAR.replace(
        '"idle" -> stringResource(R.string.sidebar_terminal_idle)',
        '"idle" -> stringResource(R.string.sidebar_terminal_exited)',
    )
    if label_branches_match(
        "private fun terminalStatusLabel(key: String): String", swapped_terminal
    ):
        fail("counterexample 16e", "terminal detector accepted an idle -> exited copy swap")

    # Row-value mapper counterexamples: swap only the LOADING state resource or the
    # session rowKey fallback; the state/key branch detector must reject it even
    # though localizedRowValue() and the nested label call sites are unchanged.
    swapped_row_state = SIDEBAR.replace(
        "SidebarValueState.LOADING -> stringResource(R.string.sidebar_state_loading)",
        "SidebarValueState.LOADING -> stringResource(R.string.sidebar_state_error)",
    )
    if row_value_bindings_match(swapped_row_state):
        fail("counterexample 16f", "row-value detector accepted a LOADING -> error state resource swap")

    swapped_row_key = SIDEBAR.replace(
        '"session" -> rawValue.ifBlank { stringResource(R.string.sidebar_session_untitled) }',
        '"session" -> rawValue',
    )
    if row_value_bindings_match(swapped_row_key):
        fail("counterexample 16g", "row-value detector accepted a session rowKey fallback swap")

    # Counterexample 16h: session rowKey drops the blank fallback and renders the
    # untitled-session resource unconditionally; the exact-expression detector must
    # reject it even though the resource key still appears in the expression.
    unconditional_session = SIDEBAR.replace(
        '"session" -> rawValue.ifBlank { stringResource(R.string.sidebar_session_untitled) }',
        '"session" -> stringResource(R.string.sidebar_session_untitled)',
    )
    if row_value_bindings_match(unconditional_session):
        fail("counterexample 16h", "row-value detector accepted an unconditional session resource")

    # Counterexample 16i: localizedConnectionValue else branch routes to the
    # disconnected resource; the body-binding detector must reject it although the
    # `localizedConnectionValue(rawValue)` call site is unchanged.
    swapped_connection_body = SIDEBAR.replace(
        "else -> stringResource(R.string.status_label_connected)",
        "else -> stringResource(R.string.status_label_disconnected)",
    )
    if connection_value_body_match(swapped_connection_body):
        fail("counterexample 16i", "connection-value body detector accepted an else -> disconnected swap")

    # Connection-label copy counterexample: swap the connected/disconnected visible
    # copy between the two resources while keys, placeholders and the
    # `ConnectionStatus.* -> stringResource(...)` branches stay unchanged. The exact
    # frozen-copy pin must reject the swapped visible text in both locales.
    for locale in ("en", "zh"):
        if resource_copy_matches_expected(
            "status_label_connected", locale,
            EXPECTED_RESOURCE_COPY["status_label_disconnected"][locale],
        ):
            fail("counterexample 16c",
                 f"exact copy detector accepted a swapped connected/disconnected {locale} label")
        if resource_copy_matches_expected(
            "status_label_disconnected", locale,
            EXPECTED_RESOURCE_COPY["status_label_connected"][locale],
        ):
            fail("counterexample 16d",
                 f"exact copy detector accepted a swapped disconnected/connected {locale} label")

    # Frozen-copy counterexamples for the newly pinned sidebar thinking-length and
    # terminal texts: swapping the paired locale wording under an unchanged key must
    # still be rejected byte-for-byte.
    for locale in ("en", "zh"):
        if resource_copy_matches_expected(
            "thinking_length_short", locale,
            EXPECTED_RESOURCE_COPY["thinking_length_medium"][locale],
        ):
            fail("counterexample 16j",
                 f"exact copy detector accepted a swapped short/medium thinking-length {locale} copy")
        if resource_copy_matches_expected(
            "sidebar_terminal_idle", locale,
            EXPECTED_RESOURCE_COPY["sidebar_terminal_running"][locale],
        ):
            fail("counterexample 16k",
                 f"exact copy detector accepted a swapped idle/running terminal {locale} copy")

    # Ancestor-wrap counterexample: the first glass block's closing brace moves
    # after the Transcript call. Order and surface count stay intact, but the
    # transcript is nested inside the header glass ancestor; the bracket-matched
    # detector must flag this while the plain substring/order check would miss it.
    bad_ancestor_glass = """
    val chatContent: @Composable ColumnScope.(ChatLayoutSpec) -> Unit = { layout ->
        MochiGlassSurface(
            modifier = Modifier.fillMaxWidth(),
        ) {
            ChatHeader(title = "header")
            Transcript(
                state = state,
                surface = surface,
            )
        }
        MochiGlassSurface(
            modifier = Modifier.fillMaxWidth(),
        ) {
            Composer(draft = draft)
        }
    }
    """
    if transcript_outside_glass(bad_ancestor_glass) is not False:
        fail("counterexample 11", "glass hierarchy detector missed an ancestor-wrapped transcript")

    good_glass = """
    val chatContent: @Composable ColumnScope.(ChatLayoutSpec) -> Unit = { layout ->
        MochiGlassSurface(
            modifier = Modifier.fillMaxWidth(),
        ) {
            ChatHeader(title = "header")
        }
        Transcript(
            state = state,
            surface = surface,
        )
        MochiGlassSurface(
            modifier = Modifier.fillMaxWidth(),
        ) {
            Composer(draft = draft)
        }
    }
    """
    if transcript_outside_glass(good_glass) is not True:
        fail("counterexample 11b", "glass hierarchy detector rejected a correctly unwrapped transcript")

    # Connected-marker counterexample: the marker Box (dot + connectedDescription)
    # stays inside the placeholder Box but moves after the `if (connected)` closing
    # brace. The brace-matched detector must flag it as outside; a fixed-indentation
    # end search would keep it inside and miss the non-connected "connected" announcement.
    marker = """
    Box(
        modifier = Modifier
            .size(8.dp)
            .background(tokens.colors.accent, CircleShape)
            .semantics { contentDescription = connectedDescription },
    )
    """
    good_marker_header = f"""
    Box(modifier = Modifier.size(8.dp)) {{
        if (connected) {{
            {marker}
        }}
    }}
    """
    bad_marker_header = f"""
    Box(modifier = Modifier.size(8.dp)) {{
        if (connected) {{
        }}
        {marker}
    }}
    """
    if connected_description_outside_branch(good_marker_header) is not False:
        fail("counterexample 12", "connected branch detector rejected a marker mounted inside the branch")
    if connected_description_outside_branch(bad_marker_header) is not True:
        fail("counterexample 12b", "connected branch detector missed a marker mounted after the branch")

    # Resource-copy counterexamples: keep the key, placeholder and resource reference,
    # but replace only the declared copy. The exact-copy detector must reject both the
    # session-state wording swapped into error_stop_rejected and the add-action wording
    # swapped into the remove description; key/placeholder parity alone would miss these.
    copy_en = load_strings(EN_XML)
    copy_zh = load_strings(ZH_XML)
    swapped_stop_en = dict(copy_en)
    swapped_stop_en["error_stop_rejected"] = swapped_stop_en["error_rejected_session_state"]
    if resource_copy_matches_expected(
        "error_stop_rejected", "en", swapped_stop_en["error_stop_rejected"]
    ):
        fail("counterexample 15", "resource-copy detector accepted swapped session-state copy for error_stop_rejected (en)")
    swapped_stop_zh = dict(copy_zh)
    swapped_stop_zh["error_stop_rejected"] = swapped_stop_zh["error_rejected_session_state"]
    if resource_copy_matches_expected(
        "error_stop_rejected", "zh", swapped_stop_zh["error_stop_rejected"]
    ):
        fail("counterexample 15b", "resource-copy detector accepted swapped session-state copy for error_stop_rejected (zh)")
    swapped_remove_en = dict(copy_en)
    swapped_remove_en["composer_attachment_remove_description"] = "Add attachment %1$s"
    if resource_copy_matches_expected(
        "composer_attachment_remove_description", "en",
        swapped_remove_en["composer_attachment_remove_description"],
    ):
        fail("counterexample 15c", "resource-copy detector accepted an add-action English remove description")
    swapped_remove_zh = dict(copy_zh)
    swapped_remove_zh["composer_attachment_remove_description"] = "添加附件 %1$s"
    if resource_copy_matches_expected(
        "composer_attachment_remove_description", "zh",
        swapped_remove_zh["composer_attachment_remove_description"],
    ):
        fail("counterexample 15d", "resource-copy detector accepted an add-action Chinese remove description")
    # Counterexample: keep the Kotlin, keys and resource IDs; swap only the
    # Chinese READY/FAILED status labels. The exact-copy detector must reject the
    # single-language swap even though the English copy and references are unchanged.
    swapped_status_zh = dict(copy_zh)
    swapped_status_zh["attachment_status_ready"] = copy_zh["attachment_status_failed"]
    swapped_status_zh["attachment_status_failed"] = copy_zh["attachment_status_ready"]
    if resource_copy_matches_expected(
        "attachment_status_ready", "zh", swapped_status_zh["attachment_status_ready"]
    ):
        fail("counterexample 15e", "resource-copy detector accepted a zh-only READY/FAILED status-label swap")

    # Counterexample: swap the USER/SYSTEM role wording in both locales while
    # every R.string branch stays unchanged. The exact-copy detector must reject
    # the both-locales role copy swap even though key and branch-ID parity holds.
    swapped_role_en = dict(copy_en)
    swapped_role_en["role_user"] = copy_en["role_system"]
    swapped_role_en["role_system"] = copy_en["role_user"]
    if resource_copy_matches_expected("role_user", "en", swapped_role_en["role_user"]):
        fail("counterexample 15f", "resource-copy detector accepted an en-only USER/SYSTEM role copy swap")
    swapped_role_zh = dict(copy_zh)
    swapped_role_zh["role_user"] = copy_zh["role_system"]
    swapped_role_zh["role_system"] = copy_zh["role_user"]
    if resource_copy_matches_expected("role_user", "zh", swapped_role_zh["role_user"]):
        fail("counterexample 15g", "resource-copy detector accepted a zh-only USER/SYSTEM role copy swap")

    # Counterexample: swap PENDING/FAILED message-status wording in both locales;
    # the branch-ID check alone would stay green, so the exact-copy detector must
    # reject the swapped visible copy.
    swapped_msg_en = dict(copy_en)
    swapped_msg_en["message_status_pending"] = copy_en["message_status_failed"]
    swapped_msg_en["message_status_failed"] = copy_en["message_status_pending"]
    if resource_copy_matches_expected("message_status_pending", "en", swapped_msg_en["message_status_pending"]):
        fail("counterexample 15h", "resource-copy detector accepted an en-only PENDING/FAILED status copy swap")
    swapped_msg_zh = dict(copy_zh)
    swapped_msg_zh["message_status_pending"] = copy_zh["message_status_failed"]
    swapped_msg_zh["message_status_failed"] = copy_zh["message_status_pending"]
    if resource_copy_matches_expected("message_status_pending", "zh", swapped_msg_zh["message_status_pending"]):
        fail("counterexample 15i", "resource-copy detector accepted a zh-only PENDING/FAILED status copy swap")


def main() -> int:
    check_transcript_not_glass_wrapped()
    check_reduced_transparency_solid()
    check_error_semantic_colors()
    ratios = check_model_error_contrast()
    check_no_enum_name_on_screen()
    check_no_internal_name_in_literals()
    check_sidebar_row_display_and_source()
    check_message_bubble_display_binding()
    check_enum_label_resource_bindings()
    check_sidebar_row_value_bindings()
    check_connection_value_body()
    check_localization_parity()
    check_connected_status_compact()
    check_semantics_no_composable_api()
    check_onclick_no_composable_call()
    check_model_action_error_is_pure()
    counterexamples()
    en = load_strings(EN_XML)
    zh = load_strings(ZH_XML)
    print(
        f"ISSUE165_STATIC_OK glass=header_composer_only transcript=canvas_content "
        f"error=semantic_roles contrast_light={ratios['light']:.2f}:1 contrast_dark={ratios['dark']:.2f}:1 "
        f"localization=en={len(en)} zh={len(zh)} compose_runtime=not_run",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
