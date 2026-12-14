#!/usr/bin/env python3
"""Focused production-source contracts for Issue #39 model controls."""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
JAVA = ROOT / "android/app/src/main/java/io/github/hermesandroid"
UI = JAVA / "ui"
CHAT = UI / "chat"


def require(text: str, needle: str, label: str) -> None:
    if needle not in text:
        raise AssertionError(f"{label}: missing {needle!r}")


def main() -> int:
    state = (UI / "HermesUiState.kt").read_text(encoding="utf-8")
    port = (UI / "HermesFeaturePort.kt").read_text(encoding="utf-8")
    host = (CHAT / "HermesChatHost.kt").read_text(encoding="utf-8")
    controls = (CHAT / "HermesModelControls.kt").read_text(encoding="utf-8")
    shell = (CHAT / "HermesChatShell.kt").read_text(encoding="utf-8")
    test = (ROOT / "android/app/src/test/java/io/github/hermesandroid/ui/HermesUiContractTest.kt").read_text(encoding="utf-8")

    for needle in ("availableModels", "currentModel", "defaultModel", "supportedThinkingLengths", "thinkingLength"):
        require(state, needle, "typed model state")
    for needle in (
        "SelectModelIntent", "SetDefaultModelIntent", "SetThinkingLengthIntent", "readBackModel",
        "val readBackModel: ModelRef,",
        "PROVIDER_UNAVAILABLE", "HermesErrorCode.UNSUPPORTED",
        "ThinkingLengthFailed",
        "if (!owns(result)) {",
        "return ApplyResult.REJECTED",
        "models = currentState.models.copy(thinkingLength = result.thinkingLength)",
        "val providerUnsupportedResult = result is ThinkingLengthFailed &&",
        "return if (providerUnsupportedResult) ApplyResult.UNSUPPORTED else ApplyResult.APPLIED",
    ):
        require(port, needle, "typed model port")
    for needle in (
        "fun selectModel", "fun setDefaultModel", "fun setThinkingLength",
        "repository.state.sessionFence != intent.fence", "featurePort.selectModel(intent)",
        "repository.apply(result).toChatResult(result.error)",
        "this == ApplyResult.UNSUPPORTED -> HermesChatActionResult.UNSUPPORTED",
        "this == ApplyResult.STALE_SESSION -> HermesChatActionResult.STALE_SESSION",
        "this == ApplyResult.REJECTED -> HermesChatActionResult.REJECTED",
        "this == ApplyResult.APPLIED -> HermesChatActionResult.APPLIED",
        "HermesChatActionResult.PROVIDER_UNAVAILABLE",
        "HermesChatActionResult.UNSUPPORTED",
        "error != null -> HermesChatActionResult.REJECTED",
    ):
        require(host, needle, "production action boundary")
    if "error?.code == io.github.hermesandroid.ui.HermesErrorCode.UNSUPPORTED" in host:
        raise AssertionError("Compose action boundary must not classify every UNSUPPORTED error as unsupported")
    for needle in (
        "HermesModelControls", "hermes-model-picker", "hermes-model-default", "hermes-thinking-",
        "Provider unavailable: model controls are deferred.",
        "Provider unavailable: model control was rejected.",
        "Unsupported model control: the provider rejected this value.",
        "Session changed: model control was not applied.", "supportedThinkingLengths",
        "tag = modelControlTag(option.ref)",
        "provider-length=",
    ):
        require(controls, needle, "native model controls")
    require(
        controls,
        "enabled = controlsAvailable && state.models.availableModels.isNotEmpty(),",
        "model picker remains enabled from usable inventory",
    )
    require(
        controls,
        "enabled = controlsAvailable && currentOption != null && state.models.defaultModel != current,",
        "default model control retains current-model readiness gate",
    )
    require(controls, "modelControlsAvailable(state.models)", "model controls availability binding")
    require(controls, "internal fun modelControlsAvailable", "model controls availability helper")
    require(shell, "modelControls: (@Composable", "shell extension point")
    for needle in (
        "providerUnsupportedThinkingLengthPreservesTheLastAcceptedValue",
        "providerSuccessThinkingLengthIsAcceptedWithoutLocalCapabilityMetadata",
        "defaultModelResultRequiresProviderReadback",
        "modelControlFailuresRemainFailuresAtTheComposeActionBoundary",
        "ownedModelUnsupportedErrorsRemainRejectedAtTheComposeActionBoundary",
        "staleApplyWinsOverProviderErrorAtTheComposeActionBoundary",
        "rejectedApplyWinsOverUnsupportedErrorAtTheComposeActionBoundary",
        "staleThinkingLengthResultRemainsRejectedAtTheComposeActionBoundary",
        "modelControlsDisableWhileInventoryLoadsOrReportsAnError",
        "modelControlTagsPreserveStructuredModelIdentity",
    ):
        require(test, needle, "focused contract test")
    if "WebView" in controls or "HermesRuntime" in controls:
        raise AssertionError("model controls must not depend on runtime or WebView APIs")

    print("ISSUE39_STATIC_OK model_controls=typed session_fenced thinking_capabilities=advertised")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
