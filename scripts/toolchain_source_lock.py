"""Pure, offline validation of a locked toolchain source snapshot.

This module deliberately has no network, subprocess, filesystem, or catalog
writer.  Callers provide the locked source metadata and the observed metadata
from an already completed external verification step.  A successful result is
an immutable typed description of the verified dependency closure; a failure
is a deterministic, typed diagnostic.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from collections.abc import Mapping, Sequence
import unicodedata
from typing import Any
from urllib.parse import urlsplit


EXPECTED_SCHEMA_VERSION = "1"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_FINGERPRINT = re.compile(r"^[0-9A-Fa-f]{40}$")
_PACKAGE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+.-]*$")


_MISSING = object()


def _display(value: Any) -> str:
    """Render diagnostic values without depending on mapping insertion order."""
    def stable(item: Any) -> Any:
        if item is _MISSING:
            return "<missing>"
        if isinstance(item, Mapping):
            return {str(key): stable(item[key]) for key in sorted(item, key=str)}
        if isinstance(item, (list, tuple)):
            return [stable(part) for part in item]
        if item is None or isinstance(item, (str, bool, int, float)):
            return item
        return f"<{type(item).__module__}.{type(item).__qualname__}>"

    try:
        return json.dumps(stable(value), ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return f"<{type(value).__module__}.{type(value).__qualname__}>"


class SourceLockValidationError(ValueError):
    """A fail-closed source-lock or observed-snapshot validation error."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        path: str | None = None,
        locked: Any = _MISSING,
        observed: Any = _MISSING,
    ) -> None:
        self.code = code
        self.path = path
        self.locked = locked
        self.observed = observed
        details = [code, message]
        if path is not None:
            details.append(f"path={path}")
        if locked is not _MISSING:
            details.append(f"locked={_display(locked)}")
        if observed is not _MISSING:
            details.append(f"observed={_display(observed)}")
        super().__init__("; ".join(details))


@dataclass(frozen=True)
class RepositoryIdentity:
    """The exact signed repository identity used by the source snapshot."""

    name: str
    base_url: str
    suite: str
    component: str
    architecture: str
    inrelease_url: str
    packages_index_url: str
    inrelease_sha256: str
    inrelease_size: int
    packages_index_sha256: str
    packages_index_size: int
    key_fingerprint: str
    keyring_url: str
    keyring_filename: str
    keyring_sha256: str
    keyring_size: int


@dataclass(frozen=True)
class PackageIdentity:
    """One package row in the verified source index."""

    name: str
    version: str
    architecture: str
    filename: str
    url: str
    size: int
    sha256: str
    dependencies: tuple[str, ...]


@dataclass(frozen=True)
class SourceLockResult:
    """Typed success value for :func:`validate_source_lock`."""

    valid: bool
    schema_version: str
    repository: RepositoryIdentity
    roots: tuple[str, ...]
    closure: tuple[str, ...]
    packages: tuple[PackageIdentity, ...]


