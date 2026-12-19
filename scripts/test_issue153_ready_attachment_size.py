"""Static contract for ready attachment byte counts."""
from pathlib import Path

CHAT = Path(__file__).resolve().parents[1] / "android/app/src/main/java/io/github/hermesandroid/ui/chat"
COORD = (CHAT / "HermesChatAttachments.kt").read_text(encoding="utf-8")
SHELL = (CHAT / "HermesChatShell.kt").read_text(encoding="utf-8")


def require(text: str, needle: str, label: str) -> None:
    if needle not in text:
        raise AssertionError(f"{label}: missing {needle!r}")


# #153: display measured bytes before a potentially ellipsized filename.
ready = COORD.split("val ready = ComposerAttachmentState(", 1)[1].split(")", 1)[0]
require(ready, "sizeBytes = envelope.identity.size", "prepared byte count")
row = SHELL.split("items(attachmentState) { attachment ->", 1)[1].split("if (canRemove", 1)[0]
for needle in ('val size = if (attachment.status == ComposerAttachmentStatus.READY)',
               'attachment.sizeBytes?.let { " ($it B)" }.orEmpty()',
               'text = "${attachment.status.name.lowercase()}$reason$size: $name",',
               'maxLines = 2', 'overflow = TextOverflow.Ellipsis'):
    require(row, needle, "ready attachment size and bounded filename")
print("ISSUE153_STATIC_OK")
