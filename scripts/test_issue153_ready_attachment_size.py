"""Static contract for ready attachment byte counts."""
import re
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHAT = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/chat"
COORD = (CHAT / "HermesChatAttachments.kt").read_text(encoding="utf-8")
SHELL = (CHAT / "HermesChatShell.kt").read_text(encoding="utf-8")


def load_strings(path: Path) -> dict[str, str]:
    return {item.attrib["name"]: (item.text or "") for item in ET.parse(path).getroot()}


_FORMAT_SLOT = re.compile(r"%(\d+)\$([-+ 0#,(]*\d*(?:\.\d+)?)?([dsS])")


def valid_placeholders(text: str) -> list[str]:
    """Parse format placeholders via a fixed whitelist.

    `%%` is an escaped literal percent and never counts as a slot. A positional
    slot matches `%<index>$<flags/width><type>` with type one of `d`, `s`, `S`;
    flags and width such as the zero-padded width in `%2$02d` are retained in
    the matched token. Any other unconsumed `%` (an unknown conversion) raises
    instead of being skipped, so a second slot the getString call does not
    supply cannot slip past the exact slot-list comparison. Returns the matched
    slots in source order.
    """
    slots: list[str] = []
    index = 0
    while index < len(text):
        if text[index] != "%":
            index += 1
            continue
        if index + 1 < len(text) and text[index + 1] == "%":
            index += 2
            continue
        match = _FORMAT_SLOT.match(text[index:])
        if match:
            slots.append(match.group(0))
            index += match.end()
        else:
            raise AssertionError(f"unrecognised format conversion near {text[index:index + 10]!r}")
    return slots


def require(text: str, needle: str, label: str) -> None:
    if needle not in text:
        raise AssertionError(f"{label}: missing {needle!r}")


