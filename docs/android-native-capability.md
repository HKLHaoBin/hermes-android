# Android native capability boundary

Issue #13 foundation scope is a closed-world admission boundary around the
existing `MainActivity` WebMessage bridge. It does not add a JavaScript
interface, a new bridge method, a permission, a picker implementation, or
Android device behavior.

## Authority and gates

The existing WebView transport remains the authority for caller admission.
`MainActivity` still requires all of the following before it reaches the
capability allowlist:

- exact `http://hermes.localhost:19123` shell origin;
- a main-frame WebMessage;
- the per-activity nonce carried by the existing shell URL and message;
- the existing `shellPageReady` gate, which is also retained by every `Bridge`
  method through `bridgeAuthorized`.

`NativeCapabilityBoundary` is a post-gate method boundary, not a second origin
or authentication system. Unknown method names are rejected. A denied method
gets the existing null-value reply shape; it is never dynamically dispatched.
`addJavascriptInterface`, arbitrary reflection/dispatch, URL token authority,
and a second WebView authority are outside this contract.

## Closed-world method map

Every current method in `MainActivity.Bridge` appears exactly once in the
allowlist. The capability names are stable wire-independent identifiers:

| Bridge method | Capability |
|---|---|
| `start`, `stop`, `restart` | `service_control` |
| `keepAwake`, `setKeepAwake`, `autoStart`, `setAutoStart` | `preferences` |
| `batteryOptimized`, `requestBatteryExemption` | `battery_optimization` |
| `openAppSettings` | `app_settings` |
| `openExternal` | `external_link` |
| `copyText` | `clipboard` |
| `shareText` | `sharing` |
| `takeSharedText`, `clearSharedText` | `shared_text` |
| `toast` | `user_feedback` |
| `deviceInfo` | `device_info` |
| `registerAgentJob`, `activateAgentJob`, `reconcileAgentJob`, `bindAgentJob`, `scheduleAgentJob`, `resumeAgentJob`, `pauseAgentJob`, `cancelAgentJob` | `agent_jobs` |

The file chooser remains the existing `WebChromeClient`/system-picker surface;
it is not silently promoted into this WebMessage allowlist.

## Independent status model

Each capability reports four independent dimensions plus a stable failure code:

- `availability`: `available` or `unavailable`;
- `permission`: `not_required`, `granted`, `denied`, or `not_declared`;
- `authorization`: `authorized`, `not_authorized`, or `disabled`;
- `failure`: an allowlisted code such as `none`, `permission_not_declared`,
  `native_disabled`, or `unknown_method`.

The current bridge capabilities are available, require no new runtime
permission, and start authorized. This is a declaration of the existing
bridge boundary, not a claim that an OEM will make every user action succeed.
The native implementation remains responsible for its existing operation-level
checks and failures.

`media`, `camera`, and `microphone` are explicitly present in the status
snapshot as:

- availability: `unavailable`;
- permission: `not_declared`;
- authorization: `not_authorized`;
- failure: `permission_not_declared`.

No permission is added to `AndroidManifest.xml`, and this foundation does not
request, open, record, or select media. Accessibility, IME, orientation,
large-screen behavior, notification behavior, and picker behavior are not
implemented here.

## Fail-closed admission and native-only disable

`NativeCapabilityBoundary.admit` resolves a wire method only through the
allowlist. A missing method, unavailable capability, missing/denied permission,
not-authorized capability, or native disable returns `admitted = false` and a
stable failure code. No fallback method or capability is inferred.

A native Kotlin caller may call the internal `disableNative` control. It records
a disabled status and prevents future admission for that capability. There is
no WebMessage method to disable or re-enable a capability, and no JavaScript
value can mutate the boundary policy.

## Bounded redacted audit

`NativeCapabilityAuditLog` retains at most 128 events by default and never more
than its hard bound of 512. Events contain only the allowlisted method enum,
capability enum, outcome, the four status dimensions, a stable failure code,
and a timestamp. They do not contain method arguments, nonce values, clipboard
or share text, URLs, URIs, paths, credentials, permission tokens, or exception
text. The audit log is not serialized into the WebUI status response.

## Status projection

The existing `HermesRuntime.statusJson(includeToken)` projection adds only the
sanitized `nativeCapabilities` snapshot from the one shared process-local
boundary. It contains `enabled` and the capability status array. It does not
expose the WebMessage nonce, bridge arguments, audit records, or any native
operation payload. The existing runtime token behavior and `AssetServer`
referer/status boundary are unchanged.

## Verification boundary

`scripts/test_android_native_capability_contract.py` checks the allowlist against
the actual `Bridge` methods, the admission placement and preserved WebView
gates, the status projection, redaction, disabled/media policies, and this
document. The allowed checks for this foundation are focused Python/source
static checks, Python compilation of the touched test, and `git diff --check`.
Gradle/Kotlin/Android/APK/CI/container/ADB/emulator/device behavior is not
claimed by this slice.
