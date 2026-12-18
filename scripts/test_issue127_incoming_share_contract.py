#!/usr/bin/env python3
"""Focused source contract for native ACTION_SEND delivery into Compose custody."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def require(text: str, marker: str, label: str) -> None:
    if marker not in text:
        raise AssertionError(f"missing {label}: {marker}")


def main() -> int:
    activity = (ROOT / "android/app/src/main/java/io/github/hermesandroid/MainActivity.kt").read_text()
    host = (ROOT / "android/app/src/main/java/io/github/hermesandroid/AndroidChatAttachmentHost.kt").read_text()
    shell = (ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/chat/HermesChatShell.kt").read_text()
    contract = (ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/chat/HermesChatHost.kt").read_text()
    manifest = (ROOT / "android/app/src/main/AndroidManifest.xml").read_text()

    require(activity, "Intent.EXTRA_STREAM", "stream extraction")
    require(activity, "chatAttachmentHost.deliverIncomingShare", "native host handoff")
    require(activity, "收到的分享内容为空或不受支持", "visible empty-share rejection")
    require(host, "pendingIncomingShare", "cold-delivery custody")
    require(host, "setIncomingShareListener", "warm-delivery listener")
    require(host, 'AttachmentFailureCode.CAPABILITY_UNSUPPORTED', "unsupported MIME rejection")
    require(shell, "attachmentCoordinator.editedText = share.text", "unsent text draft")
    require(shell, "attachmentCoordinator.select(adapter, operation, share.uri, current)", "bounded attachment custody")
    require(shell, "rejectIncomingShare", "visible stream rejection")
    require(contract, "data class IncomingShare", "typed share contract")
    require(manifest, 'android:mimeType="*/*"', "stream-capable intent filter")
    if "sendDraft" in activity or "SendMessageIntent" in activity:
        raise AssertionError("share handling must never auto-send")
    print("ISSUE127_STATIC_OK action_send=text_draft_or_visible_rejection stream=bounded_unsent_or_visible_rejection warm_cold=covered no_auto_send")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