def split_args(block: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    in_string = False
    escaped = False
    current: list[str] = []
    for ch in block:
        if in_string:
            current.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            current.append(ch)
        elif ch in "([{":
            depth += 1
            current.append(ch)
        elif ch in ")]}":
            depth -= 1
            current.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if current:
        parts.append("".join(current).strip())
    return parts


def ready_size_reads_size_bytes(row: str) -> bool:
    return ("attachment.sizeBytes?.let" in row
            and "R.string.attachment_size_format" in row)


def ready_size_passes_let_value_to_format(row: str) -> bool:
    """The READY `attachment.sizeBytes?.let { ... }` expression must return the plain
    `attachment_size_format` getString result:

      - the `let` parameter (`it`) — not a hard-coded literal such as `0L` — is the
        second argument to `attachment_size_format`;
      - the getString call occupies the whole lambda body: nothing may precede it
        inside the lambda (e.g. an `if (it < 1024L) "" else ...` conditional hides the
        formatted byte count behind an empty fallback for small attachments);
      - nothing wraps the format result inside the lambda (e.g. `.take(0)` would
        truncate the formatted byte count to an empty string);
      - the lambda result feeds `.orEmpty()` directly in the READY size branch.

    The check covers the full returned expression, allowing line breaks and indentation,
    even when the inner argument, the outer row-format `BasicText` and the existing
    counterexamples are unchanged.

    The `let` matched here is the first one attached to `attachment.sizeBytes`: a
    chained `?.let(Long::toByte)?.let { ... }` keeps the same `attachment.sizeBytes`
    source and the second lambda's original body, but the `Long` byte count is truncated
    through `toByte` first, so a 512 B attachment becomes 0 B. The detector must bind
    the first `let` directly to `attachment.sizeBytes`; between `?.let` and the opening
    `{` only whitespace (and no converter reference such as `Long::toByte`) is allowed.
    """
    let_start = row.index("attachment.sizeBytes?.let")
    # Between `?.let` and the opening brace only whitespace may appear: a converter
    # reference (e.g. `Long::toByte`) here means this `let` runs before the inspected
    # lambda, so the byte count has already been narrowed to a `Byte` and may wrap to 0.
    let_tail = row[let_start + len("attachment.sizeBytes?.let"):]
    brace_open = let_tail.index("{")
    gap = let_tail[:brace_open]
    if not re.fullmatch(r"\s*", gap):
        return False
    brace_open = let_start + len("attachment.sizeBytes?.let") + brace_open
    lambda_span = _balanced_call_span(row, brace_open)
    if lambda_span is None:
        return False
    _, brace_close = lambda_span
    body = row[brace_open + 1 : brace_close]
    format_start = body.index("R.string.attachment_size_format")
    call_start = body.rindex("getString(", 0, format_start)
    # Only whitespace and the getString receiver chain (e.g. `context.`) may sit between
    # the lambda open brace and the format call: a conditional such as
    # `if (it < 1024L) "" else context.getString(...)` keeps the `it` argument and the
    # direct `.orEmpty()` suffix yet renders small attachments' size as an empty string,
    # so a prefix operand must be rejected as well as a trailing wrapper.
    prefix = body[:call_start]
    receiver = re.search(r"[A-Za-z_][A-Za-z0-9_?.]*\.?\s*$", prefix)
    if receiver:
        prefix = prefix[: receiver.start()]
    if not re.fullmatch(r"\s*", prefix):
        return False
    paren_open = body.index("(", call_start)
    call_span = _balanced_call_span(body, paren_open)
    if call_span is None:
        return False
    _, call_close = call_span
    args = [part for part in split_args(body[paren_open + 1 : call_close]) if part]
    if not args or args[0] != "R.string.attachment_size_format":
        return False
    # Second argument must be the `let` parameter (`it`), not a numeric literal.
    if len(args) < 2 or args[1] != "it":
        return False
    # No wrapper chain may sit between the getString result and the lambda close: only
    # whitespace may follow the balanced getString call inside the lambda body.
    inner_tail = body[call_close + 1 :]
    if not re.fullmatch(r"\s*", inner_tail):
        return False
    # The lambda result must reach `.orEmpty()` directly: between the paired `let`
    # closing brace and the READY branch end, only whitespace and `.orEmpty()` are
    # allowed. A wrapper such as `}?.take(0).orEmpty()` keeps the inner lambda body
    # and outer slots unchanged yet truncates the formatted byte count to an empty
    # string, so a bare suffix search for `.orEmpty()` is not sufficient.
    else_end = row.find("} else", brace_close)
    after_lambda = row[brace_close + 1 : else_end if else_end >= 0 else len(row)]
    return re.fullmatch(r"\s*\.orEmpty\(\)\s*", after_lambda) is not None


def row_format_size_slot_before_name(row: str) -> bool:
    ref_start = row.index("R.string.attachment_row_format")
    call_start = row.rindex("getString(", 0, ref_start)
    call = row[call_start:]
    paren_open = call.index("(")
    depth = 0
    in_string = False
    escaped = False
    close = -1
    for index in range(paren_open, len(call)):
        ch = call[index]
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
            if depth == 0:
                close = index
                break
    if close < 0:
        return False
    args = [part for part in split_args(call[paren_open + 1:close]) if part]
    if not args or args[0] != "R.string.attachment_row_format":
        return False
    args = args[1:]
    if len(args) != 4:
        return False
    # %1$s status label, %2$s failure reason, %3$s size, %4$s filename; each slot
    # must receive its bound value, not an empty literal, in this fixed order.
    return (args[0] == "attachment.status.attachmentStatusLabel()"
            and args[1] == "reason"
            and args[2] == "size"
            and args[3] == "name")


def _active_numeric_slot_suffix(text: str):
    """Return the text after the single non-escaped `%1$d` slot, skipping `%%` pairs.

    An escaped `%%1$d` renders as a fixed literal `%1$d` and must not supply the
    byte unit; the unit is bound to the one active numeric slot only.
    """
    index = 0
    while index < len(text):
        if text[index] != "%":
            index += 1
            continue
        if index + 1 < len(text) and text[index + 1] == "%":
            index += 2
            continue
        match = re.match(r"%1\$d", text[index:])
        if match:
            return text[index + match.end():]
        index += 1
    return None


def size_format_binds_decimal_bytes(text: str) -> bool:
    """`attachment_size_format` must bind exactly one decimal byte-count slot
    `%1$d` and mark it with the bare byte unit `B` in every locale.

    The slot list must match `[%1$d]` exactly: an extra second slot has no
    matching argument in the getString call, so formatting would throw
    `MissingFormatArgumentException`. The unit read from the active slot's own
    suffix must be bare `B`: `KB`/`MB` keep a valid `%1$d` and the letter `B`,
    but the Kotlin layer stores raw bytes without a unit conversion, so a
    512-byte attachment would be mislabelled 512 KB. A slash suffix such as
    `B/s` marks a transfer rate and is rejected; the unit is not matched by an
    independent global `B` search that could pick up an escaped-literal `B`."""
    if valid_placeholders(text) != ["%1$d"]:
        return False
    suffix = _active_numeric_slot_suffix(text)
    if suffix is None:
        return False
    return re.match(r"\s*B\s*[)）]?\s*$", suffix) is not None


def row_format_slots_in_order(text: str) -> bool:
    """`attachment_row_format` must keep the four slots in fixed order: status
    `%1$s`, failure reason `%2$s`, size `%3$s`, filename `%4$s`; the size slot
    must appear before the filename slot."""
    return valid_placeholders(text) == ["%1$s", "%2$s", "%3$s", "%4$s"]


def basic_text_attachment_block(row: str) -> str:
    """Balanced `BasicText(...)` block carrying the attachment row testTag."""
    start = row.index("BasicText(")
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(row)):
        ch = row[index]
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
            if depth == 0:
                return row[start : index + 1]
    return row[start:]