def _mapping(value: Any, code: str, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SourceLockValidationError(code, "expected an object", path=path, observed=value)
    return value


def _canonical_text(value: Any, *, code: str, path: str) -> str:
    if not isinstance(value, str) or not value:
        raise SourceLockValidationError(code, "expected non-empty canonical text", path=path, observed=value)
    if any(
        character.isspace()
        or ord(character) < 0x20
        or 0x7F <= ord(character) <= 0x9F
        or unicodedata.category(character) == "Cf"
        or unicodedata.category(character) == "Cs"
        for character in value
    ):
        raise SourceLockValidationError(code, "text contains whitespace or control characters", path=path, observed=value)
    return value


def _exact_integer(value: Any, *, code: str, path: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise SourceLockValidationError(code, "expected an exact non-negative integer", path=path, observed=value)
    return value


def _sha256(value: Any, *, code: str, path: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise SourceLockValidationError(code, "expected lowercase 64-character SHA-256", path=path, observed=value)
    return value


def _fingerprint(value: Any, *, code: str, path: str) -> str:
    if not isinstance(value, str) or not _FINGERPRINT.fullmatch(value):
        raise SourceLockValidationError(code, "expected 40-character hexadecimal fingerprint", path=path, observed=value)
    return value


def _required(mapping: Mapping[str, Any], key: str, *, code: str, path: str) -> Any:
    value = mapping.get(key, _MISSING)
    if value is _MISSING:
        raise SourceLockValidationError(code, "required value is missing", path=f"{path}.{key}")
    return value


def _url(value: Any, *, path: str, code: str = "malformed-lock") -> str:
    text = _canonical_text(value, code=code, path=path)
    try:
        parsed = urlsplit(text)
    except ValueError as error:
        raise SourceLockValidationError(code, "invalid URL", path=path, observed=value) from error
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise SourceLockValidationError(
            code, "expected query-free HTTPS URL", path=path, observed=value
        )
    return text


def _relative_filename(value: Any, *, path: str, require_pool: bool = True, code: str = "malformed-package") -> str:
    text = _canonical_text(value, code=code, path=path)
    parts = text.split("/")
    if (
        text.startswith("/")
        or any(part in ("", ".", "..") for part in parts)
        or (require_pool and not text.startswith("pool/"))
        or (not require_pool and len(parts) != 1)
    ):
        raise SourceLockValidationError(code, "package filename is not a safe pool path", path=path, observed=value)
    return text


def _package_name(value: Any, *, code: str, path: str) -> str:
    text = _canonical_text(value, code=code, path=path)
    if not _PACKAGE_NAME.fullmatch(text):
        raise SourceLockValidationError(code, "invalid package name", path=path, observed=value)
    return text


def _artifact_filename(value: Any, *, path: str) -> str:
    text = _canonical_text(value, code="malformed-package", path=path)
    parts = text.split("/")
    if text.startswith("/") or any(part in ("", ".", "..") for part in parts) or not text.startswith("pool/"):
        raise SourceLockValidationError("malformed-package", "package filename is not a safe pool path", path=path, observed=value)
    return text


def _artifact_url(base_url: str, filename: str, value: Any, *, path: str) -> str:
    url = _url(value, path=path, code="malformed-package")
    expected = base_url + filename
    if url != expected:
        raise SourceLockValidationError(
            "repository-identity-mismatch",
            "package URL is not the exact repository-relative artifact URL",
            path=path,
            locked=expected,
            observed=url,
        )
    return url


def _observed_repository(observed: Mapping[str, Any]) -> Mapping[str, Any]:
    nested = observed.get("repository", _MISSING)
    if nested is _MISSING:
        return observed
    return _mapping(nested, "malformed-observation", "observed.repository")


def _observed_value(repository: Mapping[str, Any], observed: Mapping[str, Any], key: str) -> Any:
    value = repository.get(key, _MISSING)
    if value is _MISSING:
        value = observed.get(key, _MISSING)
    return value


def _require_observed(repository: Mapping[str, Any], observed: Mapping[str, Any], key: str) -> Any:
    value = _observed_value(repository, observed, key)
    if value is _MISSING:
        raise SourceLockValidationError("malformed-observation", "required observed value is missing", path=f"repository.{key}")
    return value


def _dependency_atom(value: str) -> str:
    # APT alternatives are deliberately resolved to the first declared option;
    # this is deterministic and keeps the lock's selected closure explicit.
    atom = value.split("|", 1)[0].strip()
    atom = re.sub(r"\s*\([^)]*\)", "", atom).strip()
    atom = re.sub(r":(?:any|native)$", "", atom).strip()
    atom = re.sub(r"\s*\[[^]]*\]", "", atom).strip()
    return atom


def dependency_names(value: Any) -> tuple[str, ...]:
    """Return deterministic package names from an APT-style dependency field."""
    if value is None:
        return ()
    if isinstance(value, str):
        raw_values: Sequence[Any] = value.split(",")
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray, str)):
        raw_values = value
    else:
        raise ValueError("dependency field must be text, a sequence, or null")

    names: list[str] = []
    for raw in raw_values:
        if not isinstance(raw, str):
            raise ValueError("dependency name must be text")
        atom = _dependency_atom(raw)
        if not atom:
            raise ValueError("dependency name must be non-empty")
        if not _PACKAGE_NAME.fullmatch(atom):
            raise ValueError(f"invalid dependency name: {atom}")
        if atom not in names:
            names.append(atom)
    return tuple(names)


def _lock_repository(lock_repository: Mapping[str, Any]) -> RepositoryIdentity:
    name = _canonical_text(_required(lock_repository, "name", code="malformed-lock", path="repository"), code="malformed-lock", path="repository.name")
    base_url = _url(_required(lock_repository, "base_url", code="malformed-lock", path="repository"), path="repository.base_url")
    if not base_url.endswith("/"):
        raise SourceLockValidationError("malformed-lock", "repository base URL must end with '/'", path="repository.base_url", observed=base_url)
    suite = _canonical_text(_required(lock_repository, "suite", code="malformed-lock", path="repository"), code="malformed-lock", path="repository.suite")
    component = _canonical_text(_required(lock_repository, "component", code="malformed-lock", path="repository"), code="malformed-lock", path="repository.component")
    architecture = _canonical_text(_required(lock_repository, "architecture", code="malformed-lock", path="repository"), code="malformed-lock", path="repository.architecture")
    inrelease_url = _url(_required(lock_repository, "inrelease_url", code="malformed-lock", path="repository"), path="repository.inrelease_url", code="malformed-lock")
    packages_index_url = _url(_required(lock_repository, "packages_index_url", code="malformed-lock", path="repository"), path="repository.packages_index_url", code="malformed-lock")
    inrelease_sha256 = _sha256(_required(lock_repository, "inrelease_sha256", code="malformed-lock", path="repository"), code="malformed-lock", path="repository.inrelease_sha256")
    inrelease_size = _exact_integer(_required(lock_repository, "inrelease_size", code="malformed-lock", path="repository"), code="malformed-lock", path="repository.inrelease_size")
    packages_index_sha256 = _sha256(_required(lock_repository, "packages_index_sha256", code="malformed-lock", path="repository"), code="malformed-lock", path="repository.packages_index_sha256")
    packages_index_size = _exact_integer(_required(lock_repository, "packages_index_size", code="malformed-lock", path="repository"), code="malformed-lock", path="repository.packages_index_size")
    key_fingerprint = _fingerprint(_required(lock_repository, "key_fingerprint", code="malformed-lock", path="repository"), code="malformed-lock", path="repository.key_fingerprint")
    expected_inrelease_url = f"{base_url}dists/{suite}/InRelease"
    expected_packages_index_url = f"{base_url}dists/{suite}/{component}/binary-{architecture}/Packages.gz"
    if inrelease_url != expected_inrelease_url:
        raise SourceLockValidationError(
            "malformed-lock",
            "InRelease URL is not the canonical repository URL",
            path="repository.inrelease_url",
            locked=expected_inrelease_url,
            observed=inrelease_url,
        )
    if packages_index_url != expected_packages_index_url:
        raise SourceLockValidationError(
            "malformed-lock",
            "Packages index URL is not the canonical repository URL",
            path="repository.packages_index_url",
            locked=expected_packages_index_url,
            observed=packages_index_url,
        )
    keyring = _mapping(_required(lock_repository, "keyring_artifact", code="malformed-lock", path="repository"), "malformed-lock", "repository.keyring_artifact")
    keyring_url = _url(_required(keyring, "url", code="malformed-lock", path="repository.keyring_artifact"), path="repository.keyring_artifact.url", code="malformed-lock")
    keyring_filename = _relative_filename(_required(keyring, "filename", code="malformed-lock", path="repository.keyring_artifact"), path="repository.keyring_artifact.filename", require_pool=False, code="malformed-lock")
    keyring_sha256 = _sha256(_required(keyring, "sha256", code="malformed-lock", path="repository.keyring_artifact"), code="malformed-lock", path="repository.keyring_artifact.sha256")
    keyring_size = _exact_integer(_required(keyring, "size", code="malformed-lock", path="repository.keyring_artifact"), code="malformed-lock", path="repository.keyring_artifact.size")
    base_parts = urlsplit(base_url)
    keyring_parts = urlsplit(keyring_url)
    base_path = base_parts.path
    keyring_path = keyring_parts.path
    relative_keyring_path = keyring_path[len(base_path):] if keyring_path.startswith(base_path) else ""
    relative_parts = relative_keyring_path.split("/")
    if (
        keyring_parts.scheme != base_parts.scheme
        or keyring_parts.netloc != base_parts.netloc
        or not relative_keyring_path.startswith("pool/")
        or any(part in ("", ".", "..") for part in relative_parts)
        or relative_parts[-1] != keyring_filename
    ):
        raise SourceLockValidationError(
            "malformed-lock",
            "keyring URL is not the exact repository-relative artifact URL",
            path="repository.keyring_artifact.url",
            locked=f"{base_url}.../{keyring_filename}",
            observed=keyring_url,
        )
    return RepositoryIdentity(
        name, base_url, suite, component, architecture,
        inrelease_url, packages_index_url, inrelease_sha256, inrelease_size,
        packages_index_sha256, packages_index_size, key_fingerprint,
        keyring_url, keyring_filename, keyring_sha256, keyring_size,
    )


def _compare_identity(locked: RepositoryIdentity, observed: Mapping[str, Any], root: Mapping[str, Any]) -> None:
    identity_fields = (
        "name", "base_url", "suite", "component", "architecture",
        "inrelease_url", "packages_index_url", "keyring_artifact",
    )
    for field in identity_fields:
        if field == "keyring_artifact":
            locked_value = {
                "url": locked.keyring_url,
                "filename": locked.keyring_filename,
            }
            observed_value = root.get(field, _MISSING)
            if observed_value is _MISSING:
                # The observed shape may flatten artifact values.
                observed_value = {
                    "url": root.get("keyring_url", _MISSING),
                    "filename": root.get("keyring_filename", _MISSING),
                    "sha256": root.get("keyring_sha256", _MISSING),
                    "size": root.get("keyring_size", _MISSING),
                }
        else:
            locked_value = getattr(locked, field)
            observed_value = root.get(field, _MISSING)
        if observed_value is _MISSING:
            raise SourceLockValidationError("malformed-observation", "repository identity value is missing", path=f"repository.{field}")
        if field == "keyring_artifact":
            observed_value = _mapping(observed_value, "malformed-observation", "repository.keyring_artifact")
            normalized = {
                "url": observed_value.get("url", _MISSING),
                "filename": observed_value.get("filename", _MISSING),
            }
            observed_sha256 = observed_value.get("sha256", root.get("keyring_sha256", _MISSING))
            observed_size = observed_value.get("size", root.get("keyring_size", _MISSING))
            observed_value = normalized
            if observed_value["filename"] is not _MISSING:
                observed_value["filename"] = _relative_filename(
                    observed_value["filename"],
                    path="repository.keyring_artifact.filename",
                    require_pool=False,
                    code="malformed-observation",
                )
            if observed_sha256 is not _MISSING:
                observed_sha256 = _sha256(
                    observed_sha256,
                    code="malformed-observation",
                    path="repository.keyring_artifact.sha256",
                )
            else:
                observed_sha256 = _MISSING
            if observed_size is not _MISSING:
                observed_size = _exact_integer(
                    observed_size,
                    code="malformed-observation",
                    path="repository.keyring_artifact.size",
                )
            else:
                observed_size = _MISSING
            if observed_value["url"] is not _MISSING:
                observed_value["url"] = _url(
                    observed_value["url"],
                    path="repository.keyring_artifact.url",
                    code="malformed-observation",
                )
        identity_matches = observed_value == locked_value
        if field == "keyring_artifact" and not identity_matches:
            if observed_sha256 is not _MISSING and observed_sha256 != locked.keyring_sha256:
                raise SourceLockValidationError(
                    "hash-mismatch",
                    "observed keyring artifact hash differs from the lock",
                    path="repository.keyring_artifact.sha256",
                    locked=locked.keyring_sha256,
                    observed=observed_sha256,
                )
            if observed_size is not _MISSING and observed_size != locked.keyring_size:
                raise SourceLockValidationError(
                    "size-mismatch",
                    "observed keyring artifact size differs from the lock",
                    path="repository.keyring_artifact.size",
                    locked=locked.keyring_size,
                    observed=observed_size,
                )
        if not identity_matches:
            raise SourceLockValidationError(
                "repository-identity-mismatch",
                "observed repository identity differs from the lock",
                path=f"repository.{field}",
                locked=locked_value,
                observed=observed_value,
            )


def _observed_signature(root: Mapping[str, Any], observed: Mapping[str, Any]) -> bool:
    value = root.get("signature_verified", observed.get("signature_verified", _MISSING))
    if value is _MISSING:
        signature = root.get("signature", observed.get("signature", _MISSING))
        if isinstance(signature, Mapping):
            value = signature.get("verified", signature.get("status", _MISSING))
            if value == "verified":
                return True
    return value is True


def _validate_observed_repository(locked: RepositoryIdentity, lock_repository: Mapping[str, Any], observed: Mapping[str, Any]) -> None:
    root = _observed_repository(observed)
    if not _observed_signature(root, observed):
        raise SourceLockValidationError("signature-unverified", "source signature is not verified", path="repository.signature_verified", observed=_observed_value(root, observed, "signature_verified"))

    fingerprint_value = _require_observed(root, observed, "key_fingerprint")
    observed_fingerprint = _fingerprint(fingerprint_value, code="malformed-observation", path="repository.key_fingerprint")
    if observed_fingerprint.upper() != locked.key_fingerprint.upper():
        raise SourceLockValidationError("fingerprint-mismatch", "signing fingerprint differs from the lock", path="repository.key_fingerprint", locked=locked.key_fingerprint, observed=observed_fingerprint)

    _compare_identity(locked, observed, root)

    for field, expected in (
        ("inrelease_sha256", locked.inrelease_sha256),
        ("packages_index_sha256", locked.packages_index_sha256),
    ):
        value = _require_observed(root, observed, field)
        actual = _sha256(value, code="malformed-observation", path=f"repository.{field}")
        if actual != expected:
            raise SourceLockValidationError("hash-mismatch", "observed source digest differs from the lock", path=f"repository.{field}", locked=expected, observed=actual)
    for field, expected in (
        ("inrelease_size", locked.inrelease_size),
        ("packages_index_size", locked.packages_index_size),
    ):
        value = _require_observed(root, observed, field)
        actual = _exact_integer(value, code="malformed-observation", path=f"repository.{field}")
        if actual != expected:
            raise SourceLockValidationError("size-mismatch", "observed source size differs from the lock", path=f"repository.{field}", locked=expected, observed=actual)

    observed_keyring = root.get("keyring_artifact", _MISSING)
    if observed_keyring is not _MISSING:
        observed_keyring = _mapping(observed_keyring, "malformed-observation", "repository.keyring_artifact")
        for field, expected in (
            ("sha256", locked.keyring_sha256),
            ("size", locked.keyring_size),
        ):
            value = observed_keyring.get(field, _MISSING)
            if field == "sha256":
                actual = _sha256(value, code="malformed-observation", path=f"repository.keyring_artifact.{field}")
            else:
                actual = _exact_integer(value, code="malformed-observation", path=f"repository.keyring_artifact.{field}")
            if actual != expected:
                error_code = "hash-mismatch" if field == "sha256" else "size-mismatch"
                raise SourceLockValidationError(
                    error_code,
                    "observed keyring artifact value differs from the lock",
                    path=f"repository.keyring_artifact.{field}",
                    locked=expected,
                    observed=actual,
                )
    else:
        for field, expected in (
            ("keyring_sha256", locked.keyring_sha256),
            ("keyring_size", locked.keyring_size),
        ):
            value = _require_observed(root, observed, field)
            if field.endswith("sha256"):
                actual = _sha256(value, code="malformed-observation", path=f"repository.{field}")
                error_code = "hash-mismatch"
            else:
                actual = _exact_integer(value, code="malformed-observation", path=f"repository.{field}")
                error_code = "size-mismatch"
            if actual != expected:
                raise SourceLockValidationError(
                    error_code,
                    "observed keyring artifact value differs from the lock",
                    path=f"repository.{field}",
                    locked=expected,
                    observed=actual,
                )


def _package_rows(observed: Mapping[str, Any]) -> Mapping[str, Any]:
    rows = observed.get("packages", _MISSING)
    if not isinstance(rows, Mapping):
        raise SourceLockValidationError("malformed-observation", "packages must be an object", path="packages", observed=rows)
    for name in rows:
        if not isinstance(name, str):
            raise SourceLockValidationError("malformed-package", "package map key must be text", path="packages", observed=name)
    return rows


def _package_identity(name: str, row: Any, repository: RepositoryIdentity) -> PackageIdentity:
    package = _mapping(row, "malformed-package", f"packages.{name}")
    actual_name = _package_name(package.get("name", _MISSING), code="malformed-package", path=f"packages.{name}.name")
    if actual_name != name:
        raise SourceLockValidationError("repository-identity-mismatch", "package map key differs from package name", path=f"packages.{name}.name", locked=name, observed=actual_name)
    version = _canonical_text(package.get("version", _MISSING), code="malformed-package", path=f"packages.{name}.version")
    architecture = _canonical_text(package.get("architecture", _MISSING), code="malformed-package", path=f"packages.{name}.architecture")
    if architecture != repository.architecture:
        raise SourceLockValidationError("repository-identity-mismatch", "package architecture differs from repository architecture", path=f"packages.{name}.architecture", locked=repository.architecture, observed=architecture)
    filename = _artifact_filename(package.get("filename", _MISSING), path=f"packages.{name}.filename")
    url = _artifact_url(repository.base_url, filename, package.get("url", _MISSING), path=f"packages.{name}.url")
    size = _exact_integer(package.get("size", _MISSING), code="malformed-package", path=f"packages.{name}.size")
    sha256 = _sha256(package.get("sha256", _MISSING), code="malformed-package", path=f"packages.{name}.sha256")
    try:
        dependencies = dependency_names(package.get("depends", package.get("dependencies")))
    except ValueError as error:
        raise SourceLockValidationError("malformed-package", str(error), path=f"packages.{name}.depends", observed=package.get("depends", package.get("dependencies"))) from error
    return PackageIdentity(name, version, architecture, filename, url, size, sha256, dependencies)


def _roots(lock: Mapping[str, Any]) -> tuple[str, ...]:
    value = lock.get("roots", _MISSING)
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)) or not value:
        raise SourceLockValidationError("malformed-lock", "roots must be a non-empty array", path="roots", observed=value)
    result: list[str] = []
    for index, item in enumerate(value):
        name = _package_name(item, code="malformed-lock", path=f"roots[{index}]")
        if name in result:
            raise SourceLockValidationError("malformed-lock", "roots must not contain duplicates", path=f"roots[{index}]", observed=name)
        result.append(name)
    return tuple(result)


