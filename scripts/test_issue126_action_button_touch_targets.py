#!/usr/bin/env python3
"""Production-connected static contract for Issue #126 action-button touch targets.

Runtime Compose UI coverage is skipped in this checkout: the module has no
androidTest source set, Compose UI test dependency, instrumentation runner,
emulator target, or Gradle wrapper. This checks the actual shared Box modifier
chain and every caller modifier without claiming measured semantics bounds.
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/chat/HermesChatShell.kt"
SESSION_ACTIONS = (
    ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/chat/HermesSessionActions.kt"
)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def without_comments(source: str) -> str:
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", source)


def normalized(source: str) -> str:
    return "".join(without_comments(source).split())


def balanced_content(source: str, open_index: int, open_char: str, close_char: str) -> str:
    depth = 0
    in_string = False
    escaped = False
    for index in range(open_index, len(source)):
        char = source[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == open_char:
            depth += 1
        elif char == close_char:
            depth -= 1
            if depth == 0:
                return source[open_index + 1 : index]
    raise AssertionError(f"Unclosed {open_char}...{close_char} block at index {open_index}")


def function_body(source: str, signature: str) -> str:
    signature_start = source.find(signature)
    require(signature_start >= 0, f"Missing function {signature}")
    body_start = source.find("{", signature_start)
    require(body_start > signature_start, f"Missing body for {signature}")
    return balanced_content(source, body_start, "{", "}")


def call_arguments(source: str, marker: str) -> str:
    marker_start = source.find(marker)
    require(marker_start >= 0, f"Missing call {marker}")
    open_paren = marker_start + len(marker) - 1
    require(source[open_paren] == "(", f"Expected open paren after {marker}")
    return balanced_content(source, open_paren, "(", ")")


def action_button_calls(source: str) -> list[str]:
    calls = []
    from_index = 0
    while True:
        marker_start = source.find("ActionButton(", from_index)
        if marker_start < 0:
            break
        if not source[:marker_start].rstrip().endswith("fun"):
            open_paren = marker_start + len("ActionButton")
            calls.append(balanced_content(source, open_paren, "(", ")"))
        from_index = marker_start + len("ActionButton(")
    return calls


def top_level_arguments(arguments: str) -> list[str]:
    parts = []
    start = 0
    parens = braces = brackets = 0
    in_string = False
    escaped = False
    for index, char in enumerate(arguments):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "(":
            parens += 1
        elif char == ")":
            parens -= 1
        elif char == "{":
            braces += 1
        elif char == "}":
            braces -= 1
        elif char == "[":
            brackets += 1
        elif char == "]":
            brackets -= 1
        elif char == "," and parens == 0 and braces == 0 and brackets == 0:
            parts.append(arguments[start:index])
            start = index + 1
    tail = arguments[start:].strip()
    if tail:
        parts.append(tail)
    return [part.strip() for part in parts]


def named_argument(arguments: str, name: str) -> str | None:
    pattern = re.compile(rf"^{re.escape(name)}\s*=")
    for part in top_level_arguments(arguments):
        if pattern.match(part):
            return part.split("=", 1)[1].strip()
    return None


def main() -> int:
    shell = without_comments(SHELL.read_text(encoding="utf-8"))
    action_button = function_body(shell, "internal fun ActionButton(")
    box_arguments = call_arguments(action_button, "Box(")
    modifier = named_argument(box_arguments, "modifier")
    if modifier is None:
        raise AssertionError("ActionButton Box must keep its modifier argument")
    chain = normalized(modifier)

    require(
        chain.startswith("modifier.widthIn(min=48.dp).heightIn(min=48.dp).clip("),
        f"Minimum width and height must be the first constraints on the clickable Box: {chain}",
    )
    ordered_anchors = (
        ".background(buttonColor)",
        ".border(",
        ".semantics{",
        "contentDescription=description",
        "role=Role.Button}",
        ".testTag(tag)",
        ".clickable(enabled=enabled,role=Role.Button,onClick=onClick)",
        ".padding(horizontal=HermesSpacing.Medium,vertical=HermesSpacing.Small)",
    )
    previous = chain.find(".clip(")
    require(previous >= 0, "Missing clip after minimum constraints")
    for anchor in ordered_anchors:
        position = chain.find(anchor, previous + 1)
        require(position > previous, f"{anchor} must follow the preceding modifier anchor: {chain}")
        previous = position
    expected_padding = ".padding(horizontal=HermesSpacing.Medium,vertical=HermesSpacing.Small)"
    require(chain.endswith(expected_padding), f"The clickable padding must remain inside the hit target: {chain}")
    for needle in (".widthIn(", ".heightIn(", ".clickable(", ".padding("):
        require(
            chain.count(needle) == 1,
            f"Expected exactly one {needle} modifier on the shared button: {chain}",
        )
    for token in (
        ".width(",
        ".height(",
        ".size(",
        ".requiredWidth(",
        ".requiredHeight(",
        ".requiredSize(",
        ".widthIn(max",
        ".heightIn(max",
        ".sizeIn(",
        ".defaultMinSize(",
    ):
        require(token not in chain, f"ActionButton must not narrow its minimum hit target with {token}")
    require(
        (named_argument(box_arguments, "contentAlignment") or "").strip() == "Alignment.Center",
        "ActionButton Box must retain centered content",
    )

    session_actions = without_comments(SESSION_ACTIONS.read_text(encoding="utf-8"))
    calls = action_button_calls(shell) + action_button_calls(session_actions)
    require(len(calls) >= 8, f"Expected the shared action-button variants, found {len(calls)}")
    actual_tags = [(named_argument(call, "tag") or "").strip() for call in calls]
    for tag in (
        '"hermes-chat-session-info"',
        '"hermes-chat-console"',
        '"hermes-chat-remove-${attachment.selectionId}"',
        '"hermes-chat-attachment"',
        '"hermes-chat-send"',
        '"hermes-chat-stop"',
        '"hermes-sessions"',
        '"hermes-session-$tag"',
    ):
        require(tag in actual_tags, f"Missing shared ActionButton variant {tag}")

    safe_caller_modifiers = {
        normalized("Modifier.align(Alignment.End)"),
        normalized("Modifier.heightIn(min = 48.dp)"),
        normalized("Modifier.fillMaxWidth().heightIn(min = 48.dp)"),
    }
    for call in calls:
        for required in ("label", "description", "tag", "enabled", "onClick", "surface"):
            require(named_argument(call, required) is not None, f"ActionButton call is missing {required}: {call}")
        caller_modifier = named_argument(call, "modifier")
        if caller_modifier is not None:
            require(
                normalized(caller_modifier) in safe_caller_modifiers,
                f"Caller modifier could shrink the shared button hit target: {caller_modifier}",
            )

    attachments = [call for call in calls if (named_argument(call, "tag") or "").strip() == '"hermes-chat-attachment"']
    require(len(attachments) == 1, "Missing unique compact attachment ActionButton")
    attachment_call = attachments[0]
    require((named_argument(attachment_call, "label") or "").strip() == '"📎"', "Attachment label changed")
    require(
        (named_argument(attachment_call, "description") or "").strip() == "stringResource(R.string.composer_attachment_description)",
        "Attachment semantics description changed",
    )
    require((named_argument(attachment_call, "enabled") or "").strip() == "canPick", "Attachment enabled state changed")
    require(
        (named_argument(attachment_call, "onClick") or "").strip() == "onPickAttachment",
        "Attachment callback changed",
    )
    require(
        named_argument(attachment_call, "modifier") is None,
        "Compact attachment button must not add a shrinking caller modifier",
    )

    print(
        f"ISSUE126_ACTION_BUTTON_STATIC_OK variants={len(calls)} min_width=48dp min_height=48dp "
        "modifier_order=checked caller_modifiers=checked compact_attachment=checked compose_runtime=skipped"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