def _balanced_call_span(text: str, open_index: int) -> tuple[int, int] | None:
    """Return (open paren index, matching close paren index) for the call opened at
    `open_index`; parens/braces/strings are tracked the same way as split_args."""
    depth = 0
    in_string = False
    escaped = False
    for index in range(open_index, len(text)):
        ch = text[index]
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
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                return open_index, index
    return None


def row_text_directly_uses_format(block: str) -> bool:
    """The tagged attachment BasicText must bind `text` directly to the row-format
    getString result. The whole top-level `text = ...` argument is extracted: a wrapper
    such as `name.takeLast(name.length)` around `getString(...)` keeps the resource and
    four arguments in the source but displays only the filename, dropping status, reason
    and size; an outer wrapper must therefore be rejected.

    Checks performed on the same getString call:
      - first argument is R.string.attachment_row_format;
      - the remaining four arguments are status label, reason, size, name in order;
      - only whitespace sits between the call's closing `)` and the `text` argument's
        trailing separator (comma or the BasicText closing paren).
    """
    if "hermes-chat-attachment-" not in block:
        return False
    text_eq = re.search(r"text\s*=\s*", block)
    if text_eq is None:
        return False
    arg_start = text_eq.end()
    # Locate the getString call that supplies the row-format resource.
    getstring = block.find("context.getString(", arg_start)
    if getstring < 0:
        return False
    # The top-level text argument must begin at this getString call: anything between
    # `text =` and the call (e.g. `name.takeIf { ... } ?: `, a `?.`/`?:` chain, or a
    # method wrapper) means the row-format result is only a fallback or nested operand
    # and the displayed value can skip the status, reason and size slots.
    if not re.fullmatch(r"\s*", block[arg_start:getstring]):
        return False
    paren_open = block.index("(", getstring)
    span = _balanced_call_span(block, paren_open)
    if span is None:
        return False
    _, close = span
    args = [part for part in split_args(block[paren_open + 1 : close]) if part]
    if not args or args[0] != "R.string.attachment_row_format":
        return False
    args = args[1:]
    if len(args) != 4:
        return False
    if not (args[0] == "attachment.status.attachmentStatusLabel()"
            and args[1] == "reason"
            and args[2] == "size"
            and args[3] == "name"):
        return False
    # The getString close paren must end the top-level text argument: only whitespace may
    # follow it up to the next comma (argument separator) or the BasicText closing `)`.
    tail = block[close + 1 :]
    separator = re.search(r"[,)]", tail)
    if separator is None:
        return False
    return re.fullmatch(r"\s*", tail[: separator.start()]) is not None