def _resolve_closure(packages: Mapping[str, PackageIdentity], roots: tuple[str, ...]) -> tuple[str, ...]:
    result: list[str] = []
    visiting: list[str] = []
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            raise SourceLockValidationError("dependency-cycle", "dependency graph contains a cycle", path="packages", observed=name)
        if name not in packages:
            raise SourceLockValidationError("dependency-missing", "dependency is absent from the observed closure", path="packages", observed=name)
        visiting.append(name)
        result.append(name)
        for dependency in packages[name].dependencies:
            visit(dependency)
        visiting.pop()
        visited.add(name)

    for root in roots:
        visit(root)
    return tuple(result)


def validate_source_lock(lock: Mapping[str, Any], observed: Mapping[str, Any]) -> SourceLockResult:
    """Validate one locked source snapshot against observed offline evidence.

    The function only reads its mapping arguments.  It never downloads source
    data, invokes a verifier, writes a catalog, or replaces an output file.
    """
    lock_map = _mapping(lock, "malformed-lock", "lock")
    observed_map = _mapping(observed, "malformed-observation", "observed")
    schema_version = lock_map.get("schema_version", _MISSING)
    if not isinstance(schema_version, str) or schema_version != EXPECTED_SCHEMA_VERSION:
        raise SourceLockValidationError(
            "malformed-lock",
            "unsupported schema version",
            path="schema_version",
            locked=EXPECTED_SCHEMA_VERSION,
            observed=schema_version,
        )
    lock_repository = _mapping(lock_map.get("repository", _MISSING), "malformed-lock", "repository")
    repository = _lock_repository(lock_repository)
    _validate_observed_repository(repository, lock_repository, observed_map)
    roots = _roots(lock_map)
    rows = _package_rows(observed_map)
    packages: dict[str, PackageIdentity] = {}
    for name in sorted(rows):
        package_name = _package_name(name, code="malformed-package", path=f"packages.{name}")
        packages[package_name] = _package_identity(package_name, rows[name], repository)
    closure = _resolve_closure(packages, roots)
    return SourceLockResult(
        valid=True,
        schema_version=schema_version,
        repository=repository,
        roots=roots,
        closure=closure,
        packages=tuple(packages[name] for name in closure),
    )


__all__ = [
    "EXPECTED_SCHEMA_VERSION",
    "PackageIdentity",
    "RepositoryIdentity",
    "SourceLockValidationError",
    "SourceLockResult",
    "dependency_names",
    "validate_source_lock",
]
