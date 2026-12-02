"""Fail-closed lexical contracts for bounded Kotlin production seams.

This does not compile, transpile, or execute Kotlin. Full-body token contracts
bind the token stream of a small production seam; they deliberately reject
edits until the contract is reconsidered. Whitespace/non-nested comments are
ignored: this is lexical evidence, not a Kotlin parser or semantic/runtime proof.
Mutation controls in the callers demonstrate what these checks catch.
"""
from __future__ import annotations

import json
import re

_TOKEN = re.compile(
    r'//[^\n]*|/\*[\s\S]*?\*/|"""[\s\S]*?"""|"(?:\\.|[^"\\])*"'
    r"|'(?:\\.|[^'\\])*'|[A-Za-z_]\w*|\d+(?:L)?|[^\s]"
)


def tokens(source: str) -> list[str]:
    return [match.group() for match in _TOKEN.finditer(source)
            if not match.group().startswith(("//", "/*"))]


def balanced(items: list[str], start: int, opening: str, closing: str) -> tuple[list[str], int]:
    if items[start] != opening:
        raise AssertionError(f"expected {opening}, got {items[start]}")
    depth = 1
    for end in range(start + 1, len(items)):
        depth += (items[end] == opening) - (items[end] == closing)
        if depth == 0:
            return items[start + 1:end], end + 1
    raise AssertionError(f"unterminated Kotlin {opening}")


def position(items: list[str], fragment: str) -> int:
    wanted = tokens(fragment)
    for start in range(len(items) - len(wanted) + 1):
        if items[start:start + len(wanted)] == wanted:
            return start
    raise AssertionError(f"missing production tokens: {fragment}")


def body(source: str, name: str) -> list[str]:
    items = tokens(source)
    start = position(items, f"fun {name}(")
    _, after_parameters = balanced(items, start + 2, "(", ")")
    for index in range(after_parameters, len(items)):
        if items[index] == "=":
            raise AssertionError(f"{name}: expected a block body, not an expression")
        if items[index] == "{":
            return balanced(items, index, "{", "}")[0]
    raise AssertionError(f"missing production body: {name}")


def block_after(items: list[str], fragment: str) -> list[str]:
    start = position(items, fragment) + len(tokens(fragment))
    return balanced(items, start, "{", "}")[0]


def require_tokens(actual: list[str], expected: str, seam: str) -> None:
    wanted = tokens(expected)
    if actual != wanted:
        first = next((i for i, pair in enumerate(zip(actual, wanted)) if pair[0] != pair[1]),
                     min(len(actual), len(wanted)))
        raise AssertionError(
            f"{seam}: production token contract changed at {first}; "
            f"actual={actual[first:first + 12]!r}, expected={wanted[first:first + 12]!r}. "
            "This is source evidence, not Kotlin execution."
        )


def require_body(source: str, name: str, expected: str) -> None:
    require_tokens(body(source, name), expected, name)


def require_order(items: list[str], *fragments: str) -> None:
    previous = -1
    for fragment in fragments:
        current = position(items, fragment)
        if current <= previous:
            raise AssertionError(f"production operation is out of order: {fragment}")
        previous = current


def launch_gate(source: str) -> str:
    """Read only the production Kotlin constant; never run a Kotlin program."""
    items = tokens(source)
    start = position(items, "private const val LAUNCH_GATE =") + 5
    end = position(items, "const val OWNER_ENV =")
    expression = items[start:end]
    if not expression or expression[1::2] != ["+"] * (len(expression) // 2):
        raise AssertionError("launch gate must be a concatenation of literals")
    if len(expression) % 2 != 1 or any(not part.startswith('"') for part in expression[::2]):
        raise AssertionError("launch gate must contain only string literals")
    return "".join(json.loads(part.replace(r"\$", "$")) for part in expression[::2])