# #153: display measured bytes before a potentially ellipsized filename.
ready = COORD.split("val ready = ComposerAttachmentState(", 1)[1].split(")", 1)[0]
require(ready, "sizeBytes = envelope.identity.size", "prepared byte count")
row = SHELL.split("items(attachmentState) { attachment ->", 1)[1].split("if (canRemove", 1)[0]
for needle in ('val size = if (attachment.status == ComposerAttachmentStatus.READY)',
               'R.string.attachment_size_format',
               'R.string.attachment_row_format', 'attachment.status.attachmentStatusLabel()',
               'maxLines = 2', 'overflow = TextOverflow.Ellipsis'):
    require(row, needle, "ready attachment size and bounded filename")

if not ready_size_reads_size_bytes(row):
    raise AssertionError("ready branch must read attachment.sizeBytes and format it via attachment_size_format")
if not ready_size_passes_let_value_to_format(row):
    raise AssertionError("attachment.sizeBytes?.let value (`it`) must be passed to attachment_size_format, not a hard-coded literal")
if not row_format_size_slot_before_name(row):
    raise AssertionError("attachment_row_format must pass computed `size` as the size slot before `name`")
attachment_block = basic_text_attachment_block(row)
if not row_text_directly_uses_format(attachment_block):
    raise AssertionError("attachment BasicText `text` must bind directly to the row-format getString result")

# Resource-level format contract (per locale): the Kotlin layer still computes and
# passes `size`, but the READY row can stop showing it if the resource drops the
# size slot, or the byte count can render as a non-numeric/unit-less label if the
# size format loses `%1$d` or the byte unit.
for locale in ("values", "values-zh-rCN"):
    strings = load_strings(ROOT / "android/app/src/main/res" / locale / "strings.xml")
    if not size_format_binds_decimal_bytes(strings["attachment_size_format"]):
        raise AssertionError(
            f"attachment_size_format in {locale} must bind the %1$d decimal byte count and keep the byte unit"
        )
    if not row_format_slots_in_order(strings["attachment_row_format"]):
        raise AssertionError(
            f"attachment_row_format in {locale} must keep status, reason, size, filename slots in order, "
            "with the size slot (%3$s) before the filename slot (%4$s)"
        )

# Counterexamples: keep the READY size computation but empty the size argument
# in the row format; the slot check must fail even though every format resource
# fragment still appears in the source.
good_row = '''
val size = if (attachment.status == ComposerAttachmentStatus.READY) {
    attachment.sizeBytes?.let {
        context.getString(R.string.attachment_size_format, it)
    }.orEmpty()
} else ""
BasicText(
    text = context.getString(
        R.string.attachment_row_format,
        attachment.status.attachmentStatusLabel(), reason, size, name,
    ),
    modifier = Modifier.testTag("hermes-chat-attachment-${attachment.selectionId}"),
)
'''
if not row_format_size_slot_before_name(good_row):
    raise AssertionError("counterexample: good row fixture was rejected")
if not ready_size_reads_size_bytes(good_row):
    raise AssertionError("counterexample: good row fixture misses sizeBytes source")
if not ready_size_passes_let_value_to_format(good_row):
    raise AssertionError("counterexample: good row fixture does not pass `it` to attachment_size_format")
if not row_text_directly_uses_format(basic_text_attachment_block(good_row)):
    raise AssertionError("counterexample: good row fixture does not bind text directly to the row format")

# Counterexample: keep the size computation and all four row-format slots, but wrap the
# getString result behind a filename-only `takeIf` entry; the size and reason disappear
# from the displayed row even though every format fragment still appears in the source.
bad_display_row = good_row.replace(
    "text = context.getString(",
    "text = name.takeIf { it.isNotBlank() } ?: context.getString(",
    1,
)
if row_text_directly_uses_format(basic_text_attachment_block(bad_display_row)):
    raise AssertionError("counterexample: detector missed a filename-only wrapper around the row format")

