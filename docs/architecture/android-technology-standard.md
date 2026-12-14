# Canonical Android technology standard

This standard is pinned to the current Android source at the Issue #54 worker
base and is scoped to the current target `integration/issue-13-pr26-refresh`.
It defines the boundary for new work; it does not claim that the shipped
launcher has completed a migration.

## Current implementation

The product is a hybrid Kotlin Android host:

- `MainActivity` creates and owns the Android `WebView`, its runtime loading,
  cookie/session setup, WebMessage bridge, console route, file chooser, and
  activity lifecycle handling. The WebView remains the launcher/runtime path.
- The same activity also creates a `ComposeView`, applies `HermesTheme`, and
  layers the Compose chat surface with the WebView and status view in a
  `FrameLayout`. Route selection can show the chat surface or the WebView
  console.
- The Compose chat host currently receives `DeferredHermesChatHost`. That host
  exposes no live `HermesUiRepository` or `HermesFeaturePort` and reports the
  native chat as deferred. It is therefore a native presentation foundation and
  deferred/overlay path, not evidence that the full launcher has migrated.

The inspected presentation contracts already provide the intended seam:
`HermesUiState` is a value-based state snapshot, `HermesFeatureIntent` and
`HermesFeatureResult` are typed contracts, and `HermesFeaturePort` contains no
Android, WebView, credential, or transport API.

## Standard for new native UI

New native presentation slices use Kotlin and Jetpack Compose over typed,
immutable UI state and typed intent/result seams. Composables render typed state
and emit typed intents only. Adapters, repositories, and hosts own admission,
side effects, persistence, transport, and result application.

Design tokens and theme behavior remain explicit and product-owned. New
surfaces use `HermesTheme` and the `HermesTokens` family for color, surface,
spacing, radii, motion, reduced transparency, and reduced motion rather than
recreating those decisions inside a screen.

Native Android, WebView, runtime, network, credential, and any JNI/Rust
capability ownership stays below presentation in native adapters or hosts. The
inspected source does not define a JNI/Rust presentation API; if such a
capability is added, it must follow the same lower-layer boundary rather than
be exposed through a Composable.

## Capability ownership

Capability ownership is explicit and does not move into Composables:

- The Android picker remains the `MainActivity` `WebChromeClient` and system
  picker surface. Attachment custody and typed delivery belong to the native
  attachment adapter/transport boundary.
- WebView loading, the secure WebMessage admission gates, bridge methods,
  runtime cookies, and console routing remain in the Android host/runtime
  layers. The native capability boundary remains closed-world and fail-closed.
- Permissions and activity lifecycle remain platform-host responsibilities;
  `MainActivity` currently requests notification permission and forwards WebView
  lifecycle events. IME and accessibility behavior are also host/platform
  concerns, not presentation-to-capability shortcuts. The inspected capability
  foundation explicitly does not implement those behaviors.
- Network, credentials, and runtime operations remain behind native/runtime
  adapters and typed ports. A presentation layer may observe their typed state
  and results, but it does not access their handles, tokens, or transports.

## Migration and rollback

Compose is a candidate and foundation path, not a claim that the entire shipped
launcher is Compose-native. Each new slice must retain the existing WebView and
Android `View` fallback, plus the native lifecycle and capability paths, until
that slice passes its own acceptance gates. A failed or incomplete slice must
be removable or bypassable without deleting the sibling WebView, picker,
bridge, runtime, attachment, or capability contracts.

A migration step is complete only when its state/intent/result seam, adapter
ownership, fallback behavior, and rollback behavior are independently
reviewable. Do not replace a deferred host with an inferred live adapter or
promote an existing foundation into a migration claim.

## Issue and PR boundaries

Work is current-target based: review against the pinned source and
`integration/issue-13-pr26-refresh`, not against an assumed future launcher.
Each issue/PR should own one narrow, independently reviewed slice. It must not
delete sibling contracts, silently change their wire or custody semantics, or
move picker, WebView, permission, lifecycle, runtime, credential, network, or
other capability ownership into presentation.

Every PR description must name deferred gates when they are not run:
Gradle/Kotlin compilation, APK packaging or APK acceptance, CI workflow
execution, ADB installation/identity checks, and emulator/device acceptance.
A documentation or source/static slice does not imply any of those gates.

## Evidence policy

Evidence classes are separate and must not be combined or overclaimed:

1. Source/static checks establish inspected markers, contract shape, and
   documentation consistency.
2. Kotlin/Gradle compilation establishes compilation only.
3. APK and CI evidence establishes the artifact/workflow checks that actually
   ran only.
4. ADB, emulator, and physical-device acceptance establishes device behavior
   only for the exact device and scenario exercised.

This document records architecture and boundaries. It is not evidence of
Kotlin/Gradle compilation, APK creation, CI success, ADB operation, emulator
behavior, or device acceptance unless those checks are separately run and
reported.
