"""The validator registry and the generic checks the core ships.

A check is a function ``check(inputs, parameters) -> CheckResult``.  It gets
the resolved inputs by role and the parameters the policy states, and says
pass or fail.  The core ships four project-neutral checks (``coverage``,
``digest-match``, ``non-empty``, ``unique-keys``).  Anything that knows the
science (a tolerance on a physical quantity, a statistical test) is a
consumer validator registered with ``register_check``.

Registered callables are the only code the audit package ever calls on
behalf of a policy.  A policy names a check by its registered kind; it can
never name a module, a file or an expression to run.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from ..contracts import (
    Digest,
    ResourceRef,
    absolute_path_locations,
    canonical_json,
    is_absolute_path,
    parse_digest,
    validate_id,
)
from .coverage import MAX_LISTED, case_id, compute_coverage, quote_id
from .resolver import EvidenceError, EvidenceResolver, FileEvidenceResolver, artifact_name, selections_overlap


BUILTIN_CHECKS = ("coverage", "digest-match", "non-empty", "unique-keys")
MAX_RESULT_DIAGNOSTICS = 20
_VERSION_LIMIT = 64


class UnknownCheckError(LookupError):
    """No validator is registered under the requested kind."""


class CheckExecutionError(RuntimeError):
    """A validator raised, or returned something that is not a usable ``CheckResult``."""


@dataclass(frozen=True)
class ResolvedInput:
    """One input of a check: its role, reference and current version, with lazy access to its content."""

    role: str
    ref: ResourceRef
    digest: Digest
    resolver: EvidenceResolver = field(repr=False, compare=False)

    def records(self) -> list[Mapping[str, Any]]:
        return self.resolver.records(self.ref)

    def values(self) -> list[Any]:
        return self.resolver.values(self.ref)


@dataclass(frozen=True)
class CheckResult:
    """What a check found.

    ``passed`` must be a real ``bool``; a truthy string is refused so a
    validator cannot pass by accident.  ``diagnostics`` are one-line
    statements for the reader.  ``metrics`` is strict JSON data recorded in
    the receipt and compared when the check is run again, so it must be
    deterministic for the same inputs.  ``details`` is for the caller only
    (for example a full coverage listing) and is not recorded.
    """

    passed: bool
    diagnostics: tuple[str, ...] = ()
    metrics: Mapping[str, Any] = field(default_factory=dict)
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.passed, bool):
            raise TypeError(f"CheckResult.passed must be a bool, got {type(self.passed).__name__}")
        if isinstance(self.diagnostics, str) or not isinstance(self.diagnostics, (list, tuple)):
            raise TypeError("CheckResult.diagnostics must be a list of one-line strings")
        for line in self.diagnostics:
            if not isinstance(line, str) or not line or line != line.strip() or not line.isprintable():
                raise ValueError(f"CheckResult diagnostic must be one trimmed, printable line: {line!r}")
            if is_absolute_path(line):
                raise ValueError(f"CheckResult diagnostic must not start like an absolute path: {line!r}")
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        if not isinstance(self.metrics, dict):
            raise TypeError(f"CheckResult.metrics must be a dict, got {type(self.metrics).__name__}")
        metrics = json.loads(canonical_json(self.metrics))
        leaked = absolute_path_locations(metrics)
        if leaked:
            raise ValueError(f"CheckResult.metrics hold text that starts like an absolute path at {', '.join(leaked)}")
        object.__setattr__(self, "metrics", metrics)

    def recorded(self) -> dict[str, Any]:
        """The part of the result a receipt stores: metrics and the first diagnostics."""

        return {"metrics": dict(self.metrics), "diagnostics": list(self.diagnostics[:MAX_RESULT_DIAGNOSTICS])}


CheckFunction = Callable[[Mapping[str, ResolvedInput], Mapping[str, Any]], CheckResult]


@dataclass(frozen=True)
class RegisteredCheck:
    """A validator and the identity a receipt records for it: its kind and a version string.

    The version is whatever the registrant states (a release number, a code
    digest).  Changing it makes every receipt of that check stale.  The core
    does not inspect the function's code.
    """

    kind: str
    function: CheckFunction = field(repr=False)
    version: str
    builtin: bool = False


class CheckRegistry:
    """Validators by kind.  A new registry holds the built-in checks."""

    def __init__(self) -> None:
        self._checks: dict[str, RegisteredCheck] = {}
        for kind, function in _BUILTINS.items():
            version = "2" if kind == "coverage" else BUILTIN_VERSION
            self._checks[kind] = RegisteredCheck(kind, function, version, builtin=True)

    def register(self, kind: str, function: CheckFunction, *, version: str, replace: bool = False) -> RegisteredCheck:
        """Register *function* under *kind* with a stated *version*.

        A kind that is already registered is refused unless ``replace`` is
        true; a built-in kind can never be replaced.
        """

        validate_id(kind, label="check kind")
        if not callable(function):
            raise TypeError(f"check {kind!r} must be a callable, got {type(function).__name__}")
        if (
            not isinstance(version, str) or not version or len(version) > _VERSION_LIMIT
            or version != version.strip() or not version.isprintable() or is_absolute_path(version)
        ):
            raise ValueError(f"check {kind!r} needs a version: one short printable line, got {version!r}")
        existing = self._checks.get(kind)
        if existing is not None and existing.builtin:
            raise ValueError(f"check kind {kind!r} is built in and cannot be replaced")
        if existing is not None and not replace:
            raise ValueError(f"check kind {kind!r} is already registered (version {existing.version})")
        registered = RegisteredCheck(kind, function, version)
        self._checks[kind] = registered
        return registered

    def get(self, kind: str) -> RegisteredCheck:
        try:
            return self._checks[kind]
        except KeyError:
            raise UnknownCheckError(f"no validator is registered for check kind {kind!r}") from None

    def kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self._checks))


def run_check(registered: RegisteredCheck, inputs: Mapping[str, ResolvedInput], parameters: Mapping[str, Any]) -> CheckResult:
    """Call a validator and insist on a ``CheckResult``.

    ``EvidenceError`` (an input cannot be read) passes through.  Any other
    exception, and any other return value, becomes ``CheckExecutionError``
    naming the check, so a crashing validator is reported and never counted.
    """

    try:
        result = registered.function(inputs, parameters)
    except EvidenceError:
        raise
    except Exception as exc:  # noqa: BLE001 - reported to the caller with the check's name
        raise CheckExecutionError(f"check {registered.kind!r} raised {type(exc).__name__}: {exc}") from exc
    if not isinstance(result, CheckResult):
        raise CheckExecutionError(
            f"check {registered.kind!r} must return a CheckResult, got {type(result).__name__}"
        )
    return result


def _parameters(parameters: Mapping[str, Any], *, check: str, allowed: tuple[str, ...], required: tuple[str, ...] = ()) -> None:
    unknown = sorted(str(key) for key in parameters if key not in allowed)
    if unknown:
        raise ValueError(f"check {check!r} does not take parameter(s): {', '.join(unknown)}")
    missing = [key for key in required if key not in parameters]
    if missing:
        raise ValueError(f"check {check!r} needs parameter(s): {', '.join(missing)}")


def _roles(inputs: Mapping[str, ResolvedInput], *, check: str, allowed: tuple[str, ...], required: tuple[str, ...]) -> None:
    unknown = sorted(role for role in inputs if role not in allowed)
    missing = [role for role in required if role not in inputs]
    if unknown or missing:
        raise ValueError(
            f"check {check!r} takes input role(s) {', '.join(allowed)}"
            + (f"; unknown: {', '.join(unknown)}" if unknown else "")
            + (f"; missing: {', '.join(missing)}" if missing else "")
        )


def _coverage(inputs: Mapping[str, ResolvedInput], parameters: Mapping[str, Any]) -> CheckResult:
    """Expected population against keyed observations; see ``docforge.obligations.coverage``."""

    _parameters(
        parameters, check="coverage",
        allowed=("key", "ids", "population_key", "exclusion_key", "reason_key", "allow_excluded", "min_count", "max_listed"),
        required=("key",),
    )
    _roles(inputs, check="coverage", allowed=("population", "observations", "exclusions"), required=("observations",))
    if ("ids" in parameters) == ("population" in inputs):
        raise ValueError("check 'coverage' needs the population either as parameter 'ids' or as input role 'population'")
    source = inputs.get("population")
    if "ids" in parameters:
        population: list[Any] = list(parameters["ids"])
    else:
        assert source is not None
        if parameters.get("population_key"):
            population = [record.get(parameters["population_key"]) for record in source.records()]
        else:
            population = source.values()
    exclusions = inputs.get("exclusions")
    observations = inputs["observations"]
    report = compute_coverage(
        population,
        observations.records(),
        key=parameters["key"],
        exclusions=exclusions.records() if exclusions is not None else None,
        exclusion_key=parameters.get("exclusion_key", ""),
        reason_key=parameters.get("reason_key", "reason"),
        allow_excluded=parameters.get("allow_excluded", False) is True,
        min_count=parameters.get("min_count", 1),
        max_listed=parameters.get("max_listed", MAX_LISTED),
        population_digest=source.digest if source is not None else "",
        observations_digest=observations.digest,
        exclusions_digest=exclusions.digest if exclusions is not None else "",
    )
    problems = report.problems()
    metrics = report.metrics()
    passed = report.passed
    if source is not None and _overlapping_inputs(source, observations):
        passed = False
        problems += ("the population and observations select overlapping evidence from the same resource or same bytes; "
                     "the population must be independent",)
        metrics["population_is_observations"] = True
    return CheckResult(passed, problems, metrics, {"coverage": report.to_dict()})


def _overlapping_inputs(first: ResolvedInput, second: ResolvedInput) -> bool:
    if not selections_overlap(first.ref.selector, second.ref.selector):
        return False
    if artifact_name(first.ref) == artifact_name(second.ref) or first.digest == second.digest:
        return True
    if isinstance(first.resolver, FileEvidenceResolver) and isinstance(second.resolver, FileEvidenceResolver):
        return first.resolver.payload_digest(first.ref) == second.resolver.payload_digest(second.ref)
    return False


def _digest_match(inputs: Mapping[str, ResolvedInput], parameters: Mapping[str, Any]) -> CheckResult:
    """Inputs have the digests stated in ``expected`` (role to digest), or, without it, all the same digest."""

    _parameters(parameters, check="digest-match", allowed=("expected",))
    problems: list[str] = []
    if "expected" in parameters:
        expected = parameters["expected"]
        if not isinstance(expected, Mapping) or not expected:
            raise ValueError("check 'digest-match' parameter 'expected' must map input roles to digests")
        for role in sorted(expected):
            wanted = parse_digest(expected[role], label=f"check 'digest-match' expected digest of {role}")
            if role not in inputs:
                raise ValueError(f"check 'digest-match' expects a digest for role {role!r}, which is not an input")
            if inputs[role].digest != wanted:
                problems.append(f"input {role} has digest {inputs[role].digest}, expected {wanted}")
        compared = len(expected)
    else:
        if len(inputs) < 2:
            raise ValueError("check 'digest-match' without 'expected' compares at least two inputs")
        roles = sorted(inputs)
        for role in roles[1:]:
            if inputs[role].digest != inputs[roles[0]].digest:
                problems.append(f"input {role} and input {roles[0]} have different digests")
        compared = len(roles)
    return CheckResult(not problems, tuple(problems), {"compared": compared, "mismatched": len(problems)})


def _non_empty(inputs: Mapping[str, ResolvedInput], parameters: Mapping[str, Any]) -> CheckResult:
    """Every input selects at least one record (``select: records``, the default) or value (``select: values``)."""

    _parameters(parameters, check="non-empty", allowed=("select",))
    select = parameters.get("select", "records")
    if select not in ("records", "values"):
        raise ValueError(f"check 'non-empty' parameter 'select' must be 'records' or 'values': {select!r}")
    counts = {role: len(item.records() if select == "records" else item.values()) for role, item in sorted(inputs.items())}
    problems = tuple(f"input {role} selects no {select}" for role, count in counts.items() if count == 0)
    return CheckResult(not problems, problems, {"counts": counts})


def _unique_keys(inputs: Mapping[str, ResolvedInput], parameters: Mapping[str, Any]) -> CheckResult:
    """Every record of every input has a usable id under ``key``, and no id appears twice in one input."""

    _parameters(parameters, check="unique-keys", allowed=("key",), required=("key",))
    key = parameters["key"]
    if not isinstance(key, str) or not key:
        raise ValueError(f"check 'unique-keys' parameter 'key' must be a field name: {key!r}")
    problems: list[str] = []
    metrics: dict[str, Any] = {}
    for role, item in sorted(inputs.items()):
        seen: dict[str, int] = {}
        without_key = 0
        records = item.records()
        for record in records:
            identity = case_id(record.get(key))
            if identity is None:
                without_key += 1
            else:
                seen[identity] = seen.get(identity, 0) + 1
        repeated = sorted(identity for identity, count in seen.items() if count > 1)
        metrics[role] = {"records": len(records), "duplicates": len(repeated), "without_key": without_key}
        if repeated:
            shown = ", ".join(quote_id(identity) for identity in repeated[:MAX_LISTED])
            more = f" (first {MAX_LISTED} of {len(repeated)} listed)" if len(repeated) > MAX_LISTED else ""
            problems.append(f"input {role} repeats {len(repeated)} id(s) under {quote_id(key)}: {shown}{more}")
        if without_key:
            problems.append(f"input {role} has {without_key} record(s) without a usable id under {quote_id(key)}")
    return CheckResult(not problems, tuple(problems), metrics)


# One version for the built-in checks.  Raise it when the meaning of any of
# them changes: every receipt they issued then becomes stale.
BUILTIN_VERSION = "1"
_BUILTINS: dict[str, CheckFunction] = {
    "coverage": _coverage,
    "digest-match": _digest_match,
    "non-empty": _non_empty,
    "unique-keys": _unique_keys,
}

DEFAULT_REGISTRY = CheckRegistry()


def register_check(
    kind: str, function: CheckFunction, *, version: str, replace: bool = False, registry: CheckRegistry | None = None,
) -> RegisteredCheck:
    """Register a consumer validator (in the process-wide registry unless *registry* is given)."""

    return (registry or DEFAULT_REGISTRY).register(kind, function, version=version, replace=replace)


def get_check(kind: str, registry: CheckRegistry | None = None) -> RegisteredCheck:
    """Return the validator registered for *kind*; raise ``UnknownCheckError`` when there is none."""

    return (registry or DEFAULT_REGISTRY).get(kind)


__all__ = [
    "BUILTIN_CHECKS", "BUILTIN_VERSION", "DEFAULT_REGISTRY", "MAX_RESULT_DIAGNOSTICS", "CheckExecutionError",
    "CheckFunction", "CheckRegistry", "CheckResult", "RegisteredCheck", "ResolvedInput", "UnknownCheckError",
    "get_check", "register_check",
    "run_check",
]
