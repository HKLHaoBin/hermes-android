#!/usr/bin/env python3
"""Focused Issue #41 Compose attachment source contract checks."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JAVA = ROOT / "android/app/src/main/java/io/github/hermesandroid"
ATTACH = (JAVA / "AttachmentCapabilityAdapter.kt").read_text(encoding="utf-8")
STATE = (JAVA / "ui/HermesUiState.kt").read_text(encoding="utf-8")
PORT = (JAVA / "ui/HermesFeaturePort.kt").read_text(encoding="utf-8")
HOST = (JAVA / "ui/chat/HermesChatHost.kt").read_text(encoding="utf-8")
SHELL = (JAVA / "ui/chat/HermesChatShell.kt").read_text(encoding="utf-8")
COORD = (JAVA / "ui/chat/HermesChatAttachments.kt").read_text(encoding="utf-8")
UI_TEST = (ROOT / "android/app/src/test/java/io/github/hermesandroid/ui/HermesUiContractTest.kt").read_text(encoding="utf-8")


def require(text: str, needle: str, label: str) -> None:
    if needle not in text:
        raise AssertionError(f"{label}: missing {needle!r}")


for state in ("PREPARING", "UPLOADING", "CONFIRMED", "FAILED", "UNCERTAIN"):
    require(STATE, state, "composer state")
for needle in ("HermesChatAttachmentHost", "requestContentUri", "HermesChatAttachmentAdapter"):
    require(HOST + COORD, needle, "typed picker seam")
require(ATTACH, "AttachmentCapabilityAdapter", "typed adapter contract")
for needle in ("adapter.prepare", "delivery_requires_send_turn_boundary"):
    require(COORD, needle, "adapter coordinator")
for needle in ("ComposerAttachmentStatus.CONFIRMED", "ComposerAttachmentStatus.UNCERTAIN"):
    require(STATE + COORD + SHELL, needle, "delivery state handling")
for needle in (
    "attachmentOperation",
    "attachmentSendRequest",
    "AttachmentOperation(fence.sessionId, operationToken)",
    "remoteReference",
):
    require(PORT + STATE, needle, "typed send fencing")
for needle in ("confirmedBindings", "attachmentOperation =", "hermes-chat-attachment", "remember(session?.fence"):
    require(SHELL, needle, "Compose attachment wiring")
for needle in ("remoteReference", "currentOperationAttachmentBindingIsAccepted"):
    require(UI_TEST, needle, "typed UI attachment contract")
for needle in ("AttachmentDeliveryClaim.Existing", "AttachmentDeliveryState.CONFIRMED", "AttachmentDeliveryState.UNCERTAIN"):
    require(ATTACH, needle, "adapter custody contract")
if "ACTION_OPEN_DOCUMENT" in (HOST + SHELL + COORD) or "ContentResolver" in (HOST + SHELL + COORD):
    raise AssertionError("Compose layer must use the typed picker seam, not platform picker/runtime calls")
if "adapter.deliver" in COORD or "submitTurn(" in COORD:
    raise AssertionError("picker seam must not submit a turn")

print("ISSUE41_STATIC_OK typed_picker=present confirmed_only_send=true duplicate_custody=adapter_owned")