# Counterexample: keep the resource reference, the four row-format arguments and the
# inner byte-count computation unchanged, but wrap only the getString result in
# `name.length`-preserving `takeLast` so the row displays the filename alone; the
# status label, failure reason and size are lost even though the source still lists every
# format fragment and argument.
bad_take_last_row = good_row.replace(
    "    ),\n",
    "    ).takeLast(name.length),\n",
    1,
)
if row_text_directly_uses_format(basic_text_attachment_block(bad_take_last_row)):
    raise AssertionError("counterexample: detector missed a takeLast wrapper around the row-format text argument")

bad_row = good_row.replace("reason, size, name", 'reason, "", name')
if row_format_size_slot_before_name(bad_row):
    raise AssertionError("counterexample: detector missed an empty size slot in the row format")

# Counterexample: keep the status label, size computation and filename slots, but
# clear only the second (reason) slot; failureCode attachments would lose their
# reason while every format resource fragment still appears in the source.
bad_reason_row = good_row.replace(
    "attachment.status.attachmentStatusLabel(), reason, size, name",
    'attachment.status.attachmentStatusLabel(), "", size, name',
)
if row_format_size_slot_before_name(bad_reason_row):
    raise AssertionError("counterexample: detector missed an empty reason slot in the row format")

# Counterexample: keep the sizeBytes source, the format resource reference and
# every outer row-format slot intact, but replace the inner `let` value with a
# hard-coded `0L`; the byte-count detector must reject this implementation.
# The legacy source-only check still accepts it (that was the reported gap),
# so only the inner-argument detector is asserted here.
bad_inner_row = good_row.replace(
    "context.getString(R.string.attachment_size_format, it)",
    "context.getString(R.string.attachment_size_format, 0L)",
)
if ready_size_passes_let_value_to_format(bad_inner_row):
    raise AssertionError("counterexample: detector missed a hard-coded 0L size argument to attachment_size_format")

# Counterexample: keep the sizeBytes source, the resource reference, the inner `it`
# argument and every outer row-format slot intact, but wrap only the format result in
# `.take(0)`; the non-zero READY byte count displays as an empty string even though
# the inner argument, the outer BasicText and the existing counterexamples are unchanged.
bad_take_zero_row = good_row.replace(
    "context.getString(R.string.attachment_size_format, it)",
    "context.getString(R.string.attachment_size_format, it).take(0)",
)
if ready_size_passes_let_value_to_format(bad_take_zero_row):
    raise AssertionError("counterexample: detector missed a `.take(0)` wrapper around the formatted attachment size")

# Counterexample: keep the inner `let` body, the sizeBytes source, every outer
# row-format slot and the BasicText unchanged, but insert a `.take(0)` wrapper
# between the `let` close brace and `.orEmpty()`; the non-zero READY byte count
# still displays as an empty string even though the lambda body never changes.
bad_after_lambda_wrapper_row = good_row.replace(
    "}.orEmpty()",
    "}?.take(0).orEmpty()",
    1,
)
if ready_size_passes_let_value_to_format(bad_after_lambda_wrapper_row):
    raise AssertionError("counterexample: detector missed a wrapper between the let close brace and .orEmpty()")

# Counterexample: keep the sizeBytes source, the inner `it` argument, every outer
# row-format slot and the BasicText unchanged, but insert only a size threshold
# conditional before the format call; a small READY attachment then renders an empty
# size even though the argument, the direct `.orEmpty()` suffix and the outer slots
# never change, so the detector must reject a conditional prefix inside the lambda.
bad_prefix_condition_row = good_row.replace(
    "context.getString(R.string.attachment_size_format, it)",
    'if (it < 1024L) "" else context.getString(R.string.attachment_size_format, it)',
)
if ready_size_passes_let_value_to_format(bad_prefix_condition_row):
    raise AssertionError("counterexample: detector missed a conditional prefix before the format call")

