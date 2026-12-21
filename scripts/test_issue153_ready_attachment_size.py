"""Static contract for ready attachment byte counts."""
import re
from pathlib import Path

CHAT = Path(__file__).resolve().parents[1] / "android/app/src/main/java/io/github/hermesandroid/ui/chat"
COORD = (CHAT / "HermesChatAttachments.kt").read_text(encoding="utf-8")
SHELL = (CHAT / "HermesChatShell.kt").read_text(encoding="utf-8")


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
    """The `sizeBytes?.let { ... }` value (`it`) must be the argument passed to
    `attachment_size_format`; a hard-coded literal such as `0L` must be rejected
    even though the source still references `sizeBytes`, the format resource,
    and the outer row-format slots unchanged.
    """
    let_start = row.index("attachment.sizeBytes?.let")
    format_start = row.index("R.string.attachment_size_format", let_start)
    call_start = row.rindex("getString(", let_start, format_start)
    paren_open = row.index("(", call_start)
    depth = 0
    in_string = False
    escaped = False
    close = -1
    for index in range(paren_open, len(row)):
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
                close = index
                break
    if close < 0:
        return False
    args = [part for part in split_args(row[paren_open + 1:close]) if part]
    if not args or args[0] != "R.string.attachment_size_format":
        return False
    # Second argument must be the `let` parameter (`it`), not a numeric literal.
    return len(args) >= 2 and args[1] == "it"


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


def row_text_directly_uses_format(block: str) -> bool:
    """The tagged attachment BasicText must bind `text` directly to the row-format
    getString result. A wrapper such as `name.takeIf { ... } ?: getString(...)`
    displays the filename alone and drops the size and reason slots."""
    if "hermes-chat-attachment-" not in block:
        return False
    return re.search(r"text\s*=\s*context\.getString\(", block) is not None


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

print("ISSUE153_STATIC_OK")
