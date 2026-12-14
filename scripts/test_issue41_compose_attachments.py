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


for state in ("PREPARING", "READY", "UPLOADING", "CONFIRMED", "FAILED", "UNCERTAIN"):
    require(STATE, state, "composer state")
for needle in ("HermesChatAttachmentHost", "requestContentUri", "HermesChatAttachmentAdapter"):
    require(HOST + COORD, needle, "typed picker seam")
require(ATTACH, "AttachmentCapabilityAdapter", "typed adapter contract")
picker = COORD[COORD.index("fun select("):COORD.index("fun canSend(")]
for needle in ("adapter.prepare(operation, contentUri)", "previous.item.status != ComposerAttachmentStatus.FAILED",
               "prepared.attachment", "envelope.operation != operation", "ComposerAttachmentStatus.READY",
               "attachmentId = envelope.identity.attachmentId), attachment)"):
    require(picker, needle, "retryable picker preparation")
if ".send(" in picker or "delivery_requires_send_turn_boundary" in COORD:
    raise AssertionError("selection must retain Ready bytes without submitting or fabricating failure")
for needle in ("mutableStateOf(emptyList<Selection>())", "unresolved(retained) + selections.map",
               "unresolved(composer.attachments).isNotEmpty()", "it.operation != operation",
               "it.item.status != ComposerAttachmentStatus.READY", "retained.map { it.attachmentId }.toSet() == ids.toSet()",
               "val prepared = selections.map", "AttachmentSendRequest(AttachmentDraft(operation, text, prepared.map"):
    require(COORD, needle, "observable all-or-nothing selection")
port = COORD[COORD.index("internal class AttachmentFeaturePort"):COORD.index("internal fun AttachmentDraft.sendResult")]
require(COORD, "typealias HermesChatAttachmentAdapter = AttachmentCapabilityAdapter", "native adapter")
require(port, "intent.attachmentSendRequest ?: return delegate.send(intent)", "plain-only delegation")
if port.count("adapter.send(request)") != 1 or port.count(".send(") != 2:
    raise AssertionError("one native owner, no second feature send")
for needle in ("delivery.operation != operation", "delivery.identities.toSet() != expected",
               "receipts.map { it.identity }.toSet() != expected", "val bindings = receipts.map",
               "delivery.turnReference.turnId", "attachmentDelivery = delivery", "is AttachmentDeliveryResult.Uncertain",
               "confirmed.draftRetention == AttachmentDraftRetention.CLEARED", "confirmed.operation == draft.operation",
               "attachmentDelivery == null && message.attachmentBindings.isEmpty()"):
    require(COORD, needle, "native result and retention")
dispatch = HOST[HOST.index("internal fun sendDraft"):HOST.index("    fun stop(")]
for needle in ("AttachmentFeaturePort(featurePort, adapter)", "coordinator.canSend(repository.state.composer",
               "action == HermesChatActionResult.APPLIED", "result.clearsDraft(request?.draft)",
               "coordinator.finish(result, clearDraft)"):
    require(dispatch, needle, "repository admission and custody")
if not dispatch.index("repository.begin(intent)") < dispatch.index("port.send(intent)") < dispatch.index("repository.apply(result)"):
    raise AssertionError("typed send must be admitted before submission and applied afterwards")
for needle in ("ComposerAttachmentStatus.CONFIRMED", "ComposerAttachmentStatus.UNCERTAIN"):
    require(STATE + COORD + SHELL, needle, "delivery state handling")
for needle in (
    "attachmentOperation",
    "attachmentSendRequest",
    "AttachmentOperation(fence.sessionId, operationToken)",
    "remoteReference",
):
    require(PORT + STATE, needle, "typed send fencing")
for needle in ("attachmentCoordinator.project(state.composer.attachments)", "hermes-chat-attachment",
               "remember(session?.fence) { HermesComposerAttachmentCoordinator() }", "rememberUpdatedState(state)",
               "attachmentCoordinator.canSend(latestState.composer", "attachmentCoordinator.request(it, text)",
               "attachmentCoordinator.retryOperation(latestState.composer, currentSession.fence)",
               "attachmentSendRequest = request", "latestActions.sendDraft(", "if (outcome.clearDraft)"):
    require(SHELL, needle, "Compose attachment wiring")
callback = SHELL[SHELL.index("host.requestContentUri"):SHELL.index("private fun nextOperationToken")]
for guard in ("latestState.sessionFence != currentSession.fence", "!latestActions.isCurrent(currentSession.fence)",
              "attachmentOperation != operation"):
    if callback.index(guard) > callback.index("attachmentCoordinator.select("):
        raise AssertionError("revalidate the picker fence before reading the URI")
send = SHELL[SHELL.index("onSend = send@"):SHELL.index("onStop = stop@")]
if "firstOrNull" in send or send.index("if (outcome.clearDraft)") > send.index('localDraft = ""'):
    raise AssertionError("do not drop selections or clear based on APPLIED alone")
for needle in ("remoteReference", "currentOperationAttachmentBindingIsAccepted",
               "composeSendProjectsEveryReceiptAndRequiresExactClearedDelivery",
               "retainedSelectionsBlockPlainSendAndSessionReplacementInvalidatesPicker",
               "ordinaryTextDispatchClearsTheLocalDraft"):
    require(UI_TEST, needle, "typed UI attachment contract")
for needle in ("AttachmentDeliveryClaim.Existing", "AttachmentDeliveryState.CONFIRMED", "AttachmentDeliveryState.UNCERTAIN"):
    require(ATTACH, needle, "adapter custody contract")
if "ACTION_OPEN_DOCUMENT" in (HOST + SHELL + COORD) or "ContentResolver" in (HOST + SHELL + COORD):
    raise AssertionError("Compose layer must use the typed picker seam, not platform picker/runtime calls")
if any(call in HOST + SHELL + COORD for call in (".deliver(", ".upload(", "submitTurn(")) or ".send(" in callback:
    raise AssertionError("no direct transport or picker submission")

print("ISSUE41_STATIC_OK prepare_only_picker all_ready_send native_owner confirmed_cleared_retention session_fence")