# Counterexample: keep the sizeBytes source, the inner `it` argument, the getString
# format resource, the direct `.orEmpty()` suffix and every outer row-format slot, but
# insert a `Long::toByte` converter on the first `let` and move the inspected lambda to a
# second `?.let`. The first lambda's original body still looks intact to a bare brace
# search, yet the non-zero READY byte count has already been narrowed to a `Byte` and
# can wrap to 0 B; the detector must bind the first `let` directly to `sizeBytes` and
# reject a converter reference between `?.let` and `{`.
bad_to_byte_chain_row = good_row.replace(
    "attachment.sizeBytes?.let {\n",
    "attachment.sizeBytes?.let(Long::toByte)?.let {\n",
    1,
)
if ready_size_passes_let_value_to_format(bad_to_byte_chain_row):
    raise AssertionError("counterexample: detector missed a Long::toByte converter on a chained double let")

# Resource-format counterexamples: good fixtures are accepted, then the same
# slot drop applied to both locales together must be rejected.
good_size_fmt = " (%1$d B)"
good_row_fmt = "%1$s%2$s%3$s: %4$s"
if not size_format_binds_decimal_bytes(good_size_fmt):
    raise AssertionError("counterexample: good attachment_size_format fixture was rejected")
if not row_format_slots_in_order(good_row_fmt):
    raise AssertionError("counterexample: good attachment_row_format fixture was rejected")

# Both locales drop the size slot (%3$s) at once: the Kotlin layer still
# computes and passes `size`, but the READY row no longer displays it; the
# detector must reject the row format even though both locales keep the same
# remaining placeholder sequence 1, 2, 4.
bad_row_fmt_missing_size = "%1$s%2$s%4$s"
if row_format_slots_in_order(bad_row_fmt_missing_size):
    raise AssertionError(
        "counterexample: detector accepted a row format that lost the size slot in both locales"
    )

# The size format binds a string slot instead of the decimal byte count, or
# drops the byte unit; either renders the READY size as a non-numeric or
# unit-less label while the Kotlin byte-count argument is still passed.
bad_size_fmt_string_slot = " (%1$s B)"
bad_size_fmt_no_unit = " (%1$d)"
bad_size_fmt_kilobytes = " (%1$d KB)"
bad_size_fmt_extra_slot = " (%1$d B) %2$d"
# Width/flag conversion: `%2$02d` is a zero-padded width-2 decimal. The old
# scanner only accepted `[sd]` after `$`, ignored the `0`, and dropped this
# second slot from the list; the getString call passes one byte-count argument,
# so formatting would raise MissingFormatArgumentException.
bad_size_fmt_width_slot = " (%1$d B) %2$02d"
# `B/s` is a transfer-rate unit: the slot list stays `[%1$d]` and a letter-only
# global match still sees `B`, but the Kotlin layer stores raw bytes and the
# size must not be labelled a rate. The active slot's suffix must be bare B.
bad_size_fmt_rate_unit = " (%1$d B/s)"
# Escaped-literal trap: `%%1$d B` renders a fixed `%1$d` with a `B`, while the
# active numeric slot uses `KB`. The unit must come from the active slot's own
# suffix, not an independent global `B` search.
bad_size_fmt_escaped_unit = "(%%1$d B: %1$d KB)"
if size_format_binds_decimal_bytes(bad_size_fmt_string_slot):
    raise AssertionError("counterexample: detector accepted a non-decimal slot in attachment_size_format")
if size_format_binds_decimal_bytes(bad_size_fmt_no_unit):
    raise AssertionError("counterexample: detector accepted attachment_size_format without the byte unit")
if size_format_binds_decimal_bytes(bad_size_fmt_kilobytes):
    raise AssertionError("counterexample: detector accepted KB (converted unit) for a raw byte count")
if size_format_binds_decimal_bytes(bad_size_fmt_extra_slot):
    raise AssertionError("counterexample: detector accepted an extra unmatched slot in attachment_size_format")
if size_format_binds_decimal_bytes(bad_size_fmt_width_slot):
    raise AssertionError("counterexample: detector accepted a width/flag decimal slot in attachment_size_format")
if size_format_binds_decimal_bytes(bad_size_fmt_rate_unit):
    raise AssertionError("counterexample: detector accepted a transfer-rate unit B/s for a raw byte count")
if size_format_binds_decimal_bytes(bad_size_fmt_escaped_unit):
    raise AssertionError("counterexample: detector matched an escaped-literal B instead of the active slot's KB unit")

print("ISSUE153_STATIC_OK")
