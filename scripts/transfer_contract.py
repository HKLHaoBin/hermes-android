"""Pure contract primitives for selective Hermes data transfer.

This module deliberately has no Android, filesystem, network, credential, or live
runtime adapters.  It describes the package and restore boundaries that adapters
can implement later.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Callable, Collection, Iterable, Mapping, Protocol, Sequence


FORMAT_NAME = "hermes-selective-transfer"
CURRENT_FORMAT_VERSION = 1


class TransferContractError(ValueError):
    """Base class for deterministic contract failures."""


class TransferValidationError(TransferContractError):
    """The package or a section does not satisfy the contract."""


class SelectionError(TransferContractError):
    """The requested section selection cannot be represented by a registry."""


class SecretDataError(TransferContractError):
    """Secret material was found in data that is being exported."""


class MigrationError(TransferContractError):
    """A requested format or section migration is not available."""


class UnknownFutureVersionError(MigrationError):
    """The source or requested target is newer than this contract knows."""


class UnsupportedDowngradeError(MigrationError):
    """Downgrades are rejected unless a future contract explicitly changes this."""


class MissingMigrationError(MigrationError):
    """An explicit migration step is missing."""


class UnsupportedSectionError(MigrationError):
    """No current schema version is registered for a section."""


class SecretMode(str, Enum):
    STRIP = "strip"
    REJECT = "reject"


class ConflictOutcome(str, Enum):
    CREATE = "create"
    UNCHANGED = "unchanged"
    SKIP = "skip"
    CONFLICT = "conflict"
    UNSUPPORTED = "unsupported"
    INVALID = "invalid"


class RestorePhase(str, Enum):
    VALIDATE = "validate"
    STAGE = "stage"
    VERIFY = "verify"
    PREPARE = "prepare"
    COMMIT = "commit"
    COMPLETE = "complete"
    CLEANUP = "cleanup"


class RestoreStatus(str, Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    RECOVERY_REQUIRED = "recovery_required"


_IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9._/-]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SECRET_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)+$")


def _require_string(value: Any, label: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        raise TransferValidationError(f"{label} must be a non-empty string")
    return value


def _require_identifier(value: Any, label: str) -> str:
    value = _require_string(value, label)
    if not _IDENTIFIER.fullmatch(value):
        raise TransferValidationError(f"{label} has an invalid identifier")
    return value


def _require_version(value: Any, label: str) -> int:
    if type(value) is not int or value < 1:
        raise TransferValidationError(f"{label} must be a positive integer")
    return value


def _require_nonnegative_int(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise TransferValidationError(f"{label} must be a non-negative integer")
    return value


def _validate_json(value: Any, path: str = "$") -> None:
    """Reject values that json.dumps would silently coerce or emit non-standardly."""
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise TransferValidationError(f"{path} contains a non-finite number")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_json(item, f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TransferValidationError(f"{path} contains a non-string object key")
            _validate_json(item, f"{path}.{key}")
        return
    raise TransferValidationError(f"{path} contains a non-JSON value")


def canonical_json_bytes(value: Any) -> bytes:
    """Return the one JSON encoding used for all hashes and deterministic fixtures."""
    _validate_json(value)
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise TransferValidationError(f"cannot encode canonical JSON: {exc}") from exc


def sha256_hex(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _string_tuple(values: Iterable[str], label: str, *, sort: bool = True) -> tuple[str, ...]:
    result = []
    for value in values:
        _require_string(value, label)
        result.append(value)
    if len(set(result)) != len(result):
        raise TransferValidationError(f"{label} contains duplicates")
    return tuple(sorted(result) if sort else result)


def _identifier_tuple(values: Iterable[str], label: str, *, sort: bool = True) -> tuple[str, ...]:
    result = []
    for value in values:
        result.append(_require_identifier(value, label))
    if len(set(result)) != len(result):
        raise TransferValidationError(f"{label} contains duplicates")
    return tuple(sorted(result) if sort else result)


def _copy_json(value: Any) -> Any:
    _validate_json(value)
    return copy.deepcopy(value)


@dataclass(frozen=True)
class ProducerIdentity:
    product: str
    version: str
    build: str

    def __post_init__(self) -> None:
        _require_string(self.product, "producer.product")
        _require_string(self.version, "producer.version")
        _require_string(self.build, "producer.build")

    def to_dict(self) -> dict[str, str]:
        return {"build": self.build, "product": self.product, "version": self.version}

    @classmethod
    def from_dict(cls, value: Any) -> "ProducerIdentity":
        if not isinstance(value, dict) or set(value) != {"build", "product", "version"}:
            raise TransferValidationError("producer identity fields are invalid")
        return cls(value["product"], value["version"], value["build"])


@dataclass(frozen=True)
class RuntimeIdentity:
    runtime_id: str
    version: str
    platform: str

    def __post_init__(self) -> None:
        _require_string(self.runtime_id, "runtime.runtime_id")
        _require_string(self.version, "runtime.version")
        _require_string(self.platform, "runtime.platform")

    def to_dict(self) -> dict[str, str]:
        return {
            "platform": self.platform,
            "runtime_id": self.runtime_id,
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, value: Any) -> "RuntimeIdentity":
        if not isinstance(value, dict) or set(value) != {"platform", "runtime_id", "version"}:
            raise TransferValidationError("runtime identity fields are invalid")
        return cls(value["runtime_id"], value["version"], value["platform"])


@dataclass(frozen=True)
class SectionDefinition:
    section_id: str
    schema_version: int
    dependencies: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    description: str = ""

    def __post_init__(self) -> None:
        _require_identifier(self.section_id, "section_id")
        _require_version(self.schema_version, f"{self.section_id}.schema_version")
        object.__setattr__(
            self,
            "dependencies",
            _identifier_tuple(self.dependencies, f"{self.section_id}.dependencies"),
        )
        object.__setattr__(
            self,
            "capabilities",
            _string_tuple(self.capabilities, f"{self.section_id}.capabilities"),
        )
        if not isinstance(self.description, str):
            raise TransferValidationError(f"{self.section_id}.description must be a string")


@dataclass(frozen=True)
class SelectionPlan:
    requested: tuple[str, ...]
    selected: tuple[str, ...]
    dependency_closure: tuple[str, ...]
    unsupported: tuple[str, ...] = ()

    @property
    def supported(self) -> bool:
        return not self.unsupported

    def require_supported(self) -> "SelectionPlan":
        if self.unsupported:
            raise SelectionError(f"unsupported section selection: {', '.join(self.unsupported)}")
        return self


class SectionRegistry:
    """Registry and deterministic dependency planner for transfer sections."""

    def __init__(self, definitions: Iterable[SectionDefinition] = ()) -> None:
        self._definitions: dict[str, SectionDefinition] = {}
        for definition in definitions:
            self.register(definition)

    def register(self, definition: SectionDefinition) -> None:
        if definition.section_id in self._definitions:
            raise SelectionError(f"duplicate section: {definition.section_id}")
        self._definitions[definition.section_id] = definition

    def get(self, section_id: str) -> SectionDefinition | None:
        return self._definitions.get(section_id)

    def __contains__(self, section_id: object) -> bool:
        return section_id in self._definitions

    @property
    def definitions(self) -> tuple[SectionDefinition, ...]:
        return tuple(self._definitions[key] for key in sorted(self._definitions))

    def plan(self, requested: Iterable[str]) -> SelectionPlan:
        requested_values = list(requested)
        for section_id in requested_values:
            _require_identifier(section_id, "requested section")
        if len(set(requested_values)) != len(requested_values):
            raise SelectionError("requested sections contain duplicates")
        requested_tuple = tuple(sorted(requested_values))
        state: dict[str, int] = {}
        selected: list[str] = []
        unsupported: set[str] = set()

        def visit(section_id: str, stack: tuple[str, ...]) -> bool:
            if section_id in state:
                if state[section_id] == 1:
                    cycle = stack[stack.index(section_id) :] if section_id in stack else stack
                    unsupported.update(cycle)
                    return False
                return state[section_id] == 2
            definition = self._definitions.get(section_id)
            if definition is None:
                unsupported.add(section_id)
                state[section_id] = 3
                return False
            state[section_id] = 1
            ok = True
            next_stack = stack + (section_id,)
            for dependency in definition.dependencies:
                if not visit(dependency, next_stack):
                    ok = False
            state[section_id] = 2 if ok else 3
            if ok:
                selected.append(section_id)
            else:
                unsupported.add(section_id)
            return ok

        for section_id in requested_tuple:
            visit(section_id, ())
        selected_tuple = tuple(selected)
        closure = tuple(section_id for section_id in selected_tuple if section_id not in requested_tuple)
        return SelectionPlan(
            requested=requested_tuple,
            selected=selected_tuple,
            dependency_closure=closure,
            unsupported=tuple(sorted(unsupported)),
        )


# Stable IDs are part of the public format.  Dependencies are intentionally
# explicit so selecting a leaf never relies on adapter-specific ordering.
DEFAULT_SECTION_REGISTRY = SectionRegistry(
    (
        SectionDefinition("profiles", 1, capabilities=("profiles",)),
        SectionDefinition(
            "provider_model_settings",
            1,
            dependencies=("profiles",),
            capabilities=("provider-model-settings", "secret-references"),
        ),
        SectionDefinition("sessions", 1, dependencies=("profiles",), capabilities=("sessions",)),
        SectionDefinition("drafts", 1, dependencies=("profiles",), capabilities=("drafts",)),
        SectionDefinition("memory", 1, dependencies=("profiles",), capabilities=("memory",)),
        SectionDefinition(
            "user_project_config",
            1,
            dependencies=("profiles",),
            capabilities=("user-project-config",),
        ),
        SectionDefinition(
            "skills_plugins_mcp",
            1,
            dependencies=("profiles",),
            capabilities=("skills", "plugins", "mcp-metadata"),
        ),
        SectionDefinition(
            "workspace_metadata",
            1,
            dependencies=("user_project_config",),
            capabilities=("workspace-metadata",),
        ),
        SectionDefinition(
            "attachment_references",
            1,
            dependencies=("workspace_metadata",),
            capabilities=("attachment-references",),
        ),
    )
)


_SECRET_KEY_NAMES = {
    "access_token",
    "api_key",
    "apikey",
    "api_keys",
    "auth",
    "auth_header",
    "auth_headers",
    "authorization",
    "authorization_header",
    "authorization_headers",
    "client_secret",
    "cookie",
    "cookies",
    "credential",
    "credentials",
    "encrypted_secret",
    "keystore",
    "keystore_value",
    "password",
    "passwd",
    "private_key",
    "private_signing_key",
    "refresh_token",
    "secret",
    "signing_key",
    "token",
    "tokens",
    "passwords",
    "secrets",
    "credentials",
    "private_keys",
    "signing_keys",
    "keystores",
}
_SECRET_KEY_SUFFIXES = (
    "_access_token",
    "_access_tokens",
    "_api_key",
    "_auth_header",
    "_authorization",
    "_client_secret",
    "_cookie",
    "_credentials",
    "_client_secrets",
    "_keystore",
    "_keystores",
    "_password",
    "_passwords",
    "_private_key",
    "_private_keys",
    "_refresh_token",
    "_refresh_tokens",
    "_secret",
    "_secrets",
    "_signing_key",
    "_signing_keys",
    "_token",
    "_tokens",
)
_SECRET_PATH = re.compile(
    r"(?:^|[\\/])(?:[^\\/]*\.env(?:\.[^\\/]*)?|[^\\/]+\.(?:jks|keystore))$",
    re.I,
)
_SENSITIVE_TEXT = re.compile(
    r"(?:[\"']?(?:auth[_-]?header|authorization[_-]?header|authorization)[\"']?\s*[:=]\s*[\"']?\S+|"
    r"[\"']?cookie[\"']?\s*:\s*[\"']?\S+|"
    r"[\"']?(?:api[_-]?keys?|access[_-]?tokens?|refresh[_-]?tokens?|tokens?|passwords?|passwd|secrets?|client[_-]?secrets?|credentials?|private[_-]?keys?|signing[_-]?keys?|keystores?)[\"']?\s*[:=]\s*[\"']?\S+)",
    re.I,
)
_COMPACT_SECRET_KEY = re.compile(
    r"(?:apikeys?|accesstokens?|refreshtokens?|authheaders?|authorizationheaders?|"
    r"authorizationvalues?|clientsecrets?|privatekeys?|signingkeys?)",
    re.I,
)
_SENSITIVE_SCALAR = re.compile(
    r"(?i)(?:\b(?:sk|rk|pk)-[A-Za-z0-9][A-Za-z0-9_-]{2,}\b|"
    r"\b(?:gh[pousr])_[A-Za-z0-9_-]{8,}\b|"
    r"\b(?:xox[baprs])-[A-Za-z0-9-]{8,}\b|"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}\b)"
)
_DROP = object()


def _normalized_key(key: str) -> str:
    separated = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key)
    separated = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", separated)
    return re.sub(r"[^a-z0-9]+", "_", separated.lower()).strip("_")


def _is_secret_key(key: str) -> bool:
    normalized = _normalized_key(key)
    parts = normalized.split("_")
    sensitive_parts = {
        "authorization", "auth", "cookie", "credential",
        "credentials", "keystore", "keystores", "password", "passwords", "passwd",
        "secret", "secrets", "token", "tokens",
    }
    sensitive_pairs = {
        ("api", "key"), ("api", "keys"), ("access", "token"), ("access", "tokens"),
        ("refresh", "token"), ("refresh", "tokens"), ("auth", "header"), ("auth", "headers"),
        ("authorization", "header"), ("authorization", "headers"),
        ("authorization", "value"), ("authorization", "values"),
        ("client", "secret"), ("client", "secrets"),
        ("private", "key"), ("private", "keys"), ("signing", "key"), ("signing", "keys"),
    }
    return (
        normalized in _SECRET_KEY_NAMES
        or normalized.endswith(_SECRET_KEY_SUFFIXES)
        or _COMPACT_SECRET_KEY.search(normalized.replace("_", "")) is not None
        or any(part in sensitive_parts for part in parts if part not in {"id", "name"})
        or any(pair in zip(parts, parts[1:]) for pair in sensitive_pairs)
    )


def _is_secret_path(value: str) -> bool:
    return bool(_SECRET_PATH.search(value))


def _redacted_path_exposes_secret(path: str) -> bool:
    if _SENSITIVE_TEXT.search(path) or _SENSITIVE_SCALAR.search(path):
        return True
    return any(
        segment and (_is_secret_key(segment) or _is_secret_path(segment))
        for segment in re.split(r"[.\[\]/]+", path)
    )


def _valid_secret_ref(value: Any) -> bool:
    if not isinstance(value, str) or not _SECRET_REF.fullmatch(value):
        return False
    if _SENSITIVE_SCALAR.search(value):
        return False
    return not any(_is_secret_key(segment) for segment in value.split("/"))


def _secret_ref_from(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    references = [
        raw
        for key, raw in value.items()
        if isinstance(key, str)
        and _normalized_key(key) in {"secret_ref", "secret_reference"}
        and _valid_secret_ref(raw)
    ]
    if len(set(references)) > 1:
        raise TransferValidationError("conflicting secret references")
    return references[0] if references else None


class _DuplicateJsonKeyError(ValueError):
    pass


def _json_object_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKeyError(key)
        result[key] = value
    return result


def _reject_surrogates(value: Any, path: str = "$") -> None:
    if isinstance(value, str):
        if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
            raise TransferValidationError(f"{path} contains an unencodable surrogate")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _reject_surrogates(item, f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _reject_surrogates(key, f"{path}.<key>")
            _reject_surrogates(item, f"{path}.{key}")


@dataclass(frozen=True)
class SanitizationResult:
    value: Any
    redacted_paths: tuple[str, ...]


def sanitize_transfer_data(
    value: Any,
    mode: SecretMode | str = SecretMode.STRIP,
) -> SanitizationResult:
    """Strip or reject secret material while retaining only explicit secret refs.

    The default is ``strip``.  A secret-looking mapping such as
    ``{"api_key": {"secret_ref": "profile/openai"}}`` is retained as the
    reference-only mapping; the actual key/token value is never copied.
    """
    try:
        mode = SecretMode(mode)
    except ValueError as exc:
        raise TransferValidationError(f"unknown secret policy: {mode}") from exc
    redacted: list[str] = []

    def redact(path: str, reason: str) -> object:
        if mode is SecretMode.REJECT:
            raise SecretDataError(f"secret material at {path}: {reason}")
        redacted.append(path)
        return _DROP

    def safe_child_path(path: str, key: str) -> str:
        if _SENSITIVE_SCALAR.search(key) or _is_secret_key(key) or _is_secret_path(key):
            return f"{path}.[redacted-key]"
        return f"{path}.{key}"

    def object_keys(current: dict[Any, Any], path: str) -> list[str]:
        if any(not isinstance(key, str) for key in current):
            raise TransferValidationError(f"{path} contains a non-string object key")
        return sorted(current)

    def retain_references(current: Any, path: str) -> Any:
        if isinstance(current, dict):
            keys = object_keys(current, path)
            _secret_ref_from(current)
            for key in keys:
                if _normalized_key(key) in {"secret_ref", "secret_reference"} and not _valid_secret_ref(current[key]):
                    redact(safe_child_path(path, key), "invalid secret reference")
            direct_reference = _secret_ref_from(current)
            if direct_reference is not None:
                for extra_key in keys:
                    if _normalized_key(extra_key) not in {"secret_ref", "secret_reference"}:
                        redact(safe_child_path(path, extra_key), "secret material beside reference")
                return {"secret_ref": direct_reference}
            result: dict[str, Any] = {}
            for key in keys:
                child = retain_references(current[key], safe_child_path(path, key))
                if child is not _DROP:
                    result[key] = child
            return result if result else _DROP
        if isinstance(current, list):
            result = []
            for index, item in enumerate(current):
                child = retain_references(item, f"{path}[{index}]")
                if child is not _DROP:
                    result.append(child)
            return result if result else _DROP
        if isinstance(current, str):
            try:
                decoded = json.loads(
                    current,
                    object_pairs_hook=_json_object_no_duplicates,
                )
            except _DuplicateJsonKeyError as exc:
                raise TransferValidationError("duplicate JSON object key") from exc
            except (TypeError, json.JSONDecodeError):
                decoded = None
            if isinstance(decoded, (dict, list)):
                return retain_references(decoded, path)
        return redact(path, "secret material without an explicit reference")

    def visit(current: Any, path: str, *, key_context: str | None = None) -> Any:
        if current is None or isinstance(current, (bool, int)):
            return current
        if isinstance(current, float):
            if not math.isfinite(current):
                raise TransferValidationError(f"{path} contains a non-finite number")
            return current
        if isinstance(current, str):
            if _is_secret_path(current):
                return redact(path, "secret file path")
            try:
                decoded = json.loads(
                    current,
                    object_pairs_hook=_json_object_no_duplicates,
                )
            except _DuplicateJsonKeyError as exc:
                raise TransferValidationError("duplicate JSON object key") from exc
            except (TypeError, json.JSONDecodeError):
                decoded = None
            if isinstance(decoded, (dict, list)):
                sanitized = visit(decoded, path)
                if sanitized != decoded:
                    if sanitized is not _DROP:
                        return json.dumps(
                            _copy_json(sanitized),
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    return redact(path, "serialized JSON secret material")
                return current
            if isinstance(decoded, str) and (
                _is_secret_path(decoded)
                or _SENSITIVE_TEXT.search(decoded)
                or _SENSITIVE_SCALAR.search(decoded)
            ):
                return redact(path, "credential or authorization text")
            if _SENSITIVE_TEXT.search(current) or _SENSITIVE_SCALAR.search(current):
                return redact(path, "credential or authorization text")
            return current
        if isinstance(current, list):
            result = []
            for index, item in enumerate(current):
                child = visit(item, f"{path}[{index}]")
                if child is not _DROP:
                    result.append(child)
            return result
        if isinstance(current, dict):
            keys = object_keys(current, path)
            _secret_ref_from(current)
            result: dict[str, Any] = {}
            for key in keys:
                child_path = safe_child_path(path, key)
                normalized = _normalized_key(key)
                raw = current[key]
                if _SENSITIVE_SCALAR.search(key):
                    child = redact(child_path, "credential-shaped object key")
                elif normalized in {"secret_ref", "secret_reference"}:
                    if not _valid_secret_ref(raw):
                        child = redact(child_path, "invalid secret reference")
                    else:
                        child = raw
                elif _is_secret_key(key) or _is_secret_path(key):
                    reference_only = retain_references(raw, child_path)
                    if reference_only is not _DROP:
                        child = reference_only
                    else:
                        child = redact(child_path, "secret key or value")
                else:
                    child = visit(raw, child_path, key_context=key)
                if child is not _DROP:
                    result[key] = child
            return result
        raise TransferValidationError(f"{path} contains a non-JSON value")

    sanitized = visit(value, "$")
    if sanitized is _DROP:
        sanitized = None
    return SanitizationResult(_copy_json(sanitized), tuple(sorted(set(redacted))))


@dataclass(frozen=True)
class SecretPolicyMetadata:
    mode: SecretMode
    encrypted: bool
    redacted_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.mode, SecretMode):
            object.__setattr__(self, "mode", SecretMode(self.mode))
        if self.encrypted is not False:
            raise TransferValidationError("encrypted secret export is not supported")
        object.__setattr__(
            self,
            "redacted_paths",
            _string_tuple(self.redacted_paths, "secret_policy.redacted_paths"),
        )
        if any(_redacted_path_exposes_secret(path) for path in self.redacted_paths):
            raise TransferValidationError("secret_policy.redacted_paths must not expose secret material")

    def to_dict(self) -> dict[str, Any]:
        return {
            "encrypted": False,
            "mode": self.mode.value,
            "redacted_paths": list(self.redacted_paths),
        }

    @classmethod
    def from_dict(cls, value: Any) -> "SecretPolicyMetadata":
        if not isinstance(value, dict) or set(value) != {"encrypted", "mode", "redacted_paths"}:
            raise TransferValidationError("secret policy fields are invalid")
        if type(value["encrypted"]) is not bool:
            raise TransferValidationError("secret_policy.encrypted must be boolean")
        if not isinstance(value["redacted_paths"], list):
            raise TransferValidationError("secret_policy.redacted_paths must be an array")
        try:
            mode = SecretMode(value["mode"])
        except ValueError as exc:
            raise TransferValidationError("secret_policy.mode is invalid") from exc
        return cls(mode, value["encrypted"], tuple(value["redacted_paths"]))


@dataclass(frozen=True)
class SectionMetadata:
    section_id: str
    schema_version: int
    dependencies: tuple[str, ...]
    size: int
    sha256: str

    def __post_init__(self) -> None:
        _require_identifier(self.section_id, "section metadata id")
        _require_version(self.schema_version, f"{self.section_id}.schema_version")
        object.__setattr__(
            self,
            "dependencies",
            _identifier_tuple(self.dependencies, f"{self.section_id}.dependencies"),
        )
        _require_nonnegative_int(self.size, f"{self.section_id}.size")
        if not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256):
            raise TransferValidationError(f"{self.section_id}.sha256 must be a lowercase SHA-256")

    def to_dict(self) -> dict[str, Any]:
        return {
            "dependencies": list(self.dependencies),
            "id": self.section_id,
            "schema_version": self.schema_version,
            "sha256": self.sha256,
            "size": self.size,
        }

    @classmethod
    def from_dict(cls, value: Any) -> "SectionMetadata":
        required = {"dependencies", "id", "schema_version", "sha256", "size"}
        if not isinstance(value, dict) or set(value) != required:
            raise TransferValidationError("section metadata fields are invalid")
        if not isinstance(value["dependencies"], list):
            raise TransferValidationError("section metadata dependencies must be an array")
        return cls(
            value["id"],
            value["schema_version"],
            tuple(value["dependencies"]),
            value["size"],
            value["sha256"],
        )


@dataclass(frozen=True, init=False)
class SectionPayload:
    section_id: str
    schema_version: int
    _data: Any

    def __init__(self, section_id: str, schema_version: int, data: Any) -> None:
        _require_identifier(section_id, "section payload id")
        _require_version(schema_version, f"{section_id}.schema_version")
        _validate_json(data, f"section:{section_id}")
        object.__setattr__(self, "section_id", section_id)
        object.__setattr__(self, "schema_version", schema_version)
        object.__setattr__(self, "_data", copy.deepcopy(data))

    @property
    def data(self) -> Any:
        return _copy_json(self._data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "data": _copy_json(self.data),
            "id": self.section_id,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, value: Any) -> "SectionPayload":
        required = {"data", "id", "schema_version"}
        if not isinstance(value, dict) or set(value) != required:
            raise TransferValidationError("section payload fields are invalid")
        return cls(value["id"], value["schema_version"], value["data"])


@dataclass(frozen=True)
class TransferManifest:
    format_version: int
    producer: ProducerIdentity
    runtime: RuntimeIdentity
    capabilities: tuple[str, ...]
    requested_sections: tuple[str, ...]
    selected_sections: tuple[str, ...]
    dependency_closure: tuple[str, ...]
    sections: tuple[SectionMetadata, ...]
    payload_size: int
    payload_sha256: str
    secret_policy: SecretPolicyMetadata
    format_name: str = FORMAT_NAME

    def __post_init__(self) -> None:
        if self.format_name != FORMAT_NAME:
            raise TransferValidationError(f"unsupported format name: {self.format_name}")
        _require_version(self.format_version, "format.version")
        if self.format_version > CURRENT_FORMAT_VERSION:
            raise UnknownFutureVersionError(
                f"unknown future format version: {self.format_version}"
            )
        if not isinstance(self.producer, ProducerIdentity) or not isinstance(self.runtime, RuntimeIdentity):
            raise TransferValidationError("manifest identities are invalid")
        object.__setattr__(self, "capabilities", _string_tuple(self.capabilities, "capabilities"))
        object.__setattr__(
            self,
            "requested_sections",
            _identifier_tuple(self.requested_sections, "requested_sections"),
        )
        object.__setattr__(
            self,
            "selected_sections",
            _identifier_tuple(self.selected_sections, "selected_sections", sort=False),
        )
        object.__setattr__(
            self,
            "dependency_closure",
            _identifier_tuple(self.dependency_closure, "dependency_closure", sort=False),
        )
        if len({item.section_id for item in self.sections}) != len(self.sections):
            raise TransferValidationError("manifest sections contain duplicates")
        if any(not isinstance(item, SectionMetadata) for item in self.sections):
            raise TransferValidationError("manifest sections are invalid")
        object.__setattr__(self, "sections", tuple(self.sections))
        _require_nonnegative_int(self.payload_size, "payload.size")
        if not isinstance(self.payload_sha256, str) or not _SHA256.fullmatch(self.payload_sha256):
            raise TransferValidationError("payload.sha256 must be a lowercase SHA-256")
        if not isinstance(self.secret_policy, SecretPolicyMetadata):
            raise TransferValidationError("secret policy is invalid")
        self.validate()

    def validate(self) -> None:
        selected = set(self.selected_sections)
        requested = set(self.requested_sections)
        if not requested <= selected:
            raise TransferValidationError("requested sections must be selected")
        if set(self.dependency_closure) != selected - requested:
            raise TransferValidationError("dependency closure does not match selection")
        metadata_ids = tuple(item.section_id for item in self.sections)
        if metadata_ids != self.selected_sections:
            raise TransferValidationError("section metadata order does not match selected sections")
        positions = {section_id: index for index, section_id in enumerate(metadata_ids)}
        metadata_by_id = {item.section_id: item for item in self.sections}
        canonical_selected: list[str] = []
        visited: set[str] = set()
        visiting: set[str] = set()

        def visit(section_id: str) -> None:
            if section_id in visited:
                return
            if section_id not in metadata_by_id:
                raise TransferValidationError(f"section metadata is missing for {section_id}")
            if section_id in visiting:
                raise TransferValidationError("section dependencies contain a cycle")
            visiting.add(section_id)
            for dependency in sorted(metadata_by_id[section_id].dependencies):
                visit(dependency)
            visiting.remove(section_id)
            visited.add(section_id)
            canonical_selected.append(section_id)

        for section_id in sorted(requested):
            visit(section_id)
        if tuple(canonical_selected) != self.selected_sections:
            raise TransferValidationError("selected sections are not in deterministic registry order")
        canonical_closure = tuple(section_id for section_id in canonical_selected if section_id not in requested)
        if canonical_closure != self.dependency_closure:
            raise TransferValidationError("dependency closure is not in deterministic registry order")
        for metadata in self.sections:
            if not set(metadata.dependencies) <= selected:
                raise TransferValidationError(
                    f"{metadata.section_id} has a dependency outside selected sections"
                )
            definition = DEFAULT_SECTION_REGISTRY.get(metadata.section_id)
            if definition is not None and tuple(metadata.dependencies) != tuple(definition.dependencies):
                raise TransferValidationError(
                    f"{metadata.section_id} dependencies do not match the section registry"
                )
            if definition is not None and metadata.schema_version > definition.schema_version:
                raise UnknownFutureVersionError(
                    f"unknown future section version for {metadata.section_id}: {metadata.schema_version}"
                )
        reachable = set(requested)
        frontier = list(requested)
        while frontier:
            section_id = frontier.pop()
            for dependency in metadata_by_id[section_id].dependencies:
                if dependency not in reachable:
                    reachable.add(dependency)
                    frontier.append(dependency)
        if reachable != selected:
            raise TransferValidationError("selected sections are not the requested dependency closure")
        for metadata in self.sections:
            if metadata.section_id in metadata.dependencies:
                raise TransferValidationError(f"{metadata.section_id} depends on itself")
            if any(positions[dependency] >= positions[metadata.section_id] for dependency in metadata.dependencies):
                raise TransferValidationError(
                    f"{metadata.section_id} dependencies must precede the section"
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "capabilities": list(self.capabilities),
            "format": {"name": self.format_name, "version": self.format_version},
            "payload": {"sha256": self.payload_sha256, "size": self.payload_size},
            "producer": self.producer.to_dict(),
            "runtime": self.runtime.to_dict(),
            "secret_policy": self.secret_policy.to_dict(),
            "sections": [section.to_dict() for section in self.sections],
            "selection": {
                "dependency_closure": list(self.dependency_closure),
                "requested_sections": list(self.requested_sections),
                "selected_sections": list(self.selected_sections),
            },
        }

    @classmethod
    def from_dict(cls, value: Any) -> "TransferManifest":
        required = {
            "capabilities",
            "format",
            "payload",
            "producer",
            "runtime",
            "secret_policy",
            "sections",
            "selection",
        }
        if not isinstance(value, dict) or set(value) != required:
            raise TransferValidationError("manifest fields are invalid")
        format_value = value["format"]
        if not isinstance(format_value, dict) or set(format_value) != {"name", "version"}:
            raise TransferValidationError("manifest format fields are invalid")
        payload = value["payload"]
        if not isinstance(payload, dict) or set(payload) != {"sha256", "size"}:
            raise TransferValidationError("manifest payload fields are invalid")
        selection = value["selection"]
        selection_required = {"dependency_closure", "requested_sections", "selected_sections"}
        if not isinstance(selection, dict) or set(selection) != selection_required:
            raise TransferValidationError("manifest selection fields are invalid")
        if not isinstance(value["capabilities"], list) or not isinstance(value["sections"], list):
            raise TransferValidationError("manifest arrays are invalid")
        for key in selection_required:
            if not isinstance(selection[key], list):
                raise TransferValidationError(f"selection.{key} must be an array")
        return cls(
            format_version=format_value["version"],
            producer=ProducerIdentity.from_dict(value["producer"]),
            runtime=RuntimeIdentity.from_dict(value["runtime"]),
            capabilities=tuple(value["capabilities"]),
            requested_sections=tuple(selection["requested_sections"]),
            selected_sections=tuple(selection["selected_sections"]),
            dependency_closure=tuple(selection["dependency_closure"]),
            sections=tuple(SectionMetadata.from_dict(item) for item in value["sections"]),
            payload_size=payload["size"],
            payload_sha256=payload["sha256"],
            secret_policy=SecretPolicyMetadata.from_dict(value["secret_policy"]),
            format_name=format_value["name"],
        )


def _payload_bytes(sections: Sequence[SectionPayload]) -> bytes:
    return canonical_json_bytes([section.to_dict() for section in sections])


def _metadata_for(section: SectionPayload, dependencies: Iterable[str]) -> SectionMetadata:
    data_bytes = canonical_json_bytes(section.data)
    return SectionMetadata(
        section_id=section.section_id,
        schema_version=section.schema_version,
        dependencies=tuple(dependencies),
        size=len(data_bytes),
        sha256=sha256_hex(data_bytes),
    )


@dataclass(frozen=True)
class TransferPackage:
    manifest: TransferManifest
    sections: tuple[SectionPayload, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.manifest, TransferManifest):
            raise TransferValidationError("package manifest is invalid")
        object.__setattr__(self, "manifest", TransferManifest.from_dict(self.manifest.to_dict()))
        object.__setattr__(self, "sections", tuple(self.sections))
        if any(not isinstance(section, SectionPayload) for section in self.sections):
            raise TransferValidationError("package sections are invalid")
        self.validate()

    @classmethod
    def build(
        cls,
        *,
        registry: SectionRegistry,
        requested_sections: Iterable[str],
        section_data: Mapping[str, Any],
        producer: ProducerIdentity,
        runtime: RuntimeIdentity,
        capabilities: Iterable[str] = (),
        secret_mode: SecretMode | str = SecretMode.STRIP,
    ) -> "TransferPackage":
        plan = registry.plan(requested_sections).require_supported()
        if not isinstance(section_data, Mapping):
            raise SelectionError("section_data must be a mapping")
        if any(not isinstance(key, str) for key in section_data):
            raise TransferValidationError("section_data keys must be strings")
        extra = set(section_data) - set(plan.selected)
        if extra:
            raise SelectionError(f"section_data contains unselected sections: {', '.join(sorted(extra))}")
        payloads: list[SectionPayload] = []
        redacted_paths: list[str] = []
        for section_id in plan.selected:
            if section_id not in section_data:
                raise SelectionError(f"missing data for selected section: {section_id}")
            definition = registry.get(section_id)
            if definition is None:  # The planner already checks this; keep the invariant explicit.
                raise SelectionError(f"missing section definition: {section_id}")
            sanitized = sanitize_transfer_data(section_data[section_id], secret_mode)
            payloads.append(
                SectionPayload(
                    section_id,
                    definition.schema_version,
                    sanitized.value,
                )
            )
            redacted_paths.extend(
                f"$.sections.{section_id}{path[1:]}" for path in sanitized.redacted_paths
            )
        payload = _payload_bytes(payloads)
        metadata_items: list[SectionMetadata] = []
        for section in payloads:
            definition = registry.get(section.section_id)
            if definition is None:
                raise SelectionError(f"missing section definition: {section.section_id}")
            metadata_items.append(_metadata_for(section, definition.dependencies))
        metadata = tuple(metadata_items)
        policy = SecretPolicyMetadata(SecretMode(secret_mode), False, tuple(sorted(set(redacted_paths))))
        manifest = TransferManifest(
            format_version=CURRENT_FORMAT_VERSION,
            producer=producer,
            runtime=runtime,
            capabilities=tuple(capabilities),
            requested_sections=plan.requested,
            selected_sections=plan.selected,
            dependency_closure=plan.dependency_closure,
            sections=metadata,
            payload_size=len(payload),
            payload_sha256=sha256_hex(payload),
            secret_policy=policy,
        )
        return cls(manifest, tuple(payloads))

    def validate(self) -> None:
        self.manifest.validate()
        if tuple(section.section_id for section in self.sections) != self.manifest.selected_sections:
            raise TransferValidationError("package section order does not match manifest")
        metadata_by_id = {metadata.section_id: metadata for metadata in self.manifest.sections}
        for section in self.sections:
            metadata = metadata_by_id[section.section_id]
            definition = DEFAULT_SECTION_REGISTRY.get(section.section_id)
            if definition is not None and section.schema_version > definition.schema_version:
                raise UnknownFutureVersionError(
                    f"unknown future section version for {section.section_id}: {section.schema_version}"
                )
            if section.schema_version != metadata.schema_version:
                raise TransferValidationError(f"schema version mismatch for {section.section_id}")
            data_bytes = canonical_json_bytes(section.data)
            if len(data_bytes) != metadata.size or sha256_hex(data_bytes) != metadata.sha256:
                raise TransferValidationError(f"section hash or size mismatch for {section.section_id}")
            # A package loaded from disk must obey the same secret boundary as one
            # built by this module.  Secret refs are allowed; secret values are not.
            sanitize_transfer_data(section.data, SecretMode.REJECT)
        payload = _payload_bytes(self.sections)
        if len(payload) != self.manifest.payload_size or sha256_hex(payload) != self.manifest.payload_sha256:
            raise TransferValidationError("payload hash or size mismatch")

    def to_dict(self) -> dict[str, Any]:
        return {"manifest": self.manifest.to_dict(), "sections": [section.to_dict() for section in self.sections]}

    def to_json(self) -> bytes:
        return canonical_json_bytes(self.to_dict())

    @classmethod
    def from_dict(cls, value: Any) -> "TransferPackage":
        if not isinstance(value, dict) or set(value) != {"manifest", "sections"}:
            raise TransferValidationError("package fields are invalid")
        if not isinstance(value["sections"], list):
            raise TransferValidationError("package sections must be an array")
        return cls(
            TransferManifest.from_dict(value["manifest"]),
            tuple(SectionPayload.from_dict(item) for item in value["sections"]),
        )

    @classmethod
    def from_json(cls, value: bytes | str) -> "TransferPackage":
        if isinstance(value, bytes):
            try:
                value = value.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise TransferValidationError(f"invalid package UTF-8: {exc}") from exc
        elif not isinstance(value, str):
            raise TransferValidationError("package JSON must be UTF-8 bytes or text")
        try:
            decoded = json.loads(
                value,
                object_pairs_hook=_json_object_no_duplicates,
            )
        except _DuplicateJsonKeyError as exc:
            raise TransferValidationError("duplicate package JSON object key") from exc
        except (TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TransferValidationError(f"invalid package JSON: {exc}") from exc
        _reject_surrogates(decoded)
        return cls.from_dict(decoded)


def _record_map(value: Any, label: str) -> dict[str, Any]:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key in value:
            if not isinstance(key, str) or not key:
                raise TransferValidationError(f"{label} has an invalid record id")
            if key in result:
                raise TransferValidationError(f"{label} has duplicate record id: {key}")
            _validate_json(value[key], f"{label}.{key}")
            result[key] = value[key]
        return {key: result[key] for key in sorted(result)}
    if isinstance(value, list):
        result = {}
        for index, item in enumerate(value):
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                raise TransferValidationError(f"{label}[{index}] requires a string id")
            key = item["id"]
            if key in result:
                raise TransferValidationError(f"{label} has duplicate record id: {key}")
            _validate_json(item, f"{label}[{index}]")
            result[key] = item
        return {key: result[key] for key in sorted(result)}
    raise TransferValidationError(f"{label} must be an object map or an array of id records")


@dataclass(frozen=True)
class ConflictItem:
    section_id: str
    record_id: str | None
    outcome: ConflictOutcome
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "reason": self.reason,
            "record_id": self.record_id,
            "section_id": self.section_id,
        }


@dataclass(frozen=True)
class ConflictPreview:
    items: tuple[ConflictItem, ...]
    read_only: bool = True

    def __post_init__(self) -> None:
        if self.read_only is not True:
            raise TransferValidationError("conflict preview must be read-only")
        object.__setattr__(self, "items", tuple(self.items))

    @property
    def blocking(self) -> bool:
        return any(
            item.outcome in {ConflictOutcome.CONFLICT, ConflictOutcome.UNSUPPORTED, ConflictOutcome.INVALID}
            for item in self.items
        )

    def counts(self) -> dict[str, int]:
        result = {outcome.value: 0 for outcome in ConflictOutcome}
        for item in self.items:
            result[item.outcome.value] += 1
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "blocking": self.blocking,
            "counts": self.counts(),
            "items": [item.to_dict() for item in self.items],
            "read_only": True,
        }


def preview_conflicts(
    package: TransferPackage,
    existing_sections: Mapping[str, Any],
    *,
    registry: SectionRegistry = DEFAULT_SECTION_REGISTRY,
    supported_sections: Iterable[str] | None = None,
    skip_sections: Iterable[str] = (),
) -> ConflictPreview:
    """Compare package records without writing or mutating either input."""
    try:
        package.validate()
    except TransferContractError as exc:
        return ConflictPreview((ConflictItem("__package__", None, ConflictOutcome.INVALID, str(exc)),))

    def selector_set(values: Iterable[str], label: str) -> set[str]:
        if isinstance(values, (str, bytes)):
            raise TransferValidationError(f"{label} must be an iterable of section identifiers")
        try:
            values_list = list(values)
        except TypeError as exc:
            raise TransferValidationError(f"{label} must be an iterable of section identifiers") from exc
        for section_id in values_list:
            _require_identifier(section_id, label)
        return set(values_list)

    supported = (
        {definition.section_id for definition in registry.definitions}
        if supported_sections is None
        else selector_set(supported_sections, "supported section")
    )
    registry_ids = {definition.section_id for definition in registry.definitions}
    if not supported <= registry_ids:
        unknown_supported = ", ".join(sorted(supported - registry_ids))
        raise TransferValidationError(f"supported sections are not registered: {unknown_supported}")
    skipped = selector_set(skip_sections, "skipped section")
    items: list[ConflictItem] = []
    package_section_ids = {section.section_id for section in package.sections}
    for section_id in sorted(skipped - package_section_ids):
        items.append(
            ConflictItem(
                "__selection__",
                section_id,
                ConflictOutcome.INVALID,
                "skipped section is not present in the package",
            )
        )
    for section in package.sections:
        section_id = section.section_id
        if section_id in skipped:
            items.append(ConflictItem(section_id, None, ConflictOutcome.SKIP, "explicitly skipped"))
            continue
        definition = registry.get(section_id)
        if section_id not in supported or definition is None:
            items.append(ConflictItem(section_id, None, ConflictOutcome.UNSUPPORTED, "section is not supported"))
            continue
        if section.schema_version != definition.schema_version:
            items.append(
                ConflictItem(
                    section_id,
                    None,
                    ConflictOutcome.UNSUPPORTED,
                    f"schema version {section.schema_version} is not supported; current is {definition.schema_version}",
                )
            )
            continue
        try:
            incoming = _record_map(section.data, f"section:{section_id}")
            existing_value = existing_sections.get(section_id, {})
            existing = _record_map(existing_value, f"existing:{section_id}")
        except TransferContractError as exc:
            items.append(ConflictItem(section_id, None, ConflictOutcome.INVALID, str(exc)))
            continue
        for record_id in sorted(incoming):
            if record_id not in existing:
                items.append(ConflictItem(section_id, record_id, ConflictOutcome.CREATE, "record is absent"))
            elif canonical_json_bytes(existing[record_id]) == canonical_json_bytes(incoming[record_id]):
                items.append(ConflictItem(section_id, record_id, ConflictOutcome.UNCHANGED, "record is identical"))
            else:
                items.append(
                    ConflictItem(
                        section_id,
                        record_id,
                        ConflictOutcome.CONFLICT,
                        "record differs; replace is never implicit",
                    )
                )
    return ConflictPreview(tuple(items))


MigrationFunction = Callable[[Any], Any]


class MigrationRegistry:
    """Explicit, forward-only migration registry for format and section schemas."""

    def __init__(
        self,
        *,
        current_format_version: int = CURRENT_FORMAT_VERSION,
        current_section_versions: Mapping[str, int] | None = None,
        section_registry: SectionRegistry = DEFAULT_SECTION_REGISTRY,
    ) -> None:
        self.current_format_version = _require_version(current_format_version, "current format version")
        if not isinstance(section_registry, SectionRegistry):
            raise TransferValidationError("section registry is invalid")
        self.section_registry = section_registry
        self.current_section_versions = {
            _require_identifier(section_id, "section id"): _require_version(version, f"{section_id} version")
            for section_id, version in dict(current_section_versions or {}).items()
        }
        self._format_migrations: dict[tuple[int, int], MigrationFunction] = {}
        self._section_migrations: dict[tuple[str, int, int], MigrationFunction] = {}

    def register_format(self, from_version: int, to_version: int, function: MigrationFunction) -> None:
        self._register(from_version, to_version, function, self._format_migrations, "format")

    def register_section(
        self,
        section_id: str,
        from_version: int,
        to_version: int,
        function: MigrationFunction,
    ) -> None:
        _require_identifier(section_id, "section id")
        key = (section_id, from_version, to_version)
        self._register(from_version, to_version, function, self._section_migrations, f"section {section_id}", key=key)

    @staticmethod
    def _register(
        from_version: int,
        to_version: int,
        function: MigrationFunction,
        target: dict[Any, MigrationFunction],
        label: str,
        *,
        key: Any = None,
    ) -> None:
        _require_version(from_version, f"{label} from_version")
        _require_version(to_version, f"{label} to_version")
        if from_version >= to_version:
            raise MigrationError(f"{label} migrations must move forward")
        if to_version != from_version + 1:
            raise MigrationError(f"{label} migrations must be adjacent")
        if not callable(function):
            raise MigrationError(f"{label} migration must be callable")
        actual_key = (from_version, to_version) if key is None else key
        if actual_key in target:
            raise MigrationError(f"duplicate migration: {actual_key}")
        target[actual_key] = function

    def _migrate(
        self,
        value: Any,
        source: int,
        target: int,
        current: int,
        migrations: Mapping[Any, MigrationFunction],
        label: str,
        key_prefix: Any = None,
    ) -> Any:
        _require_version(source, f"{label} source version")
        _require_version(target, f"{label} target version")
        if source > target:
            raise UnsupportedDowngradeError(f"unsupported downgrade for {label}: {source} -> {target}")
        if source > current or target > current:
            raise UnknownFutureVersionError(f"unknown future version for {label}: {source} -> {target}")
        result = _copy_json(value)
        for version in range(source, target):
            key = (version, version + 1) if key_prefix is None else (key_prefix, version, version + 1)
            function = migrations.get(key)
            if function is None:
                raise MissingMigrationError(f"missing migration for {label}: {version} -> {version + 1}")
            result = function(_copy_json(result))
            _validate_json(result, f"migrated:{label}")
        return _copy_json(result)

    def migrate_format(self, value: Any, source: int, target: int | None = None) -> Any:
        target = self.current_format_version if target is None else target
        return self._migrate(
            value,
            source,
            target,
            self.current_format_version,
            self._format_migrations,
            "format",
        )

    def migrate_section(self, section_id: str, value: Any, source: int, target: int | None = None) -> Any:
        _require_identifier(section_id, "section id")
        if section_id not in self.current_section_versions:
            raise UnsupportedSectionError(f"no current schema registered for {section_id}")
        target = self.current_section_versions[section_id] if target is None else target
        return self._migrate(
            value,
            source,
            target,
            self.current_section_versions[section_id],
            self._section_migrations,
            f"section {section_id}",
            section_id,
        )

    def migrate_package(
        self,
        package: TransferPackage,
        *,
        target_format_version: int | None = None,
        target_section_versions: Mapping[str, int] | None = None,
    ) -> TransferPackage:
        package.validate()
        target_format = self.current_format_version if target_format_version is None else target_format_version
        _require_version(target_format, "target format version")
        if target_format > CURRENT_FORMAT_VERSION:
            raise UnknownFutureVersionError(
                f"cannot materialize future format version: {target_format}"
            )
        migrated_manifest = self.migrate_format(
            package.manifest.to_dict(), package.manifest.format_version, target_format
        )
        migrated_manifest["format"]["version"] = target_format
        requested_targets = dict(target_section_versions or {})
        for section_id, target_version in requested_targets.items():
            _require_identifier(section_id, "target section id")
            if section_id not in self.current_section_versions:
                raise UnsupportedSectionError(f"no current schema registered for {section_id}")
            _require_version(target_version, f"target {section_id} version")
            definition = DEFAULT_SECTION_REGISTRY.get(section_id)
            if definition is not None and target_version > definition.schema_version:
                raise UnknownFutureVersionError(
                    f"cannot materialize future section version for {section_id}: {target_version}"
                )
        payloads: list[SectionPayload] = []
        for section in package.sections:
            if section.section_id not in self.current_section_versions:
                raise UnsupportedSectionError(f"no current schema registered for {section.section_id}")
            target_version = requested_targets.get(section.section_id, self.current_section_versions[section.section_id])
            data = self.migrate_section(section.section_id, section.data, section.schema_version, target_version)
            payloads.append(SectionPayload(section.section_id, target_version, data))
        try:
            manifest = TransferManifest.from_dict(migrated_manifest)
        except TransferContractError as exc:
            raise MigrationError(f"format migration produced an invalid manifest: {exc}") from exc
        payload_ids = tuple(section.section_id for section in payloads)
        try:
            plan = self.section_registry.plan(manifest.requested_sections).require_supported()
        except TransferContractError as exc:
            raise MigrationError(f"format migration produced an unsupported selection: {exc}") from exc
        if plan.selected != tuple(manifest.selected_sections) or plan.dependency_closure != tuple(manifest.dependency_closure):
            raise MigrationError("format migration produced non-canonical selection metadata")
        if plan.selected != payload_ids:
            raise MigrationError("format migration selection does not match payload sections")
        if set(manifest.selected_sections) != set(payload_ids):
            raise MigrationError("format migration changed section selection without migrating payloads")
        metadata_by_id = {item.section_id: item for item in manifest.sections}
        if set(metadata_by_id) != set(payload_ids):
            raise MigrationError("format migration metadata does not match payload sections")
        metadata = tuple(
            _metadata_for(
                section,
                metadata_by_id[section.section_id].dependencies,
            )
            for section in payloads
        )
        payload = _payload_bytes(payloads)
        manifest = replace(
            manifest,
            selected_sections=payload_ids,
            dependency_closure=tuple(
                section_id for section_id in payload_ids if section_id not in manifest.requested_sections
            ),
            sections=metadata,
            payload_size=len(payload),
            payload_sha256=sha256_hex(payload),
        )
        return TransferPackage(manifest, tuple(payloads))


@dataclass(frozen=True)
class FailureInjector:
    failures: frozenset[str] = frozenset()

    def __init__(self, failures: Iterable[str] = ()) -> None:
        object.__setattr__(self, "failures", frozenset(str(item) for item in failures))

    def check(self, phase: RestorePhase | str, section_id: str | None = None) -> None:
        phase_value = phase.value if isinstance(phase, RestorePhase) else phase
        if phase_value in self.failures or (section_id is not None and f"{phase_value}:{section_id}" in self.failures):
            raise RuntimeError(f"injected failure at {phase_value}{':' + section_id if section_id else ''}")


class SectionStore(Protocol):
    def snapshot(self) -> Any: ...

    def stage(
        self,
        transaction_id: str,
        data: Any,
        *,
        preserve_record_ids: Collection[str] = (),
    ) -> None: ...

    def verify(self, transaction_id: str) -> None: ...

    def prepare(self, transaction_id: str) -> None: ...

    def commit(self, transaction_id: str) -> None: ...

    def complete(self, transaction_id: str) -> None: ...

    def cleanup(self, transaction_id: str) -> None: ...

    def rollback(self, transaction_id: str, previous: Any) -> None: ...


class FakeSectionStore:
    """In-memory store used by contract tests and adapter authors."""

    def __init__(self, section_id: str, current: Any, *, failures: Iterable[str] = ()) -> None:
        _require_identifier(section_id, "section id")
        self.section_id = section_id
        self._current = _copy_json(current)
        self.failures = frozenset(str(item) for item in failures)
        self._staged: dict[str, Any] = {}
        self.operation_log: list[str] = []

    @property
    def current(self) -> Any:
        return _copy_json(self._current)

    def _check(self, operation: str) -> None:
        self.operation_log.append(operation)
        if operation in self.failures or f"{operation}:{self.section_id}" in self.failures:
            raise RuntimeError(f"injected store failure at {operation}:{self.section_id}")

    def snapshot(self) -> Any:
        self.operation_log.append("snapshot")
        return self.current

    def stage(
        self,
        transaction_id: str,
        data: Any,
        *,
        preserve_record_ids: Collection[str] = (),
    ) -> None:
        self._check("stage")
        incoming = _record_map(data, f"stage:{self.section_id}")
        existing = _record_map(self._current, f"current:{self.section_id}")
        preserve_ids = set(preserve_record_ids)
        if not preserve_ids.issubset(incoming) or not preserve_ids.issubset(existing):
            raise TransferValidationError(f"preserved records are missing for {self.section_id}")
        for record_id in preserve_ids:
            if canonical_json_bytes(existing[record_id]) != canonical_json_bytes(incoming[record_id]):
                raise TransferValidationError(f"preserved record changed for {self.section_id}:{record_id}")
        existing.update(copy.deepcopy({key: value for key, value in incoming.items() if key not in preserve_ids}))
        self._staged[transaction_id] = existing

    def verify(self, transaction_id: str) -> None:
        self._check("verify")
        if transaction_id not in self._staged:
            raise RuntimeError(f"nothing staged for {self.section_id}")
        _record_map(self._staged[transaction_id], f"staged:{self.section_id}")

    def prepare(self, transaction_id: str) -> None:
        self._check("prepare")
        if transaction_id not in self._staged:
            raise RuntimeError(f"nothing staged for {self.section_id}")

    def commit(self, transaction_id: str) -> None:
        self._check("commit")
        if transaction_id not in self._staged:
            raise RuntimeError(f"nothing staged for {self.section_id}")
        self._current = _copy_json(self._staged[transaction_id])

    def complete(self, transaction_id: str) -> None:
        self._check("complete")

    def cleanup(self, transaction_id: str) -> None:
        self._check("cleanup")
        self._staged.pop(transaction_id, None)

    def rollback(self, transaction_id: str, previous: Any) -> None:
        self._check("rollback")
        self._current = _copy_json(previous)
        self._staged.pop(transaction_id, None)


@dataclass(frozen=True)
class RecoveryRecord:
    transaction_id: str
    phase: RestorePhase
    previous_state: dict[str, Any]


@dataclass(frozen=True)
class RestoreResult:
    transaction_id: str
    status: RestoreStatus
    last_phase: RestorePhase | None
    phase_history: tuple[RestorePhase, ...]
    changed_sections: tuple[str, ...]
    error: str | None = None
    previous_state_preserved: bool | None = None
    recovery_required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed_sections": list(self.changed_sections),
            "error": self.error,
            "last_phase": self.last_phase.value if self.last_phase else None,
            "phase_history": [phase.value for phase in self.phase_history],
            "previous_state_preserved": self.previous_state_preserved,
            "recovery_required": self.recovery_required,
            "status": self.status.value,
            "transaction_id": self.transaction_id,
        }


class RestoreTransaction:
    """Generic restore orchestration with no implicit replacement or live adapters."""

    def __init__(
        self,
        transaction_id: str,
        *,
        registry: SectionRegistry = DEFAULT_SECTION_REGISTRY,
        failure_injector: FailureInjector | None = None,
    ) -> None:
        _require_string(transaction_id, "transaction_id")
        self.transaction_id = transaction_id
        self.registry = registry
        self.failure_injector = failure_injector or FailureInjector()
        self.recovery_record: RecoveryRecord | None = None
        self._stores: dict[str, SectionStore] = {}
        self._snapshots: dict[str, Any] = {}
        self._active: tuple[str, ...] = ()
        self._rollback_pending: set[str] = set()

    def _enter(self, phase: RestorePhase, history: list[RestorePhase]) -> None:
        history.append(phase)
        self.failure_injector.check(phase)

    def _check_section(self, phase: RestorePhase, section_id: str) -> None:
        self.failure_injector.check(phase, section_id)

    def _rollback(self) -> bool:
        for section_id in reversed(self._active):
            if section_id not in self._rollback_pending:
                continue
            previous = self._snapshots[section_id]
            try:
                self._stores[section_id].rollback(self.transaction_id, previous)
            except Exception:
                continue
            self._rollback_pending.discard(section_id)
        preserved = not self._rollback_pending
        return preserved

    def _cleanup(self, history: list[RestorePhase]) -> str | None:
        if RestorePhase.CLEANUP not in history:
            history.append(RestorePhase.CLEANUP)
        errors: list[str] = []
        for section_id in self._active:
            try:
                self._check_section(RestorePhase.CLEANUP, section_id)
                self._stores[section_id].cleanup(self.transaction_id)
            except Exception as exc:
                errors.append(f"{section_id}: {type(exc).__name__}: {exc}")
        return "; ".join(errors) if errors else None

    def execute(self, package: TransferPackage, stores: Mapping[str, SectionStore]) -> RestoreResult:
        history: list[RestorePhase] = []
        self._stores = dict(stores)
        self._snapshots = {}
        self._active = ()
        self._rollback_pending = set()
        self.recovery_record = None
        last_phase: RestorePhase | None = None
        cleanup_attempted = False
        try:
            self._enter(RestorePhase.VALIDATE, history)
            last_phase = RestorePhase.VALIDATE
            package.validate()
            self._active = tuple(package.manifest.selected_sections)
            self._rollback_pending = set()
            for section in package.sections:
                if section.section_id not in self._stores:
                    raise TransferValidationError(f"no store for section {section.section_id}")
                self._check_section(RestorePhase.VALIDATE, section.section_id)
                self._snapshots[section.section_id] = self._stores[section.section_id].snapshot()
            preview = preview_conflicts(
                package,
                self._snapshots,
                registry=self.registry,
                supported_sections=self._stores.keys(),
            )
            if preview.blocking:
                raise TransferValidationError("restore requires a non-blocking conflict preview")
            preserved_record_ids = {
                section_id: {
                    item.record_id
                    for item in preview.items
                    if item.section_id == section_id
                    and item.outcome is ConflictOutcome.UNCHANGED
                    and item.record_id is not None
                }
                for section_id in package.manifest.selected_sections
            }
            self._rollback_pending = set()

            self._enter(RestorePhase.STAGE, history)
            last_phase = RestorePhase.STAGE
            for section_id in self._active:
                self._check_section(RestorePhase.STAGE, section_id)
                self._rollback_pending.add(section_id)
                self._stores[section_id].stage(
                    self.transaction_id,
                    next(section.data for section in package.sections if section.section_id == section_id),
                    preserve_record_ids=preserved_record_ids[section_id],
                )

            self._enter(RestorePhase.VERIFY, history)
            last_phase = RestorePhase.VERIFY
            for section_id in self._active:
                self._check_section(RestorePhase.VERIFY, section_id)
                self._stores[section_id].verify(self.transaction_id)

            self._enter(RestorePhase.PREPARE, history)
            last_phase = RestorePhase.PREPARE
            for section_id in self._active:
                self._check_section(RestorePhase.PREPARE, section_id)
                self._stores[section_id].prepare(self.transaction_id)

            self._enter(RestorePhase.COMMIT, history)
            last_phase = RestorePhase.COMMIT
            for section_id in self._active:
                self._check_section(RestorePhase.COMMIT, section_id)
                self._stores[section_id].commit(self.transaction_id)

            self._enter(RestorePhase.COMPLETE, history)
            last_phase = RestorePhase.COMPLETE
            for section_id in self._active:
                self._check_section(RestorePhase.COMPLETE, section_id)
                self._stores[section_id].complete(self.transaction_id)

            self._enter(RestorePhase.CLEANUP, history)
            last_phase = RestorePhase.CLEANUP
            cleanup_attempted = True
            cleanup_error = self._cleanup(history)
            if cleanup_error:
                raise RuntimeError(cleanup_error)
            return RestoreResult(
                self.transaction_id,
                RestoreStatus.COMPLETED,
                last_phase,
                tuple(history),
                self._active,
            )
        except Exception as exc:
            cleanup_error = None
            if not cleanup_attempted:
                cleanup_attempted = True
                cleanup_error = self._cleanup(history)
            preserved = self._rollback() if self._snapshots else None
            if cleanup_error:
                exc = RuntimeError(f"{exc}; cleanup: {cleanup_error}")
            recovery_required = preserved is False
            if recovery_required:
                self.recovery_record = RecoveryRecord(
                    self.transaction_id,
                    last_phase or RestorePhase.VALIDATE,
                    _copy_json(self._snapshots),
                )
            error = f"{type(exc).__name__}: {exc}"
            return RestoreResult(
                self.transaction_id,
                RestoreStatus.RECOVERY_REQUIRED if recovery_required else RestoreStatus.FAILED,
                last_phase,
                tuple(history),
                self._active,
                error,
                preserved,
                recovery_required,
            )

    def recover(self) -> bool:
        """Retry rollback for a result that reported recovery_required."""
        if self.recovery_record is None:
            return True
        preserved = self._rollback()
        if preserved:
            self.recovery_record = None
        return preserved


__all__ = [
    "CURRENT_FORMAT_VERSION",
    "ConflictItem",
    "ConflictOutcome",
    "ConflictPreview",
    "DEFAULT_SECTION_REGISTRY",
    "FakeSectionStore",
    "FailureInjector",
    "MigrationError",
    "MigrationRegistry",
    "MissingMigrationError",
    "ProducerIdentity",
    "RecoveryRecord",
    "RestorePhase",
    "RestoreResult",
    "RestoreStatus",
    "RestoreTransaction",
    "RuntimeIdentity",
    "SanitizationResult",
    "SecretDataError",
    "SecretMode",
    "SecretPolicyMetadata",
    "SectionDefinition",
    "SectionMetadata",
    "SectionPayload",
    "SectionRegistry",
    "SelectionError",
    "SelectionPlan",
    "TransferContractError",
    "TransferManifest",
    "TransferPackage",
    "TransferValidationError",
    "UnknownFutureVersionError",
    "UnsupportedDowngradeError",
    "UnsupportedSectionError",
    "canonical_json_bytes",
    "preview_conflicts",
    "sanitize_transfer_data",
    "sha256_hex",
]
