"""Static contract for ready attachment byte counts."""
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
    # %3$s is the size and %4$s the filename; the size slot must receive the
    # computed `size`, not an empty literal, and must precede `name`.
    return args[2] == "size" and args[3] == "name"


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
if not row_format_size_slot_before_name(row):
    raise AssertionError("attachment_row_format must pass computed `size` as the size slot before `name`")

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
)
'''
if not row_format_size_slot_before_name(good_row):
    raise AssertionError("counterexample: good row fixture was rejected")
if not ready_size_reads_size_bytes(good_row):
    raise AssertionError("counterexample: good row fixture misses sizeBytes source")

bad_row = good_row.replace("reason, size, name", 'reason, "", name')
if row_format_size_slot_before_name(bad_row):
    raise AssertionError("counterexample: detector missed an empty size slot in the row format")

print("ISSUE153_STATIC_OK")
