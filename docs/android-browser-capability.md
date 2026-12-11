# Android browser capability boundary

Issue #9 is a narrow capability contract, not a browser backend. The Android
product is **embedded-WebView-only** in this slice. **WebView is not Computer Use**:
displaying the Hermes WebUI in the app does not provide arbitrary screen
perception, pointer/keyboard control, or browser automation.

## Typed capabilities and fail-closed defaults

`BrowserCapabilityKind` distinguishes:

- `WEBVIEW`: the existing embedded Android WebView surface;
- `BROWSER_AUTOMATION`: a future browser automation backend;
- `COMPUTER_USE`: a future computer-use backend with screen and input control.

`BrowserCapabilityBoundary` performs preflight and admission checks before any
future backend execution. `BrowserBackendRegistry` is empty by default, and
this slice registers or launches no backend. Therefore browser automation and
Computer Use return structured unavailable/unsupported results with stable
reason codes instead of attempting a fallback, process launch, network
connection, or installation.

The current status surface contains only `BrowserCapabilitySnapshot`: the
embedded-WebView-only flag, registry counts, verified capability kinds, and
bounded allow-listed diagnostic values. It does not expose consent tokens,
URLs, prompts, credentials, backend handles, exception text, or raw backend
state. `HermesRuntime.statusJson(includeToken)` includes this sanitized
snapshot under `browserCapabilities`; the existing `includeToken` behavior is
not a browser capability grant.

## Stable reason codes

These values are part of the contract. Additions require an explicit contract
change; callers must not parse diagnostic prose.

| Code | Meaning |
|---|---|
| `embedded_webview_only` | The supported browser surface is the embedded WebView. |
| `backend_registry_empty` | No backend is registered. |
| `backend_unverified` | A backend declaration is not verified for this capability. |
| `capability_unsupported` | The capability is outside the current Android boundary. |
| `consent_required` | Explicit consent scope is missing or does not cover the capability. |
| `consent_expired` | The consent scope is past its expiry. |
| `session_lease_expired` | A future session lease has expired. |
| `network_constraint` | The required network behavior is not admitted by the platform boundary. |
| `storage_constraint` | The required storage access is not admitted by the platform boundary. |
| `accessibility_constraint` | Accessibility/screen-control prerequisites are unavailable. |
| `oem_constraint` | Android/OEM policy prevents the required behavior. |
| `cleanup_required` | A future session must be cleaned up before it can be released. |
| `invalid_request` | The request is not a valid boundary request. |
| `backend_execution_not_implemented` | This foundation declares no backend execution path. |

Reason codes are diagnostic values only. They do not grant access or imply
that a backend exists.

## Consent-scoped lease and cleanup interface

This is a **consent-scoped** lease and cleanup interface.

Future supported backends must receive an explicit `BrowserConsentScope` that
names only an opaque scope identifier, capability set, grant time, and expiry.
The boundary creates a bounded `BrowserSessionLease` for an admitted future
session. The lease is scoped to the consent record, has a maximum duration,
and must be closed through the idempotent cleanup interface. No credential,
URL, prompt, token, or backend handle is stored in these value objects.

`BrowserAuditLog` is a bounded, redacted interface for future admissions. Its
events contain only time, typed capability, state, and stable reason code. It
must not become a request log or a place to persist user content or secrets.

There is no true runtime admission caller in this slice. Enforcement is
contract-only: no backend is implemented, and no existing Android caller is
invented to consume this boundary.

## Android constraints

A future backend must explicitly preflight all of these dimensions and fail
closed when evidence is missing:

- **Network:** Android connectivity, TLS, proxy/VPN and offline behavior are
  separate concerns. A configured model or WebView connection does not prove
  that a browser backend may reach an arbitrary host. Do not infer network
  access from a status page or from a remote browser configuration.
- **Storage:** app-private storage, a system file-picker URI grant, and another
  app's private or `Android/data` directory are different scopes. A URI grant
  does not become a global filesystem path. Do not request broad storage access
  as a fallback.
- **Accessibility:** screen reading, pointer injection, keyboard injection and
  Android accessibility-service admission are separate capabilities. A WebView
  DOM or JavaScript bridge is not evidence of device-wide accessibility or
  Computer Use.
- **OEM:** background limits, battery optimization, permission managers,
  security scanners, WebView provider versions, and vendor policies can change
  behavior on Xiaomi/HyperOS and other OEM builds. Container or emulator
  evidence is not device admission; unsupported OEM behavior remains closed.

No backend, process launch, browser installation, accessibility-service wiring,
permission escalation, or status UI panel is part of this foundation slice.

## Verification boundary

The repository contract check reads the Kotlin source, this document, the
runtime status serialization, and workflow registration without running
Gradle, Kotlin, Android, an APK, ADB, an emulator, or a device. Those layers
remain unverified until a maintainer performs the permitted build and device
validation.
