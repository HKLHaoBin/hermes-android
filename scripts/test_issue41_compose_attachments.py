#!/usr/bin/env python3
"""Focused Issue #41 Compose attachment source contract checks."""
import re
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_strings(path: Path) -> dict[str, str]:
    return {item.attrib["name"]: (item.text or "") for item in ET.parse(path).getroot()}


_FORMAT_SLOT = re.compile(r"%(\d+)\$([-+ 0#,(]*\d*(?:\.\d+)?)?([dsS])")


def valid_placeholders(text: str) -> list[str]:
    """Parse format placeholders via a fixed whitelist.

    `%%` is an escaped literal percent and never counts as a slot. A positional
    slot matches `%<index>$<flags/width><type>` with type one of `d`, `s`, `S`
    (e.g. the uppercase conversion `%2$S`). Any other unconsumed `%` (an unknown
    conversion) raises instead of being skipped, so a second slot the getString
    call does not supply cannot slip past the exact slot-list comparison.
    Returns the matched slots in source order.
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


for state in ("PREPARING", "READY", "UPLOADING", "CONFIRMED", "FAILED", "UNCERTAIN", "UNSUPPORTED"):
    require(STATE, state, "composer state")
for needle in ("HermesChatAttachmentHost", "requestContentUri", "HermesChatAttachmentAdapter"):
    require(HOST + COORD, needle, "typed picker seam")
require(ATTACH, "AttachmentCapabilityAdapter", "typed adapter contract")
picker = COORD[COORD.index("fun select("):COORD.index("fun canSend(")]
for needle in ("adapter.prepare(operation, contentUri)", "it.source == uri && it.item.status != ComposerAttachmentStatus.FAILED",
               "prepared.attachment", "envelope.operation != operation", "ComposerAttachmentStatus.READY",
               "attachment.sourceUri != contentUri", "Selection(operation, ready, uri, attachment, snapshot)"):
    require(picker, needle, "retryable picker preparation")
if ".send(" in picker or "delivery_requires_send_turn_boundary" in COORD:
    raise AssertionError("selection must retain Ready bytes without submitting or fabricating failure")
for needle in ("mutableStateOf(emptyList<Selection<T>>())", "unresolved(composer) + selections.map",
               "unresolved(composer).isNotEmpty()", "it.operation != operation",
               "it.item.status != ComposerAttachmentStatus.READY", "retained.map { it.attachmentId }.toSet() == ids.toSet()",
               "readyAttachments() = selections.map", "readyBatch(text, ::AttachmentSendRequest)",
               "val batch = operation ?: return null", "val prepared = readyAttachments()",
               "build(AttachmentDraft(batch, text, prepared.map(envelopeOf)), prepared)"):
    require(COORD, needle, "observable all-or-nothing selection")
for needle in ("val id = envelope.identity.attachmentId", "base.singleOrNull { it.item.attachmentId == id }",
               "existing?.item?.status == ComposerAttachmentStatus.READY", "bindings.none { it.attachmentId == id }",
               "composer.attachments.isNotEmpty() && snapshot == null", "it.operation == retry && it.retryOf == item",
               "it.failureCode != AttachmentFailureCode.DRAFT_SAVE_FAILED.value", "retryBatch(composer) != operation",
               "it.sessionId == fence.sessionId", "bindings.map { it.attachmentId }.toSet() != ids",
               "it.item === item && it.prepared == null", "if (canRemove(item, composer))"):
    require(picker, needle, "content identity and local-only removal")
# Rejection notice travels through the resource ID state after pickNotice is cleared.
for needle in ("pickNotice = null",
               'pickNoticeRes = if (existing?.item?.status == ComposerAttachmentStatus.READY) {',
               "R.string.attachment_already_selected", "R.string.attachment_not_added"):
    require(COORD, needle, "rejection notice is routed to a resolved resource ID")
for needle in ("assertNull(picks.pickNotice)", "assertEquals(R.string.attachment_not_added, picks.pickNoticeRes)"):
    require(UI_TEST, needle, "attachment rejection test asserts the precise notice resource ID")
admission = PORT[PORT.index("override fun begin("):PORT.index("override fun apply(")]
require(admission, "withAttachmentDraft(intent.attachmentSendRequest?.draft)", "snapshot admitted batch")
applied = PORT[PORT.index("currentState = when (result)"):PORT.index("is StopSucceeded -> currentState.copy")]
require(applied, "afterAttachmentSend(result, shouldClearPreparedAttachments)", "verified clearance")
require(applied, "afterAttachmentSend(result).copy(", "failed presentation")
snapshot = STATE[STATE.index("internal fun ComposerState.withAttachmentDraft"):STATE.index("data class HermesUiState")]
for needle in ("draftText = draft.text", "ComposerAttachmentState(id, envelope.filename", "it.operationToken != result.operationToken",
               "result.message.text == draftText", "delivery is AttachmentDeliveryResult.Confirmed", "attachments = emptyList()",
               "ComposerAttachmentStatus.UNCERTAIN", "ComposerAttachmentStatus.FAILED"):
    require(snapshot, needle, "recreatable composer metadata")
for needle in ("is AttachmentDeliveryResult.Rejected ->", "delivery.code == AttachmentFailureCode.DRAFT_SAVE_FAILED",
               "delivery.draftRetention != AttachmentDraftRetention.UNKNOWN", "delivery.uploadReceipts.isNotEmpty()",
               "if (unverifiedRelease) ComposerAttachmentStatus.UNCERTAIN else ComposerAttachmentStatus.FAILED"):
    require(snapshot, needle, "only released draft save may retry")
for kind, status in (("Unsupported", "UNSUPPORTED"), ("Uncertain", "UNCERTAIN")):
    require(snapshot, f"is AttachmentDeliveryResult.{kind} -> copy(status = ComposerAttachmentStatus.{status}, failureCode = delivery.code.value)",
            "typed retained delivery outcome")
require(picker, "is AttachmentPreparationResult.Unsupported -> Pick.Failed(prepared.code.value)", "recoverable local preparation")
require(SHELL, "attachment.status.attachmentStatusLabel()", "visible delivery status")
require(SHELL, "attachment.failureCode?.let", "visible delivery reason")

# The label extension maps each enum entry to its own status resource. A bare
# presence check for `attachmentStatusLabel()` cannot catch a READY/FAILED
# resource swap: the call site, arguments, resource set and both-locale
# placeholders stay unchanged, yet READY renders the failed copy and FAILED
# renders the ready copy. The `when` selector must stay `this` (a fixed enum
# constant would render every state as one label), the seven entry -> resource
# pairs must stay intact, and each resource's frozen English/Chinese copy must
# match. The fixed-selector and single-language swap counterexamples must fail.
ATTACHMENT_STATUS_PAIRS = (
    ("PREPARING", "attachment_status_preparing"),
    ("READY", "attachment_status_ready"),
    ("UPLOADING", "attachment_status_uploading"),
    ("CONFIRMED", "attachment_status_confirmed"),
    ("FAILED", "attachment_status_failed"),
    ("UNCERTAIN", "attachment_status_uncertain"),
    ("UNSUPPORTED", "attachment_status_unsupported"),
)

ATTACHMENT_STATUS_COPY = {
    "attachment_status_preparing": {"values": "Preparing", "values-zh-rCN": "准备中"},
    "attachment_status_ready": {"values": "Ready", "values-zh-rCN": "就绪"},
    "attachment_status_uploading": {"values": "Uploading", "values-zh-rCN": "上传中"},
    "attachment_status_confirmed": {"values": "Sent", "values-zh-rCN": "已发送"},
    "attachment_status_failed": {"values": "Failed", "values-zh-rCN": "失败"},
    "attachment_status_uncertain": {"values": "Uncertain", "values-zh-rCN": "不确定"},
    "attachment_status_unsupported": {"values": "Unsupported", "values-zh-rCN": "不支持"},
}


def attachment_status_label_function(shell: str) -> str:
    marker = "private fun ComposerAttachmentStatus.attachmentStatusLabel()"
    start = shell.index(marker)
    brace = shell.index("{", start)
    close = None
    depth = 0
    in_string = False
    escaped = False
    for index in range(brace, len(shell)):
        ch = shell[index]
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
                close = index
                break
    if close is None:
        raise AssertionError("attachmentStatusLabel when body is unbalanced")
    # Keep any member chain attached to the `when` result on the following lines
    # (e.g. `}` newline `.take(0)`) inside the returned function string: the
    # suffix clean check must inspect the full expression chain, not just the
    # first line after the closing brace. The function ends at the next top-level
    # declaration.
    next_decl = len(shell)
    for marker in ("\nprivate fun ", "\ninternal fun ", "\nprivate val ", "\ninternal val "):
        candidate = shell.find(marker, close + 1)
        if candidate != -1:
            next_decl = min(next_decl, candidate)
    return shell[start:next_decl]


def attachment_status_label_body(function: str) -> str:
    brace = function.index("{")
    return function[brace + 1:function.rindex("}")]


def attachment_status_when_suffix_clean(function: str) -> bool:
    # The `when` result must be bound directly to its branch expressions. A
    # member chain attached after the closing brace on a following line (e.g.
    # `}` newline `.take(0)`) still empties every status label, so the suffix
    # check must inspect the remainder after the closing brace on every line,
    # not just the same line that `rindex("}")` lands on.
    brace = function.index("{", function.index("attachmentStatusLabel()"))
    close = None
    depth = 0
    in_string = False
    escaped = False
    for index in range(brace, len(function)):
        ch = function[index]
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
                close = index
                break
    if close is None:
        raise AssertionError("attachmentStatusLabel when body is unbalanced")
    suffix = function[close + 1:].strip()
    return suffix == ""





def _normalize_branch_expression(expression: str) -> str:
    return " ".join(expression.split())


def attachment_status_pairs_match(body: str) -> bool:
    # A branch expression may continue onto the following line (e.g. the resource
    # call on one line and a wrapper such as `.take(0)` on the next). Parse each
    # branch from its arrow to the next branch marker or the function closing
    # brace, so a continuation wrapper attached after the expected call cannot
    # be silently ignored.
    branch_pattern = re.compile(
        r"^\s*ComposerAttachmentStatus\.(\w+)\s*->\s*(.+?)(?=\n\s*ComposerAttachmentStatus\.|\s*\Z)",
        re.MULTILINE | re.DOTALL,
    )
    branches = {entry: _normalize_branch_expression(expression)
                for entry, expression in branch_pattern.findall(body)}
    expected_entries = {entry for entry, _ in ATTACHMENT_STATUS_PAIRS}
    if set(branches) != expected_entries:
        return False
    for entry, resource in ATTACHMENT_STATUS_PAIRS:
        expected = f"stringResource(R.string.{resource})"
        if branches[entry] != expected:
            return False
        # A per-branch member wrapper on the same line or a continuation line
        # (e.g. the call followed by a newline `.take(0)`) empties that status
        # label; the branch must return the direct resource expression.
        if branches[entry] != _normalize_branch_expression(expected):
            return False
    return True


def attachment_status_selector_matches(function: str) -> bool:
    return "= when (this)" in function


def attachment_status_copy_matches(locale: str, strings: dict[str, str]) -> bool:
    for resource, copy in ATTACHMENT_STATUS_COPY.items():
        if strings.get(resource, "") != copy[locale]:
            return False
    return True


label_function = attachment_status_label_function(SHELL)
label_body = attachment_status_label_body(label_function)
if not attachment_status_pairs_match(label_body):
    raise AssertionError(
        "attachmentStatusLabel must bind each ComposerAttachmentStatus entry to its own "
        "status resource; READY/FAILED resources must not be swapped"
    )
if not attachment_status_selector_matches(label_function):
    raise AssertionError(
        "attachmentStatusLabel must select on `when (this)`; a fixed enum constant selector "
        "would render every attachment state as one label"
    )
if not attachment_status_when_suffix_clean(label_function):
    raise AssertionError(
        "attachmentStatusLabel's `when` expression must return its branch expression directly; "
        "a post-when wrapper can empty every status label while preserving each branch substring"
    )

# Counterexample A: keep every entry, pair and resource reference; replace only
# the selector `this` with a fixed READY constant. The selector detector must
# reject the fixed selector even though the entry -> resource pairs still match.
fixed_selector_function = label_function.replace(
    "= when (this)", "= when (ComposerAttachmentStatus.READY)"
)
if attachment_status_selector_matches(fixed_selector_function):
    raise AssertionError(
        "counterexample: detector accepted a fixed READY selector instead of `when (this)`"
    )

# Counterexample B: keep the complete `when` selector, entries and resource
# references, but wrap the whole `when` result in `.take(0)`. The suffix
# detector must reject the collapsed label even though each branch still appears.
wrapped_when_function = label_function[:label_function.rindex("}")] + "}.take(0)"
if attachment_status_when_suffix_clean(wrapped_when_function):
    raise AssertionError("counterexample: detector accepted a whole-result `.take(0)` wrapper")

# Counterexample B2: the chain wraps the `when` result on the line after the
# closing brace instead of on the same line. The extractor must retain that
# following-line chain so the suffix detector still rejects the collapsed label.
newline_wrapped_function = (
    label_function[:label_function.rindex("}")] + "}\n    .take(0)"
)
if attachment_status_when_suffix_clean(newline_wrapped_function):
    raise AssertionError("counterexample: detector accepted a newline `.take(0)` wrapper after the when brace")

# Counterexample C: keep the FAILED entry, resource ID and call substring, but
# wrap only that branch expression in `.take(0)`. The exact branch-expression
# detector must reject the wrapper even though the paired substring still occurs.
failed_expected = "ComposerAttachmentStatus.FAILED -> stringResource(R.string.attachment_status_failed)"
failed_wrapped = "ComposerAttachmentStatus.FAILED -> stringResource(R.string.attachment_status_failed).take(0)"
wrapped_failed_body = label_body.replace(failed_expected, failed_wrapped)
if attachment_status_pairs_match(wrapped_failed_body):
    raise AssertionError("counterexample: detector accepted a FAILED branch `.take(0)` wrapper")

# Counterexample C2: the FAILED branch wrapper continues on the next line after
# the resource call. The branch parser must capture the continuation chain and
# reject the collapsed label even though the expected call substring still appears.
failed_newline_wrapped = (
    "ComposerAttachmentStatus.FAILED -> stringResource(R.string.attachment_status_failed)\n"
    "        .take(0)"
)
newline_wrapped_failed_body = label_body.replace(failed_expected, failed_newline_wrapped)
if attachment_status_pairs_match(newline_wrapped_failed_body):
    raise AssertionError("counterexample: detector accepted a FAILED branch newline-continuation `.take(0)` wrapper")

# Each status resource must keep its frozen per-locale copy; the key, resource
# ID and Kotlin binding alone cannot detect a swapped-in label from another status.
for locale in ("values", "values-zh-rCN"):
    status_strings = load_strings(ROOT / "android/app/src/main/res" / locale / "strings.xml")
    if not attachment_status_copy_matches(locale, status_strings):
        raise AssertionError(
            f"attachment status R.string entries in {locale} must keep their frozen expected "
            "copy; the resource key, ID and Kotlin binding must not be swapped for another status's wording"
        )

# Counterexample B: keep the Kotlin, keys and resource IDs; swap only the
# Chinese READY/FAILED label copy. The per-locale copy detector must reject the
# single-language swap even though the English copy and resource references are unchanged.
zh_status_strings = load_strings(ROOT / "android/app/src/main/res/values-zh-rCN/strings.xml")
swapped_zh_status = dict(zh_status_strings)
swapped_zh_status["attachment_status_ready"] = zh_status_strings["attachment_status_failed"]
swapped_zh_status["attachment_status_failed"] = zh_status_strings["attachment_status_ready"]
if attachment_status_copy_matches("values-zh-rCN", swapped_zh_status):
    raise AssertionError("counterexample: detector accepted a zh-only READY/FAILED status-label swap")

# Counterexample: keep every entry, call and resource reference; swap only the
# READY and FAILED resource IDs. The paired detector must reject the swap even
# though the label function still appears at the call site.
swapped_label_body = label_body.replace(
    "ComposerAttachmentStatus.READY -> stringResource(R.string.attachment_status_ready)",
    "ComposerAttachmentStatus.READY -> stringResource(R.string.attachment_status_failed)",
).replace(
    "ComposerAttachmentStatus.FAILED -> stringResource(R.string.attachment_status_failed)",
    "ComposerAttachmentStatus.FAILED -> stringResource(R.string.attachment_status_ready)",
)
if attachment_status_pairs_match(swapped_label_body):
    raise AssertionError("counterexample: detector accepted a READY/FAILED status-resource swap")

if any(value in snapshot for value in ("sourceUri", "PreparedAttachment", "ByteArray")):
    raise AssertionError("do not capture URI or bytes in the repository snapshot")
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
gate = "!coordinator.canDispatch(repository.state.composer, request?.draft, request?.prepared)"
batch = COORD[COORD.index("fun canDispatch("):COORD.index("fun release(clearPersistedDraft")]
for needle in ("!canSend(composer, draft?.operation)", "prepared.size != selections.size",
               "live[it] === prepared[it]", "draft.attachments == live.map(envelopeOf)"):
    require(batch, needle, "exact live prepared batch")
for needle in ("AttachmentFeaturePort(featurePort, adapter)", gate,
               "action == HermesChatActionResult.APPLIED", "result.clearsDraft(request?.draft)",
               "coordinator.finish(result, clearDraft, request?.draft?.text)"):
    require(dispatch, needle, "repository admission and custody")
if not (dispatch.index(gate) < dispatch.index("repository.begin(intent)") <
        dispatch.index("port.send(intent)") < dispatch.index("repository.apply(result)")):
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
for needle in ("internal val coordinator = HermesComposerAttachmentCoordinator(drafts)", "override var attachmentOwner = ComposerAttachmentOwner(drafts)",
               "attachmentOwner.coordinator.release(clearPersistedDraft = clearDraft)", "attachmentOwner = custody"):
    require(PORT, needle, "repository-owned live custody")
release = COORD[COORD.index("fun release(clearPersistedDraft: Boolean = false)"):COORD.index("fun finish(")]
clear_release, keep_release = release.split("} else {", 1)
require(clear_release, "if (clearPersistedDraft) {\n            editedText = null", "destructive release clears draft custody")
if "drafts?." in keep_release or "editedText" in keep_release:
    raise AssertionError("non-destructive release must not clear shared draft custody")
require(keep_release, "localText = null", "non-destructive release detaches local owner only")
require(HOST, "it.state.sessionFence == fence }?.attachmentOwner?.coordinator", "owner and generation")
require(dispatch, "val coordinator = attachmentsFor(intent.fence)", "authoritative admission")
require(COORD, "get() = selections.map { it.operation }.distinct().singleOrNull()", "operation follows prepared batch")
for needle in ("attachmentCoordinator.project(composer)", "hermes-chat-attachment",
               "val draft = attachmentCoordinator.draftText(composer)", "attachmentCoordinator.editedText = it",
               "val text = attachmentCoordinator.draftText(current)",
               "val attachmentCoordinator = actions.attachmentsFor(state.sessionFence)", "rememberUpdatedState(state)",
               "onDispose { pendingPick.cancel() }", "attachmentCoordinator.request(text)",
               "actions.composerFor(state)", "attachmentCoordinator.canSend(current, attachmentCoordinator.operation)",
               "attachmentCoordinator.retryOperation(current, currentSession.fence)", "attachmentCoordinator.canPick(",
               "attachmentCoordinator.remove(item, latestActions.composerFor(latestState))", "if (canRemove(attachment))", "onClick = { onRemove(attachment) }",
               "attachmentSendRequest = request", "latestActions.dispatchDraft(", "if (outcome.clearDraft)"):
    require(SHELL, needle, "Compose attachment wiring")
require(SHELL, "remember(attachmentCoordinator) { PendingAttachmentPick() }", "composition-owned picker")
availability = SHELL[SHELL.index("canPick = "):SHELL.index("onPickAttachment = pick@")]
require(" ".join(availability.split()),
        "canPick = session != null && attachmentHost?.adapter != null && "
        "actions.attachmentsFor(session.fence) === attachmentCoordinator && "
        "attachmentCoordinator.canPick(composer, session.fence),", "live picker host, adapter and owner")
require(SHELL, 'tag = "hermes-chat-attachment",\n                enabled = canPick,', "picker button availability")
launch = SHELL[SHELL.index("onPickAttachment = pick@"):SHELL.index("host.requestContentUri")]
for guard in ("val host = latestHost ?: return@pick", "host.adapter == null",
              "latestActions.attachmentsFor(currentSession.fence) !== attachmentCoordinator",
              "!attachmentCoordinator.canPick(current, currentSession.fence)"):
    require(launch, guard, "recheck availability at launch")
require(SHELL, "val request = pendingPick.begin(operation)\n                host.requestContentUri", "per-launch identity")
require(COORD, "Request(operation).also { pending = it }", "fresh request within a batch")
require(COORD, "if (pending !== request) return false\n        pending = null\n        return true", "only consume latest")
require(COORD, "fun cancel() { pending = null }", "invalidate outstanding picker")
callback = SHELL[SHELL.index("host.requestContentUri"):SHELL.index("private fun nextOperationToken")]
require(callback, "attachmentCoordinator.select(adapter, request.operation, uri, current)", "request-owned operation")
for guard in ("latestState.sessionFence != currentSession.fence", "!latestActions.isCurrent(currentSession.fence)",
              "latestActions.attachmentsFor(currentSession.fence) !== attachmentCoordinator",
              "!pendingPick.consume(request)", "latestActions.composerFor(latestState) != current"):
    if callback.index(guard) > callback.index("attachmentCoordinator.select("):
        raise AssertionError("revalidate the picker fence before reading the URI")
send = SHELL[SHELL.index("onSend = send@"):SHELL.index("onStop = stop@")]
send_gate = SHELL[SHELL.index("val canSend = "):SHELL.index("val chatContent:")]
require(" ".join(send_gate.split()),
        "val canSend = session != null && draft.isNotBlank() && "
        "actions.attachmentsFor(session.fence) === attachmentCoordinator && "
        "attachmentCoordinator.canSend(composer, attachmentCoordinator.operation) && "
        "(attachmentState.isEmpty() || attachmentHost?.adapter != null)", "fallback coordinator cannot enable Send")
require(SHELL, "canSend = canSend,", "pass Send availability to composer")
require(" ".join(SHELL.split()), 'tag = "hermes-chat-send", enabled = canSend,', "gate the Send control")
require(send[:send.index("attachmentCoordinator.request(text)")],
        "latestActions.attachmentsFor(currentSession.fence) !== attachmentCoordinator", "reject stale owner before Send")
require(COORD, "private var justCleared by mutableStateOf(false)", "observe explicit empty edits after clearance")
draft_text = COORD[COORD.index("fun draftText("):COORD.index("var pickNotice")]
bound_text, plain_text = draft_text.split("if (!composer.isSending && composer.activeOperationToken == null)", 1)
require(bound_text, "if (justCleared) {", "leave explicit edits alone")
require(bound_text, "if (settled(composer) && boundBatch(composer)?.let { it !in clearedOperations } == true) "
        "return composer.draftText", "settled retained text is independent of availability")
if any(term in bound_text for term in ("isSending", "activeOperationToken", "fresh(", "canSend(")):
    raise AssertionError("availability only gates plain text recovery")
require(plain_text, "return editedText ?: composer.draftText", "keep genuine edits including empty")
if any(term in draft_text for term in ("retryBatch(", "releasedBatch(", "failureCode", "ComposerAttachmentStatus.")):
    raise AssertionError("retained draft visibility must not be gated on retry or selected failure categories")
pick = picker[picker.index("fun pick("):]
if any(term in pick for term in ("editedText", "localText", "justCleared")):
    raise AssertionError("neither rejected nor accepted picks own the explicit edit slot")
if not (pick.count("retained = ") == 1 and
        pick.index("is Pick.Failed -> return fail") < pick.index("snapshot.filename != envelope.filename") <
        pick.index("selections = base\n") < pick.index("val ready = ComposerAttachmentState") <
        pick.index("retained = composer.copy") < pick.index("Selection(operation, ready")):
    raise AssertionError("only a validated retry file may acquire draft custody")
require(pick, "retained == null && snapshot != null", "never replace a real prior hold")
require(draft_text, "effective(composer)", "resolve fallback from the same bound snapshot as the files")
custody = UI_TEST[UI_TEST.index("fun unacceptedPicksCannotPin"):UI_TEST.index("fun rejectedPickDoesNotOverride")]
for step in ('picks.add(wrong, previous)', 'owner.pick(old,', 'ReadSessionIntent(pickFence, "restore-next")',
             'actions.composerFor(before)', 'live.remove(failed)', 'assertEquals(batch, live.retryOperation(current, pickFence))',
             'assertTrue(picks.canPick(current, pickFence))', 'assertFalse(repo.begin(plain))', 'picks.add(files.first(), current)',
             'picks.remove(picks.project(current).single', 'assertEquals(batch, picks.retryOperation(ComposerState(), pickFence))',
             'assertFalse(picks.canSend(current, batch))', 'assertFalse(picks.canDispatch(current, null, null))',
             'picks.add(files.last(), current)', 'assertTrue(picks.canDispatch(current, draft, picks.files()))',
             'assertFalse(picks.canDispatch(current, draft, picks.files().reversed()))', 'picks.finish(failure, false)',
             'assertEquals(draft.text, picks.draftText(ComposerState()))'):
    require(custody, step, "unaccepted attempts cannot pin a draft or release a real partial retry")
    custody = custody.split(step, 1)[1]
projection = picker[picker.index("fun project("):picker.index("fun retryOperation(")]
authoritative = projection[:projection.index("return composer.attachments\n")]
if any(term in authoritative for term in ("releasedBatch(held)", "retryBatch(held)", "return selections.map")):
    raise AssertionError("reconciliation must precede local fallback and cannot depend on the held retry state")
for needle in ("boundBatch(held)", "heldBatch != null", "settled(composer)", "releasedBatch(composer) == null",
               "boundBatch(composer) == heldBatch", "composer.attachments.map { it.attachmentId }.toSet() == "
               "held.attachments.map { it.attachmentId }.toSet()"):
    require(authoritative, needle, "only a complete settled match can replace local rows in repository order")
rows = UI_TEST[UI_TEST.index("fun settledReadReplacesPartial"):UI_TEST.index("fun reconciledReadSupersedesLocal")]
for step in ('picks.add(files.last(), before.composer)', 'read("settled", uncertain)',
             'picks.rememberDisposition(repo.state.composer)', 'actions.composerFor(before)',
             'assertEquals(uncertain.attachments, rows)', 'assertFalse(picks.canSend(current, batch))',
             'assertEquals(reordered.attachments, picks.project(reattached))',
             'assertEquals(uncertain.attachments, local.project(released))'):
    require(rows, step, "partial retry and completed local delivery project different owners")
reconciliation = UI_TEST[UI_TEST.index("fun reconciledReadSupersedesLocal"):UI_TEST.index("fun unacceptedPicksCannotPin")]
for step in ('listOf(file("one"), file("two"))', 'local.canDispatch(released, draft, prepared)',
             'AttachmentDeliveryResult.Uncertain(', 'repo.apply(uncertain)', 'local.finish(uncertain, false, draft.text)',
             'assertEquals(original, local.project(ComposerState()))', 'assertEquals(original, local.project(released))',
             'repo.apply(SessionReadSucceeded(', 'reattached.attachmentsFor(pickFence) === owner',
             'reattached.composerFor(before)', 'AttachmentDeliveryResult.Confirmed(', 'AttachmentDraftRetention.PRESERVED',
             'assertFalse(confirmation.clearsDraft(draft))', 'admitted.afterAttachmentSend(confirmation)',
             'reconciled.attachmentOperations.all { it.remoteReference == null }', 'reconciled.attachments.reversed()',
             'val current = read(version, reordered)', 'assertEquals(reordered, current)', 'val rows = local.project(current)',
             'assertEquals(current.attachments, rows)', 'rows.map { it.attachmentId }', 'rows.map { it.remoteReference }',
             'ComposerAttachmentStatus.CONFIRMED', 'assertEquals(draft.text, local.draftText(current))',
             'assertFalse(local.canPick(current, pickFence))', 'assertFalse(local.canDispatch(current, draft, prepared))',
             'assertFalse(local.canDispatch(current, null, null))', 'assertFalse(repo.begin(SendMessageIntent(',
             'local.project(read("missing-$version"', 'local.project(read("released-$version"',
             'assertEquals(edit, local.draftText(current))', 'assertTrue(local.project(unmatched).containsAll(original))'):
    require(reconciliation, step, "local uncertainty reconciles without clearing the draft or allowing replay")
    reconciliation = reconciliation.split(step, 1)[1]
rejected = UI_TEST[UI_TEST.index("fun rejectedPickDoesNotOverride"):UI_TEST.index("fun restoredUncertaintyFences")]
for step in ('listOf(null, "edited", "")', 'picks.add(file("unrelated"), released)', 'assertNull(picks.operation)',
             'accepted.add(first, released)', 'assertEquals(priorEdit, accepted.editedText)',
             'assertEquals(edit ?: draft.text, accepted.draftText(ComposerState()))',
             'assertEquals(edit ?: other.text, accepted.draftText(current))',
             'assertFalse(accepted.canDispatch(current, draft, accepted.files()))',
             'actions.composerFor(before)', 'assertEquals(edit ?: other.text, picks.draftText(current))',
             'assertEquals(edit ?: other.text, live.draftText(current))', 'assertFalse(picks.canSend(current, next))'):
    require(rejected, step, "rejected picks preserve real edits without shadowing a restored draft")
require(draft_text, "boundBatch(composer)", "display preserved text independently of retry permission")
require(draft_text, "!in clearedOperations", "do not recover a cleared operation")
for needle in ("retryOf == null", "item.status == ComposerAttachmentStatus.READY", "it.conflict === item",
               "retained == null", "it.conflict ?: it.item"):
    require(picker, needle, "only a live local conflict can be removed")
require(admission, "hasAttachmentCustody() && attachmentOwner.coordinator.operation != null", "no plain conflict admission")
disposition = UI_TEST[UI_TEST.index("fun distinctPreservedDraft"):UI_TEST.index("fun clearanceAllowsAnotherReleasedDraft")]
for needle in ("AttachmentDeliveryResult.Uncertain", "AttachmentDeliveryResult.Unsupported", "AttachmentDraftRetention.PRESERVED",
               "live === owner", "assertEquals(edit ?: draft.text, live.draftText(current))", "assertFalse(live.canSend(current, batch))",
               "localReadyConflictNeedsExplicitRemoval", "assertFalse(repo.begin(plain))", "picks.remove(conflicts.first().copy())",
               "assertEquals(batch, picks.retryOperation(recreated, pickFence))", "assertTrue(picks.canDispatch(recreated, draft, picks.files()))",
               "assertFalse(picks.canDispatch(recreated, draft, draft.attachments))"):
    require(disposition, needle, "recover the retained draft without replay or merging local files")
restored = UI_TEST[UI_TEST.index("fun clearanceAllowsAnotherReleasedDraft"):UI_TEST.index("fun readAdmittedDuringAttachmentRetry")]
for needle in ('listOf(null, "", "my edit")', 'assertEquals("", picks.draftText(failed))',
               'assertEquals("restored", picks.draftText(current))', "picks.add(replacement, current)",
               "assertEquals(expected, picks.draftText(ComposerState()))", "picks.canDispatch(current, retry, picks.files())"):
    require(restored, needle, "clearance versus explicit edit across recovery and re-pick")
require(COORD, "editedText ?: composer.draftText", "empty edit survives recreation")
require(batch, "draft.text != draftText(composer)", "reject stale text with retained files")
require(dispatch, "if (request != null || clearDraft) coordinator.finish(result, clearDraft, request?.draft?.text)",
        "plain and attachment clearance")
require(COORD, 'if (clearDraft) {\n            if (result is SendSucceeded) recordClearance(result)\n'
               '            release()\n            editedText = ""\n            justCleared = true', "clear edits only when confirmed")
for needle in ("held.attachments != composer.attachments", "held.draftText != composer.draftText",
               "held.attachmentOperations != composer.attachmentOperations", "return held.copy(isSending = read.isSending)",
               "retryBatch(effective(composer))", "operation in clearedOperations", "takeUnless { it in clearedOperations }",
               "clearedOperations[delivery.operation] = delivery.identities.map { it.attachmentId }.toSet()",
               "val batch = releasedBatch(read) ?: return false", "delivery.draftRetention == AttachmentDraftRetention.CLEARED",
               "clearedOperations[batch] == read.attachments.mapNotNull { it.attachmentId }.toSet()",
               "if (isClearedFailure(read)) return retained ?: ComposerState()",
               "retained = null", "justCleared || editedText == null || editedText == text"):
    require(COORD, needle, "session owner disposition survives later reads")
require(applied, "delivered.attachments.isEmpty()\n                ) attachmentOwner.coordinator.recordClearance(result)",
        "record only applied clearance")
require(PORT, "newerConversation || attachmentOwner.coordinator.isClearedFailure(snapshot.composer)", "protect repository custody")
merge = PORT[PORT.index("private fun mergeSessionRead("):PORT.index("private fun hasNewerOperation(")]
require(PORT, "rememberDisposition(initialState.composer)", "seed restored custody")
require(PORT[PORT.index("currentState = when (result)"):PORT.index("activeOperations -= resultKind(result)")],
        "rememberDisposition(currentState.composer)", "record only applied dispositions")
require(merge, "attachmentOwner.coordinator.rejectsRestoration(incoming)", "do not regress an owned disposition")
require(admission[:admission.index("val owner = OperationOwner")], "blocksReplay(currentState.composer,",
        "reject plain and typed replay before admission")
require(picker, "if (releasedBatch(composer) == null) nonReplayable.add(batch)", "remember only non-retryable outcomes")
restore = picker[picker.index("fun rejectsRestoration("):picker.index("fun blocksReplay(")]
for step in ("if (releasedBatch(read) != null)", "if (batch in nonReplayable) return true", "val held = retained",
             "held != null && releasedBatch(held) == batch", "held.attachments.toSet() == read.attachments.toSet()",
             "retryBatch(read) == null", "return true"):
    require(restore, step, "stale releases cannot displace a non-replayable or locally held disposition")
    restore = restore.split(step, 1)[1]
gate = picker[picker.index("fun canPick("):picker.index("fun canRemove(")]
for needle in ("if (composer.isSending) return false", "val current = effective(composer)",
               "fresh(current) || (retryOperation(current, fence) != null && unresolved(current).isNotEmpty())"):
    require(gate, needle, "a released retry needs an eligible missing selection; fresh batches can grow")
late = UI_TEST[UI_TEST.index("fun releasedReadStartedAfterSecondFailure"):UI_TEST.index("fun latestPickerWins")]
for step in ('original.attachments.reversed()', 'InMemoryHermesUiRepository(initial)', 'owner.select(adapter, batch,',
             'actions.sendDraft(intent, adapter)', 'val first = send(original)', 'retry.attachments.forEach { select(it) }',
             'val latest = send(retry)', 'first.attachmentOperations.reversed()', 'repo.begin(ReadSessionIntent(',
             'repo.apply(SessionReadSucceeded(', 'assertEquals(latest, read("late", first.copy()))', 'live === owner',
             'assertEquals(batch, live.retryOperation(current, pickFence))', 'select(retry.attachments.first())',
             'read("late-order"', 'select(retry.attachments.last())', 'read("late-text"', 'assertFalse(live.canPick(',
             'assertTrue(live.canSend(', 'assertTrue(live.canDispatch(current, retry, exact.prepared))',
             'assertFalse(live.canDispatch(current, retry, exact.prepared.reversed()))', 'live.editedText = "new edit"',
             'AttachmentDeliveryResult.Uncertain(', 'AttachmentFailureCode.TURN_REJECTED', 'AttachmentDraftRetention.PRESERVED',
             'assertEquals(settled, read("old-', 'assertFalse(live.canDispatch(latest,', 'assertEquals(2, submitted.size)'):
    require(late, step, "post-disposition read and exact retry through the reattached repository owner")
    late = late.split(step, 1)[1]
require(picker, "takeUnless { it in nonReplayable }", "fence stale released picker requests")
require(COORD, "if (blocksReplay(read, operation)) return false", "block stale prepared sends")
fence = UI_TEST[UI_TEST.index("fun restoredUncertaintyFences"):UI_TEST.index("fun distinctPreservedDraft")]
for needle in ('read("restore", uncertain)', 'read("stale", released.copy())', 'assertEquals(uncertain, current)',
               'listOf(current, released)', 'assertFalse(owner.canPick(snapshot, pickFence))', 'listOf(plain, typed)',
               'assertTrue(picks.canDispatch(released, retry, prepared))', 'picks.rememberDisposition(current)',
               'assertFalse(picks.canDispatch(released, retry, prepared))', 'assertFalse(repo.begin(intent))',
               'assertEquals(next, owner.retryOperation(other, pickFence))'):
    require(fence, needle, "fresh owner cannot replay an uncertain batch")
for needle in ("CAPABILITY_REJECTED", "UPLOAD_REJECTED", "TURN_REJECTED", "ComposerAttachmentStatus.FAILED",
               "assertEquals(restored, current)", "assertNull(live.retryOperation(current, pickFence))"):
    require(disposition, needle, "terminal outcomes preserve text without replay")
for needle in ("activeOperations[OperationKind.SEND]?.let", "matchesActiveSend(send.token) && hasAttachmentCustody()",
               "composer = if (activeAttachmentSend || newerConversation", "workspace = snapshot.workspace"):
    require(merge, needle, "keep owned attachment admission without suppressing the read")
require(PORT, "if (result is SendResult && hasAttachmentCustody()) {\n            lastAttachmentDispositionSequence = ++nextOperationSequence",
        "sequence the owned attachment disposition")
require(merge, "lastAttachmentDispositionSequence > readSequence", "protect only overlapping reads")
require(merge, "omittedAttachmentDraft", "retain repository custody before first re-pick")
require(merge, "lastPlainClearanceSequence > readSequence", "ignore reads that predate plain clearance")
require(UI_TEST, 'assertEquals(restoredPlain, read("cleared-failure", failed))', "stale failure cannot overwrite a new plain draft")
omission = merge[merge.index("val omittedAttachmentDraft"):merge.index("return currentState.copy(")]
effective = COORD[COORD.index("private fun effective("):COORD.index("private fun retryBatch(")]
for region, source in ((omission, "incoming"), (effective, "read")):
    for field in ("attachments.isEmpty()", "attachmentOperations.isEmpty()", "attachmentOperation == null"):
        require(region, f"{source}.{field}", "never fill partial or conflicting attachment metadata")
    if "draftText" in region or "editedText" in region:
        raise AssertionError("text echoes cannot authorize attachment clearance")
require(omission, "hasAttachmentCustody() && current.attachments.isNotEmpty()", "preserve only an owned batch")
require(merge, "else if (omittedAttachmentDraft)", "handle omission after active and stale reads")
echo = UI_TEST[UI_TEST.index("fun delayedTextOnlyEchoCannotRelease"):UI_TEST.index("fun admittedPlainDraftAfterClearance")]
steps = ('complete("restore", failed)', 'owner.editedText = "first edit"', 'ReadSessionIntent(pickFence, "delayed")',
         'assertEquals("first edit", echo.draftText)', 'owner.editedText = "latest edit"', 'complete("delayed", echo)',
         'assertEquals(failed.attachments, owner.project(current))', 'assertEquals("latest edit", owner.draftText(current))',
         'assertNull(owner.operation)', 'assertTrue(owner.canPick(current, pickFence))', 'assertFalse(repo.begin(plain))',
         'actions.send(plain)', 'complete("again", echo)', 'assertTrue(picks.canDispatch(echo, retry, picks.files()))')
for step in steps:
    require(echo, step, "delayed first edit cannot drop files or admit a plain send")
    echo = echo.split(step, 1)[1]
require(admission[:admission.index("val owner = OperationOwner")],
        "attachmentOwner.coordinator.retryOperation(currentState.composer, intent.fence) != null",
        "reject plain admission before recording ownership")
require(plain_text, "if (fresh(composer) && composer.draftText.isNotBlank()) return composer.draftText",
        "admit authoritative plain draft only after implicit clearance")
busy = UI_TEST[UI_TEST.index("fun distinctPreservedDraft"):UI_TEST.index("fun localReadyConflictNeeds")]
for step in ('owner.finish(cleared', 'composer = restored', 'listOf(null, "edited", "")',
             'ComposerState(isSending = true)', 'ComposerState(isSending = true, activeOperationToken = "busy")',
             'ComposerState(activeOperationToken = "busy")', 'repo.apply(SessionReadSucceeded(', 'composer = flags.copy(',
             'HermesChatActionDispatcher(repo, FailingModelPort)', 'attached === owner', 'recreated.composerFor(repo.state)',
             'restored.copy(isSending = flags.isSending, activeOperationToken = flags.activeOperationToken)',
             'assertEquals(edit ?: draft.text, attached.draftText(updated))', 'attached.project(updated)',
             'assertFalse(attached.canSend(updated, batch))', 'assertFalse(attached.canDispatch(updated, null, null))',
             'attached.draftText(flags.copy(', 'attached.draftText(stale.copy('):
    require(busy, step, "availability refresh preserves bound text without changing admission")
    busy = busy.split(step, 1)[1]
for needle in ('var actionError by remember(state.sessionFence, attachmentCoordinator)',
               'attachmentCoordinator.pickNoticeRes?.let { stringResource(it) }',
               'composerActionNotice(', 'attachmentState,', 'uncertainNotice',
               'val attachmentState = attachmentCoordinator.project(composer)', 'when (actions.stop(intent))',
               'actionError = stopRejected', 'actionError = sendDeferred',
               'actionError = sendProviderUnavailable'):
    require(SHELL, needle, "session-scoped action notices and current attachment projection")

# The three action notice locals bind to a specific string resource at declaration and
# are then assigned to `actionError` from their matching `when` branch. Checking only
# the assigned variable name lets a resource ID be swapped (e.g. `error_stop_rejected`
# -> `error_rejected_session_state`) while `actionError = stopRejected` still appears:
# the stop-rejected branch would then display and speak the send-rejected copy instead.
# Each local must therefore be bound to its own resource ID, and the assignment must
# occur in the matching dispatch region (send for send* notices, stop for stopRejected).
NOTICE_BINDINGS = (
    ("stopRejected", "error_stop_rejected", "stop", "HermesChatActionResult.REJECTED"),
    ("sendDeferred", "error_send_deferred", "send", "HermesChatActionResult.DEFERRED"),
    ("sendProviderUnavailable", "error_send_provider_unavailable", "send", "HermesChatActionResult.PROVIDER_UNAVAILABLE"),
)
send_region = SHELL[SHELL.index("onSend = send@"):SHELL.index("onStop = stop@")]
stop_region = SHELL[SHELL.index("onStop = stop@"):SHELL.index("canRemove = { item ->")]


def notice_declaration_binds_resource(shell: str, var: str, resource: str) -> bool:
    """`val <var> = stringResource(R.string.<resource>)` with the exact resource ID.

    The declaration must end at the resource call: no member suffix (e.g. `.take(0)`)
    or safe-call wrapper (e.g. `?.take(0)`) may wrap the `stringResource` result, on
    either the same line or the next continuation line; otherwise the bound notice
    becomes an empty string and the corresponding stop/send rejection notice is lost.
    """
    pattern = re.compile(
        rf"val\s+{re.escape(var)}\s*=\s*stringResource\(\s*R\.string\.{re.escape(resource)}\s*\)"
        rf"(?!\s*[?.])[ \t]*(?:\r?\n|$)"
    )
    return pattern.search(shell) is not None


def notice_assigned_in_branch(region: str, var: str, label: str) -> bool:
    """The `actionError = <var>` assignment must sit inside the matching dispatch
    `when` branch labelled `label`; a match anywhere in the broad send/stop region
    would let the deferred and provider-unavailable copies be swapped across branches.
    """
    branch = re.search(
        rf"{re.escape(label)}\s*->\s*\{{(?P<body>.*?)\}}",
        region,
        re.DOTALL,
    )
    if branch is None:
        return False
    # The variable must be assigned as the complete notice expression: a member
    # suffix (`sendDeferred.take(0)`), safe-call wrapper (`sendDeferred?.take(0)`),
    # non-null assertion (`sendDeferred!!.take(0)`) or an identifier-extended name
    # (`sendDeferredEmpty`) would leave actionError empty / bind a different variable
    # and lose the deferred notice; a plain word boundary before the operator would
    # accept those wrappers, so reject identifier continuation and member/safe-call/
    # non-null-access operators explicitly.
    return re.search(
        rf"actionError\s*=\s*{re.escape(var)}(?![A-Za-z0-9_])(?!\s*[?.!])",
        branch.group("body"),
    ) is not None


for var, resource, region_kind, label in NOTICE_BINDINGS:
    region = stop_region if region_kind == "stop" else send_region
    if not notice_declaration_binds_resource(SHELL, var, resource):
        raise AssertionError(f"action notice `{var}` must bind string resource R.string.{resource}")
    if not notice_assigned_in_branch(region, var, label):
        raise AssertionError(f"action notice `{var}` must be assigned to actionError inside the {label} branch")
    bad_member_assignment = region.replace(
        f"actionError = {var}",
        f"actionError = {var}.take(0)",
        1,
    )
    if notice_assigned_in_branch(bad_member_assignment, var, label):
        raise AssertionError(f"counterexample: detector accepted a member-wrapper suffix on the `{var}` branch assignment")
    bad_nonnull_assignment = region.replace(
        f"actionError = {var}",
        f"actionError = {var}!!.take(0)",
        1,
    )
    if notice_assigned_in_branch(bad_nonnull_assignment, var, label):
        raise AssertionError(f"counterexample: detector accepted a `!!` wrapper on the `{var}` branch assignment")
    bad_extended_assignment = region.replace(
        f"actionError = {var}",
        f"actionError = {var}Empty",
        1,
    )
    if notice_assigned_in_branch(bad_extended_assignment, var, label):
        raise AssertionError(f"counterexample: detector accepted an identifier-extended variable on the `{var}` branch assignment")

# Counterexamples: keep each notice local and its `actionError = <var>` assignment intact,
# but swap only the declared resource ID to a look-alike rejection copy. A name-only
# assignment check still passes, yet the branch displays and speaks the wrong notice;
# the resource-binding detector must reject each swapped declaration.
RESOURCE_SWAP_TARGETS = {
    "stopRejected": ("error_stop_rejected", "error_rejected_session_state"),
    "sendDeferred": ("error_send_deferred", "error_rejected_session_state"),
    "sendProviderUnavailable": ("error_send_provider_unavailable", "error_rejected_session_state"),
}
LABEL_BY_VAR = {var: label for var, _, _, label in NOTICE_BINDINGS}
REGION_BY_VAR = {var: region_kind for var, _, region_kind, _ in NOTICE_BINDINGS}
for var, (resource, swapped_resource) in RESOURCE_SWAP_TARGETS.items():
    bad_swap = SHELL.replace(
        f"val {var} = stringResource(R.string.{resource})",
        f"val {var} = stringResource(R.string.{swapped_resource})",
        1,
    )
    if notice_declaration_binds_resource(bad_swap, var, resource):
        raise AssertionError(f"counterexample: detector missed a swapped resource ID on `{var}`")
    swap_region = stop_region if REGION_BY_VAR[var] == "stop" else send_region
    if not notice_assigned_in_branch(swap_region, var, LABEL_BY_VAR[var]):
        raise AssertionError(f"counterexample: `{var}` assignment was not preserved by the resource-ID swap fixture")

# Counterexample: keep the resource ID, declaration and matching-branch assignment, but
# wrap the `stringResource` result in `.take(0)`; the declaration then yields an empty
# string and the corresponding stop/send rejection notice is lost. The declaration
# detector must reject the member suffix on the resource call.
for var, resource, _, _ in NOTICE_BINDINGS:
    bad_wrapper = SHELL.replace(
        f"val {var} = stringResource(R.string.{resource})",
        f"val {var} = stringResource(R.string.{resource}).take(0)",
        1,
    )
    if notice_declaration_binds_resource(bad_wrapper, var, resource):
        raise AssertionError(f"counterexample: detector accepted a `.take(0)` suffix on the `{var}` declaration")
    bad_wrapper_next_line = SHELL.replace(
        f"val {var} = stringResource(R.string.{resource})",
        f"val {var} = stringResource(R.string.{resource})\n    ?.take(0)",
        1,
    )
    if notice_declaration_binds_resource(bad_wrapper_next_line, var, resource):
        raise AssertionError(f"counterexample: detector accepted a newline safe-call wrapper on the `{var}` declaration")

# Counterexample: keep both notice locals and their resource bindings, but swap the
# assignment targets between the DEFERRED and PROVIDER_UNAVAILABLE branches. A region-only
# detector still sees both locals somewhere in the send region; the branch-bound detector
# must reject the mismatched branch binding for each notice.
bad_branch_swap = send_region.replace(
    "actionError = sendDeferred",
    "actionError = __DEFERRED_SLOT__",
).replace(
    "actionError = sendProviderUnavailable",
    "actionError = sendDeferred",
).replace(
    "actionError = __DEFERRED_SLOT__",
    "actionError = sendProviderUnavailable",
)
if notice_assigned_in_branch(bad_branch_swap, "sendDeferred", LABEL_BY_VAR["sendDeferred"]):
    raise AssertionError("counterexample: detector accepted sendDeferred outside the DEFERRED branch")
if notice_assigned_in_branch(bad_branch_swap, "sendProviderUnavailable", LABEL_BY_VAR["sendProviderUnavailable"]):
    raise AssertionError("counterexample: detector accepted sendProviderUnavailable outside the PROVIDER_UNAVAILABLE branch")

# The resource-ID binding above catches a swapped ID, but not the case where the key,
# ID and placeholder stay unchanged while the declared copy itself is replaced by another
# notice's wording. Each notice copy must therefore match the frozen per-locale expected
# value: otherwise the stop-rejected branch could display and speak the send-rejected
# session-state copy (error_rejected_session_state) on a stop dispatch.
NOTICE_COPY_KEYS = (
    "error_stop_rejected",
    "error_send_deferred",
    "error_send_provider_unavailable",
)
NOTICE_EXPECTED_COPY = {
    "error_stop_rejected": {
        "values": "Stop rejected by the current session state.",
        "values-zh-rCN": "停止被当前会话状态拒绝。",
    },
    "error_send_deferred": {
        "values": "Send deferred: the local chat service is not connected.",
        "values-zh-rCN": "发送暂缓：本地聊天服务尚未连接。",
    },
    "error_send_provider_unavailable": {
        "values": "Send rejected: provider unavailable.",
        "values-zh-rCN": "发送被拒绝：提供方不可用。",
    },
}


def notice_copy_matches_expected(resource: str, locale: str, actual: str) -> bool:
    """The notice copy must equal the frozen per-locale expected text, not merely
    share the key, resource ID or placeholder with another notice."""
    return actual == NOTICE_EXPECTED_COPY[resource][locale]


for locale in ("values", "values-zh-rCN"):
    notice_strings = load_strings(ROOT / "android/app/src/main/res" / locale / "strings.xml")
    for resource in NOTICE_COPY_KEYS:
        actual = notice_strings.get(resource, "")
        if not notice_copy_matches_expected(resource, locale, actual):
            raise AssertionError(
                f"action notice R.string.{resource} in {locale} must keep its frozen expected "
                "copy; the key, resource ID and placeholder must not be swapped for another notice's wording"
            )

# Counterexample: keep the stopRejected resource ID, declaration and actionError
# assignment, but replace only its copy with the send-rejected session-state text
# (error_rejected_session_state). The content detector must reject it even though no
# resource ID changed. The same swap is checked in both locales.
for locale in ("values", "values-zh-rCN"):
    notice_strings = load_strings(ROOT / "android/app/src/main/res" / locale / "strings.xml")
    swapped = dict(notice_strings)
    swapped["error_stop_rejected"] = swapped["error_rejected_session_state"]
    if notice_copy_matches_expected(
        "error_stop_rejected", locale, swapped["error_stop_rejected"]
    ):
        raise AssertionError(
            f"counterexample: detector accepted swapped session-state copy for error_stop_rejected in {locale}"
        )

error_text_region = SHELL[SHELL.index("val errorText ="):SHELL.index("val canStop =")]
action_notice_call = re.compile(
    r"\?\s*:\s*composerActionNotice\(\s*actionError,\s*attachmentState,\s*uncertainNotice,\s*\)"
)
pick_res_branch = re.compile(
    r"\?\s*:\s*attachmentCoordinator\.pickNoticeRes\?\.let\s*\{\s*stringResource\(it\)\s*\}"
)


def standalone_pick_notice_index(region: str) -> int:
    """Index of the plain `attachmentCoordinator.pickNotice` binding, excluding pickNoticeRes."""
    match = re.search(r"attachmentCoordinator\.pickNotice(?!Res)\b", region)
    return match.start() if match else -1


# Continuous chain: from `val errorText =`, the standalone pickNotice operand, then a
# `?:` operator, then the pickNoticeRes?.let resource branch, then a second `?:` operator,
# then the three-arg composerActionNotice call. Only whitespace (spaces, tabs, line
# breaks) may appear between an operand and the next `?:`; a separate statement such as
# an undecorated `composer.error` line, or a `val`/`var`/`fun` declaration, breaks the
# chain so the notice call feeds a discarded expression instead of `errorText`.
error_text_chain = re.compile(
    r"val\s+errorText\s*=\s*"
    r"attachmentCoordinator\.pickNotice(?!Res)\b"
    r"(?P<gap1>\s*)\?\s*:"
    r"(?P<gap2>\s*)attachmentCoordinator\.pickNoticeRes\?\.let\s*\{\s*stringResource\(it\)\s*\}"
    r"(?P<gap3>\s*)\?\s*:"
    r"(?P<gap4>\s*)composerActionNotice\(\s*"
    r"actionError\s*,\s*attachmentState\s*,\s*uncertainNotice\s*,\s*\)(?=\s*(?:\?:|$))"
)


def error_text_chain_is_ordered(region: str) -> bool:
    """The fallback chain inside the same `val errorText =` assignment must bind the
    standalone pickNotice first, then the `?:` pickNoticeRes?.let resource branch, then
    the `?:` three-arg composerActionNotice call; whitespace and line breaks are allowed.
    The three operands and two `?:` operators must match continuously inside this one
    assignment: any non-whitespace fragment between an operand and the next `?:` means
    the notice call feeds another variable or a discarded expression instead of
    `errorText`, and must be rejected."""
    match = error_text_chain.search(region)
    if match is None:
        return False
    # Each gap may contain whitespace only; a stray statement line (e.g. a standalone
    # `composer.error` without a `?:` prefix) leaves a non-whitespace fragment here.
    return all(re.fullmatch(r"\s*", match.group(name)) for name in ("gap1", "gap2", "gap3", "gap4"))


require(error_text_region, "attachmentCoordinator.pickNoticeRes?.let", "resource notice keeps second priority")
if not error_text_chain_is_ordered(error_text_region):
    raise AssertionError("errorText chain must bind pickNotice, then ?: pickNoticeRes?.let, then ?: composerActionNotice(...) in order")
if action_notice_call.search(error_text_region) is None:
    raise AssertionError("composerActionNotice must be bound through ?: and receive actionError, attachmentState, uncertainNotice in order")

# Counterexample: remove only the standalone pickNotice first branch while keeping
# pickNoticeRes?.let and the three-arg composerActionNotice call. A plain substring
# check for pickNoticeRes would still pass, so the ordered-chain detector must reject it.
bad_chain = error_text_region.replace(
    "val errorText = attachmentCoordinator.pickNotice\n        ?: attachmentCoordinator.pickNoticeRes?.let",
    "val errorText = attachmentCoordinator.pickNoticeRes?.let",
    1,
)
if error_text_chain_is_ordered(bad_chain):
    raise AssertionError("counterexample: detector missed removal of the standalone pickNotice first branch")

# Counterexample: keep the whole composerActionNotice call but delete only the second
# `?:` that binds it into the errorText assignment; the call then becomes a discarded
# standalone expression while the first two branches and all arguments still match.
bad_second_op = error_text_region.replace(
    "\n        ?: composerActionNotice(",
    "\n        composerActionNotice(",
    1,
)
if error_text_chain_is_ordered(bad_second_op):
    raise AssertionError("counterexample: detector missed removal of the second ?: that binds composerActionNotice into errorText")

# Counterexample: keep both `?:` operators and the whole composerActionNotice call, but
# insert a separate `val` declaration between the resource branch and the notice call.
# The notice then feeds another variable instead of the errorText assignment; the three
# operands still appear in order, so a position-only detector would wrongly accept it.
bad_declaration = error_text_region.replace(
    "\n        ?: composerActionNotice(",
    "\n        val fallback = composer.error\n        ?: composerActionNotice(",
    1,
)
if error_text_chain_is_ordered(bad_declaration):
    raise AssertionError("counterexample: detector missed an intervening declaration splitting the errorText chain")

# Counterexample: keep both `?:` operators, the resource branch and the whole
# composerActionNotice call, but insert an undecorated standalone `composer.error` line
# between the resource branch and the notice call. No `val`/`var`/`fun` keyword appears,
# so a declaration blacklist would still pass; the standalone expression's result is
# discarded and the notice call no longer feeds the errorText assignment.
bad_standalone = error_text_region.replace(
    "\n        ?: composerActionNotice(",
    "\n        composer.error\n        ?: composerActionNotice(",
    1,
)
if error_text_chain_is_ordered(bad_standalone):
    raise AssertionError("counterexample: detector missed a standalone non-declaration expression splitting the errorText chain")

# Counterexample: keep both `?:` operators and every notice call argument, but wrap the
# composerActionNotice result in `.take(0)`; errorText then becomes an empty non-null
# string instead of the action/uncertain-attachment notice. The chain detector must
# reject a member suffix on the final notice operand before the next `?:`.
bad_notice_wrapper = error_text_region.replace(
    "            uncertainNotice,\n        ) ?: composer.error",
    "            uncertainNotice,\n        ).take(0) ?: composer.error",
    1,
)
if error_text_chain_is_ordered(bad_notice_wrapper):
    raise AssertionError("counterexample: detector accepted a `.take(0)` suffix on the composerActionNotice final operand")

# Shared attachment with no available adapter: rejectIncomingShare sets only pickNotice
# and clears pickNoticeRes, so the chain must keep pickNotice ahead of the resource branch.
share_reject = COORD[COORD.index("fun rejectIncomingShare"):COORD.index("}", COORD.index("fun rejectIncomingShare"))]
require(share_reject, "pickNotice = message", "rejected shared attachment sets pickNotice")
require(share_reject, "pickNoticeRes = null", "rejected shared attachment clears pickNoticeRes")

null_error_region = error_text_region.replace("actionError,", "null,", 1)
if action_notice_call.search(null_error_region) is not None:
    raise AssertionError("counterexample null first argument: stop rejection must reach the notice function")
rejection = send.split('HermesChatActionResult.REJECTED ->', 1)[1]
require(rejection, 'actionError = rejectedSendNotice(request?.draft, latestActions.composerFor(latestState), rejectionNotice)',
        "use post-dispatch state rather than the pre-send composition")
if rejection.count('actionError =') != 1 or 'Send rejected by' in rejection:
    raise AssertionError("do not persist generic rejection for uncertain delivery")
for needle in ('val actionError = rejectedSendNotice(draft, before.composer, rejection)', 'assertNull(actionError)',
               'assertEquals(rejection, rejectedSendNotice(draft, released, rejection))',
               'composerActionNotice(actionError, local.project(before.composer), uncertainNotice)',
               'assertNull(composerActionNotice(actionError, rows, uncertainNotice))',
               'assertEquals(rejection, composerActionNotice(rejection, rows, uncertainNotice))',
               'assertEquals(HermesChatActionResult.REJECTED, outcome.action)', 'rejectedSendNotice(send.attachmentSendRequest?.draft,'):
    require(UI_TEST, needle, "applied uncertainty is not a sticky rejection after reconciliation")
require(applied, 'draftText = if (result.message.attachmentBindings.isEmpty()) "" else delivered.draftText',
        "do not re-display a plain draft immediately after success")
recovery = UI_TEST[UI_TEST.index("fun restoredBatchSurvivesOmittedComposer"):UI_TEST.index("fun consecutivePublicTextSends")]
for needle in ('read("restore", SessionReadSnapshot(session, composer = failed))', 'read("omitted", SessionReadSnapshot(session,',
               'read("empty", SessionReadSnapshot(session, composer = ComposerState()))', "assertEquals(failed, repo.state.composer)",
               "assertEquals(failed.attachments, owner.project(current))", "actions.send(plain)", "assertFalse(repo.begin(plain))",
               "owner.pick(batch,", "fun admittedPlainDraftAfterClearance", 'listOf(null, "changed", "")',
               'assertEquals(edit ?: "new draft", text)', "actions.send(stale)", 'assertEquals("", owner.draftText(repo.state.composer))'):
    require(recovery, needle, "repository restoration and dispatch through the same session owner")
overlap = UI_TEST[UI_TEST.index("fun lateReadCannotRollBackAnEditedOrReorderedRetry"):UI_TEST.index("fun latestPickerWins")]
for needle in ('original.copy(text = "edited")', "original.attachments.reversed()", 'ReadSessionIntent(pickFence, "overlap")',
               "repo.apply(secondFailure)", "picks.finish(secondFailure, false)", "composer = failed.copy()",
               "assertEquals(snapshot.workspace, repo.state.workspace)", "assertEquals(latest, current)",
               "assertTrue(picks.canPick(current, pickFence))", "assertFalse(picks.canSend(current, batch))",
               "assertFalse(picks.canDispatch(current, original, prepared))", "assertTrue(picks.canDispatch(current, draft, prepared))",
               'val later = latest.copy(draftText = "later")', "assertEquals(later, repo.state.composer)",
               "assertFalse(picks.canDispatch(repo.state.composer, draft, prepared))"):
    require(overlap, needle, "released retry fails again before stale read returns")
retry = UI_TEST[UI_TEST.index("fun readAdmittedDuringAttachmentRetry"):UI_TEST.index("fun latestPickerWins")]
for needle in ('repo.begin(ReadSessionIntent(pickFence, "during-retry"))', "if (readFirst)",
               "assertEquals(uploading, repo.state.composer)", "assertTrue(owner.isClearedFailure(failed))",
               "if (!readFirst) applyRead()", "actions.send(SendMessageIntent(", "owner.pick(next,"):
    require(retry, needle, "both retry/read completion orders")
composer_start = SHELL.index("private fun Composer(")
action_button = re.compile(r"^(?:private|internal)[ \t]+fun[ \t]+ActionButton[ \t]*\(", re.MULTILINE)
composer_end = action_button.search(SHELL, composer_start)
if composer_end is None:
    raise AssertionError("missing ActionButton declaration after Composer")
composer = SHELL[composer_start:composer_end.start()]
region, controls = composer.split("\n        Row(", 1)
for needle in ("minOf(120.dp, maxHeight / 4)", "LazyColumn(", ".heightIn(max = listLimit)",
               "items(attachmentState) { attachment ->", "attachment.filename.take(96)", "maxLines = 2",
               "TextOverflow.Ellipsis", "attachment.status.attachmentStatusLabel()", "if (canRemove(attachment))",
               "hermes-chat-attachment-${attachment.selectionId}", "hermes-chat-remove-${attachment.selectionId}",
               "onClick = { onRemove(attachment) }"):
    require(region, needle, "bounded scrolling attachment rows with removal")
require(region.split("if (canRemove(attachment))", 1)[1], 'R.string.composer_attachment_remove_description',
        "READY and failed picks share a status-neutral removal description")
remove_marker = 'hermes-chat-remove-${attachment.selectionId}'
remove_block = region[region.index("if (canRemove(attachment))"):]
if remove_marker not in remove_block:
    raise AssertionError("remove ActionButton exposes the selection-scoped test tag")
for needle in ("label = stringResource(R.string.composer_attachment_remove)", remove_marker,
               "onClick = { onRemove(attachment) }"):
    require(remove_block, needle, "remove button keeps label, selection tag and removal callback")


def remove_description_binds_filename(block: str) -> bool:
    if "description = context.getString(" not in block:
        return False
    desc = block[block.index("description ="):block.index("tag =")]
    if "R.string.composer_attachment_remove_description" not in desc:
        return False
    if "attachment.status.name" in desc:
        return False
    # The getString call must be the complete description expression: a member suffix
    # such as `.take(0)` or a safe-call chain (`?.let { ... } ?: ""`) would empty the
    # description and drop the filename identifier. The call's closing paren may be
    # followed by `?.`, `.`, `?:`, `!!` or a lambda; any of those means the getString
    # result is no longer the description expression itself.
    if re.search(r"getString\([^()]*\)\s*(?:\?\.|\.|\?\?|!!)", desc):
        return False
    arg = desc.split("R.string.composer_attachment_remove_description,", 1)[1].strip().splitlines()[0].strip()
    return arg == "name,"


if not remove_description_binds_filename(remove_block):
    raise AssertionError("remove description must use the filename resource with the current attachment `name` as its format argument")
# In-memory counterexamples keep the resource key, label, tag and removal callback; only the
# format argument is swapped: an empty string loses the filename, a raw status enum name reads
# READY/FAILED and cannot distinguish multiple attachments sharing the same status.
empty_arg_block = remove_block.replace("name,", '"",', 1)
enum_arg_block = remove_block.replace("name,", "attachment.status.name,", 1)
if remove_description_binds_filename(empty_arg_block):
    raise AssertionError("counterexample empty filename: description lost the attachment name and must be flagged")
if remove_description_binds_filename(enum_arg_block):
    raise AssertionError("counterexample raw status enum name: same-status attachments are indistinguishable and must be flagged")

# Counterexample: keep the resource key, filename argument, label and tag, but wrap the
# getString description in `.take(0)`; the accessibility description then becomes empty
# and no longer identifies the attachment by filename. The description detector must
# reject the member suffix on the getString call.
empty_desc_wrapper = remove_block.replace(
    "                                    name,\n                                ),",
    "                                    name,\n                                ).take(0),",
    1,
)
if remove_description_binds_filename(empty_desc_wrapper):
    raise AssertionError("counterexample: detector accepted a `.take(0)` suffix on the remove-description getString")


def remove_description_has_filename_slot(text: str) -> bool:
    # The getString call supplies one filename argument only, so the valid slot
    # list must be exactly `[%1$s]`; an extra second slot (e.g. `%2$s`) has no
    # matching argument and would raise MissingFormatArgumentException at format time.
    return valid_placeholders(text) == ["%1$s"]


_FAILURE_WORDS = ("failed", "failure", "error", "失败", "错误")

REMOVE_DESCRIPTION_EXPECTED = {
    "values": "Remove attachment %1$s",
    "values-zh-rCN": "移除附件 %1$s",
}


def remove_description_is_neutral(text: str) -> bool:
    """The shared remove button also removes removable READY files, so its
    screen-reader description must stay status-neutral and must not name a
    failed or error state."""
    lowered = text.lower()
    return not any(word in lowered for word in _FAILURE_WORDS)


def remove_description_matches_expected(text: str, locale: str) -> bool:
    """The removal description must equal the frozen per-locale expected copy.
    The neutrality wordlist alone cannot catch an opposite-action wording such
    as `Add attachment %1$s`, which keeps the filename slot yet reads out an add
    operation while the button actually removes the attachment."""
    return text == REMOVE_DESCRIPTION_EXPECTED[locale]


for locale in ("values", "values-zh-rCN"):
    strings = load_strings(ROOT / "android/app/src/main/res" / locale / "strings.xml")
    remove_text = strings.get("composer_attachment_remove_description", "")
    if not remove_description_has_filename_slot(remove_text):
        raise AssertionError(
            f"remove description in {locale} must keep a valid %1$s filename slot; an escaped %% pair does not count"
        )
    if not remove_description_is_neutral(remove_text):
        raise AssertionError(
            f"remove description in {locale} must stay status-neutral; the shared button also removes READY files"
        )
    if not remove_description_matches_expected(remove_text, locale):
        raise AssertionError(
            f"remove description in {locale} must keep its frozen expected copy; the shared button removes "
            "READY files and the action wording must stay Remove/移除, not Add/添加"
        )

# Counterexamples: the good description binds the filename slot. `%%1$s` escapes
# the leading percent to a literal `%`, so the screen-reader description stays a
# fixed `移除附件 %1$s` string and cannot distinguish attachments. A substring
# match still finds `%1$s` after the second `%`; the semantic slot check rejects it.
if not remove_description_has_filename_slot("Remove attachment %1$s"):
    raise AssertionError("counterexample: good remove-description fixture was rejected")
bad_remove_escaped_percent = "移除附件 %%1$s"
if remove_description_has_filename_slot(bad_remove_escaped_percent):
    raise AssertionError("counterexample: detector accepted an escaped %%1$s percent as the filename slot")

# Counterexample: keep the filename slot and the escaped-percent handling, but add
# a second unmatched slot; the remove-description getString call passes only `name`,
# so the extra slot would raise MissingFormatArgumentException at format time.
bad_remove_extra_slot = "Remove attachment %1$s %2$s"
if remove_description_has_filename_slot(bad_remove_extra_slot):
    raise AssertionError("counterexample: detector accepted an extra unmatched slot in the remove description")
# Uppercase conversion: `%2$S` requires a second argument the remove-description
# getString call does not pass. The old scanner only accepted `[sd]` after `$`,
# ignored `S`, and dropped this slot from the list; formatting would raise
# MissingFormatArgumentException.
bad_remove_upper_slot = "Remove attachment %1$s %2$S"
if remove_description_has_filename_slot(bad_remove_upper_slot):
    raise AssertionError("counterexample: detector accepted an uppercase-conversion slot in the remove description")
# Neutrality counterexamples keep the valid `%1$s` filename slot but switch the
# wording to a failure-specific description. The shared button removes READY and
# failed picks alike, so such wording must be rejected even though the slot and
# bilingual placeholder parity still hold.
bad_remove_failed_en = "Remove failed attachment %1$s"
bad_remove_failed_zh = "移除失败附件 %1$s"
if remove_description_is_neutral(bad_remove_failed_en):
    raise AssertionError("counterexample: detector accepted a failure-specific English remove description")
if remove_description_is_neutral(bad_remove_failed_zh):
    raise AssertionError("counterexample: detector accepted a failure-specific Chinese remove description")

# Opposite-action counterexamples keep the valid `%1$s` filename slot and stay free
# of failure words, so the neutrality wordlist passes them; the exact-copy detector
# must reject them because the button reads out an add operation while it removes.
bad_remove_add_en = "Add attachment %1$s"
bad_remove_add_zh = "添加附件 %1$s"
if remove_description_matches_expected(bad_remove_add_en, "values"):
    raise AssertionError("counterexample: detector accepted an add-action English remove description")
if remove_description_matches_expected(bad_remove_add_zh, "values-zh-rCN"):
    raise AssertionError("counterexample: detector accepted an add-action Chinese remove description")
for needle in ("BasicTextField(", 'tag = "hermes-chat-attachment"', 'tag = "hermes-chat-send"', 'tag = "hermes-chat-stop"'):
    require(controls, needle, "composer controls outside the attachment list")
require(dispatch, "!coordinator.acceptsText(intent.text)", "distinguish confirmed clearance from an explicit edit")
require(SHELL, "onDraftChanged = {\n                    attachmentCoordinator.editedText = it", "user owns text edits")
require(SHELL, "attachmentCoordinator.editedText = share.text", "incoming share owns its text edit")
if SHELL.count("editedText") != 2 or "editedText" in send or "editedText" in HOST:
    raise AssertionError("Send must not promote submitted text to an edit, even when deferred or rejected")
if dispatch.count("coordinator.finish(") != 1 or dispatch.index("coordinator.finish(") < dispatch.index("repository.apply(result)"):
    raise AssertionError("only finalize admitted text after result application")
finish = COORD[COORD.index("fun finish("):COORD.index("internal fun SendResult.clearsDraft")]
require(finish, "retained = ComposerState(\n            draftText = admittedText ?: ", "bind exact text to retained files")
if "editedText =" in finish.split("pickNotice = null", 1)[1] or "localText =" in finish:
    raise AssertionError("non-clearing delivery cannot replace explicit edits")
ownership = UI_TEST[UI_TEST.index("fun admittedTextSurvives"):UI_TEST.index("fun admittedPlainDraftAfterClearance")]
for step in ('picks.finish(failure, false, submitted.text)', 'assertEquals(edit, picks.editedText)',
             'assertEquals(batch, picks.retryOperation(released, pickFence))', 'fun attachmentDispatchDoesNotShadow',
             'owner.select(adapter, batch,', 'actions.sendDraft(send, null)', 'actions.sendDraft(intent("stale"), adapter)',
             'assertEquals(0, sends)', 'val outcome = actions.sendDraft(send, adapter)', 'assertEquals(1, sends)',
             'assertFalse(outcome.clearDraft)', 'assertEquals(ComposerAttachmentStatus.UNCERTAIN,',
             'assertEquals(prior, owner.editedText)', 'read("omitted", ComposerState())', 'assertTrue(held === owner)',
             'assertEquals(send.text, held.draftText(ComposerState()))', 'if (edit == "") held.editedText = ""',
             'read("next", terminal)', 'val reattached = HermesChatActionDispatcher(repo, FailingModelPort)',
             'assertEquals(terminal, current)', 'assertEquals(edit ?: other.text, live.draftText(current))',
             'reattached.sendDraft(send, adapter)', 'assertEquals(1, sends)'):
    require(ownership, step, "dispatch retains the admitted draft without shadowing a later binding")
    ownership = ownership.split(step, 1)[1]
for needle in ("sameSessionReadsCannotLoseReleasedBatchOrReplayUncertainRetry", "consecutivePublicTextSendsRespectExplicitEditsAndPendingPicks",
               "clearedRetryRejectsStaleCustodyButAllowsPlainSendAndNewPick", "latestPickerWinsInBothCallbackOrdersWithinOneBatch",
               'assertEquals(ComposerState(), read("stale", failed.copy()))', 'actions.send(SendMessageIntent(pickFence, "plain", "next"))',
               "assertTrue(picks.canSend(refresh, next))", "if (oldFirst) assertFalse(pending.consume(old))", "assertTrue(pending.consume(latest))",
               'read("old", failed.copy())', "assertTrue(picks.canDispatch(empty, draft, picks.files()))",
               "assertFalse(picks.canDispatch(stale, draft, picks.files()))", 'error("confirmed replay")'):
    require(UI_TEST, needle, "owner read and dispatcher regressions")
if "firstOrNull" in send or "localDraft" in SHELL or send.index("if (outcome.clearDraft)") > send.index("pendingPick.cancel()"):
    raise AssertionError("do not drop selections or clear based on APPLIED alone")
for needle in ("remoteReference", "currentOperationAttachmentBindingIsAccepted",
               "preSendCustodySurvivesDispatcherRecreationButNotOwnerOrGenerationChange",
               "firstSendUsesReadyBatchWithoutCompositionTokenOrAdmittedSnapshot",
               "dispatchRequiresTheEntireLivePreparedBatchBeforeAdmission",
               "composeSendProjectsEveryReceiptAndRequiresExactClearedDelivery",
               "retainedSelectionsBlockPlainSendAndSessionReplacementInvalidatesPicker",
               "differentUrisWithDuplicateBytesKeepFirstReadySelection", "uncertainDraftSurvivesRecreationWithoutReplay",
               "invalidPickCanBeRemovedWithoutLosingReplacementOrText",
               "unsupportedDeliverySurvivesRecreationWithoutRepickOrSend",
               "unsupportedPreparationAllowsRemovalOrSameUriRetry",
               "cachedDeliveryRejectionsCannotBeRepickedOrResent", "picks.canDispatch(refresh, retry, picks.files())",
               "assertFalse(picks.canDispatch(changed, retry, picks.files()))",
               "rejectedBatchIgnoresExtraPicksAndConfirmedRetryStaysClearedAfterRecreation",
               "ordinaryTextDispatchClearsTheLocalDraft"):
    require(UI_TEST, needle, "typed UI attachment contract")
for needle in ("AttachmentDeliveryClaim.Existing", "AttachmentDeliveryState.CONFIRMED", "AttachmentDeliveryState.UNCERTAIN"):
    require(ATTACH, needle, "adapter custody contract")
if "ACTION_OPEN_DOCUMENT" in (HOST + SHELL + COORD) or "ContentResolver" in (HOST + SHELL + COORD):
    raise AssertionError("Compose layer must use the typed picker seam, not platform picker/runtime calls")
if any(call in HOST + SHELL + COORD for call in (".deliver(", ".upload(", "submitTurn(")) or ".send(" in callback:
    raise AssertionError("no direct transport or picker submission")

print("ISSUE41_STATIC_OK prepare_only_picker all_ready_send native_owner confirmed_cleared_retention session_fence")
