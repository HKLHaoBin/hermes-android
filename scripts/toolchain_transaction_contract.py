"""Adapter-free in-memory contract for versioned toolchain transactions.

The contract models only phase ordering and selection custody.  It has no
Android, process, network, or filesystem integration; adapters can translate
its typed result into their own durable operations later.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping


class Phase(str, Enum):
    VALIDATE = "validate"
    STAGE = "stage"
    VERIFY = "verify"
    PREPARE = "prepare"
    COMMIT = "commit"
    COMPLETE = "complete"
    CLEANUP = "cleanup"


PHASE_ORDER = (
    Phase.VALIDATE,
    Phase.STAGE,
    Phase.VERIFY,
    Phase.PREPARE,
    Phase.COMMIT,
    Phase.COMPLETE,
    Phase.CLEANUP,
)


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return deepcopy(value)


@dataclass(frozen=True)
class VersionedSelection:
    """Immutable selection snapshot represented only by a version and payload."""

    version: int
    values: Mapping[str, Any]

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 0:
            raise ValueError("selection version must be a non-negative integer")
        if not isinstance(self.values, Mapping):
            raise TypeError("selection values must be a mapping")
        object.__setattr__(self, "values", _freeze(deepcopy(dict(self.values))))

    def to_dict(self) -> dict[str, Any]:
        return _thaw(self.values)


@dataclass(frozen=True)
class TransactionError:
    """Typed failure at one contract phase."""

    code: str
    phase: Phase
    message: str


@dataclass(frozen=True)
class TransactionResult:
    """Immutable outcome with the pre-transaction snapshot retained."""

    success: bool
    selection: VersionedSelection | None
    prior_selection: VersionedSelection
    phase_history: tuple[Phase, ...]
    error: TransactionError | None = None
    rollback_attempted: bool = False
    rollback_succeeded: bool = False
    recovery_required: bool = False


def _phase(value: Phase | str) -> Phase:
    if isinstance(value, Phase):
        return value
    try:
        return Phase(value)
    except ValueError as error:
        raise ValueError(f"unknown transaction phase: {value!r}") from error


def _failure(
    prior: VersionedSelection,
    history: list[Phase],
    phase: Phase,
    code: str,
    message: str,
    *,
    rollback_attempted: bool = False,
    rollback_succeeded: bool = False,
    recovery_required: bool = False,
    selection: VersionedSelection | None = None,
) -> TransactionResult:
    return TransactionResult(
        success=False,
        selection=selection,
        prior_selection=prior,
        phase_history=tuple(history),
        error=TransactionError(code, phase, message),
        rollback_attempted=rollback_attempted,
        rollback_succeeded=rollback_succeeded,
        recovery_required=recovery_required,
    )


def _cleanup_history(history: list[Phase]) -> list[Phase]:
    """Append the terminal cleanup phase at most once."""
    return history if history and history[-1] is Phase.CLEANUP else history + [Phase.CLEANUP]


def run_transaction(
    prior_selection: VersionedSelection,
    next_selection: VersionedSelection,
    *,
    fail_at: Phase | str | None = None,
    rollback_succeeds: bool = True,
) -> TransactionResult:
    """Run the pure phase contract against two in-memory selection snapshots.

    ``next_selection`` must be exactly one version after the prior snapshot.
    ``fail_at`` is a deterministic test seam, not an adapter callback.  Any
    failure after preparation attempts to restore the prior snapshot; when
    that cannot be established the result is explicitly recovery-required and
    does not claim that either selection is active.
    """
    if not isinstance(prior_selection, VersionedSelection) or not isinstance(next_selection, VersionedSelection):
        raise TypeError("transaction selections must be VersionedSelection values")
    requested_failure = _phase(fail_at) if fail_at is not None else None
    history: list[Phase] = []
    staged = False
    prepared = False
    committed = False

    for phase in PHASE_ORDER:
        history.append(phase)
        if phase is Phase.VALIDATE:
            if next_selection.version != prior_selection.version + 1:
                return _failure(
                    prior_selection,
                    _cleanup_history(history),
                    phase,
                    "version-conflict",
                    "next selection must advance the prior selection by one version",
                    selection=prior_selection,
                )
        elif phase is Phase.STAGE:
            staged = True
        elif phase is Phase.VERIFY:
            pass
        elif phase is Phase.PREPARE:
            prepared = True
        elif phase is Phase.COMMIT:
            committed = True
        elif phase is Phase.COMPLETE:
            pass

        if requested_failure is phase:
            if phase in (Phase.VALIDATE, Phase.STAGE, Phase.VERIFY) and not prepared:
                return _failure(
                    prior_selection,
                    _cleanup_history(history),
                    phase,
                    "phase-failed",
                    f"transaction failed during {phase.value}",
                    selection=prior_selection,
                )
            rollback_attempted = prepared or committed
            if rollback_attempted and rollback_succeeds:
                return _failure(
                    prior_selection,
                    _cleanup_history(history),
                    phase,
                    "phase-failed",
                    f"transaction failed during {phase.value}; prior selection restored",
                    rollback_attempted=True,
                    rollback_succeeded=True,
                    selection=prior_selection,
                )
            if rollback_attempted:
                return _failure(
                    prior_selection,
                    _cleanup_history(history),
                    phase,
                    "rollback-failed",
                    "rollback could not establish the prior selection",
                    rollback_attempted=True,
                    rollback_succeeded=False,
                    recovery_required=True,
                    selection=None,
                )
            return _failure(
                prior_selection,
                _cleanup_history(history),
                phase,
                "phase-failed",
                f"transaction failed during {phase.value}",
                selection=prior_selection,
            )

    if not staged or not prepared or not committed:
        return _failure(
            prior_selection,
            _cleanup_history(history),
            Phase.CLEANUP,
            "incomplete-transaction",
            "transaction did not complete every required phase",
            selection=prior_selection,
        )
    return TransactionResult(
        success=True,
        selection=next_selection,
        prior_selection=prior_selection,
        phase_history=tuple(history),
    )


__all__ = [
    "PHASE_ORDER",
    "Phase",
    "TransactionError",
    "TransactionResult",
    "VersionedSelection",
    "run_transaction",
]
