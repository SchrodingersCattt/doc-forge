"""The audit policy: obligations, their requirements and who may review or waive them.

A consumer repository writes the policy.  It says, for each audited target
(a datum, an analysis artifact, a figure or panel), which evidence must exist
and which checks must pass before a strict release.  The core knows nothing
about the science: it compares identities, versions and sets, and calls the
validators the consumer registered.

Everything here is declaration.  Whether a requirement is met is decided by
``docforge.obligations.evaluate`` from receipts and the current evidence.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, ClassVar, Mapping, Union

from ..contracts import (
    Actor,
    Digest,
    ResourceRef,
    absolute_path_locations,
    canonical_json,
    digest_json,
    parse_ref,
    validate_id,
)
from .coverage import case_id
from .resolver import selections_overlap


POLICY_SCHEMA = "docforge.audit.policy.v1"
SEVERITIES = ("required", "advisory")
REQUIREMENT_KINDS = ("coverage", "check", "view", "review")
# A review or an exception is given by a person or an agent, never by a tool.
REVIEWER_TYPES = ("human", "agent")
# Binding role of the audited target in every audit receipt; not usable as a check input role.
TARGET_ROLE = "target"

# What evaluation can say about one requirement.
STATUSES = ("satisfied", "missing", "failed", "stale", "wrong-version", "invalid", "waived", "unavailable")
# The statuses that count as met.  ``unavailable`` is deliberately not one of them.
MET_STATUSES = ("satisfied", "waived")

_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
_POLICY_KEYS = ("schema", "id", "version", "description", "roles", "obligations")
_OBLIGATION_KEYS = ("id", "target", "description", "requires", "severity", "exceptions")


def _mapping(value: object, *, label: str, allowed: tuple[str, ...], required: tuple[str, ...] = ()) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a mapping, got {type(value).__name__}")
    unknown = sorted(repr(key) if not isinstance(key, str) else key for key in value if key not in allowed)
    if unknown:
        raise ValueError(f"{label} has unknown key(s): {', '.join(unknown)} (allowed: {', '.join(allowed)})")
    missing = [key for key in required if key not in value]
    if missing:
        raise ValueError(f"{label} is missing key(s): {', '.join(missing)}")
    return value


def _sequence(value: object, *, label: str) -> list[Any]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} must be a list, got {type(value).__name__}")
    return list(value)


def _ref(value: object, *, label: str) -> ResourceRef:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be resource reference text, got {type(value).__name__}")
    try:
        return ResourceRef.parse(value)
    except ValueError as exc:
        raise ValueError(f"{label}: {exc}") from exc


def _column(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or "\n" in value or "\r" in value:
        raise ValueError(f"{label} must be a column or field name (one non-empty trimmed line): {value!r}")
    return value


def _flag(value: object, *, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be true or false, got {type(value).__name__}")
    return value


def _refs(value: object, *, label: str) -> tuple[ResourceRef, ...]:
    refs = tuple(_ref(item, label=f"{label}[{index}]") for index, item in enumerate(_sequence(value, label=label)))
    names = [str(ref.unpinned()) for ref in refs]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ValueError(f"{label} names the same reference more than once: {', '.join(repeated)}")
    return refs


def _roles(value: object, *, label: str, known: Mapping[str, Any]) -> tuple[str, ...]:
    roles = _sequence(value, label=label)
    if not roles:
        raise ValueError(f"{label} must name at least one role")
    for role in roles:
        if not isinstance(role, str) or role not in known:
            raise ValueError(f"{label} names a role the policy does not define under 'roles': {role!r}")
    if len(set(roles)) != len(roles):
        raise ValueError(f"{label} names a role more than once")
    return tuple(roles)


def _same_resource(first: ResourceRef, second: ResourceRef) -> bool:
    return (first.kind, first.id, first.part) == (second.kind, second.id, second.part)


def actor_text(actor: Actor) -> str:
    """``type:id`` text of an actor, the form the policy's ``roles`` lists use."""

    return f"{actor.type}:{actor.id}"


def _holder(value: object, *, label: str) -> str:
    if not isinstance(value, str) or ":" not in value:
        raise ValueError(f"{label} must be 'human:<id>' or 'agent:<id>': {value!r}")
    kind, _colon, identity = value.partition(":")
    if kind not in REVIEWER_TYPES:
        raise ValueError(f"{label} must be 'human:<id>' or 'agent:<id>' (a tool cannot hold a role): {value!r}")
    try:
        return actor_text(Actor(kind, identity))
    except ValueError as exc:
        raise ValueError(f"{label}: {exc}") from exc


@dataclass(frozen=True)
class CoverageRequirement:
    """Every expected case has an observation, or is excluded with a reason.

    The expected population is either ``population_ids`` (an explicit list in
    the policy) or ``population`` (a reference whose values are the ids, or,
    with ``population_key``, whose records carry the id in that field).
    ``observations`` holds the per-case records, keyed by ``key``.  With
    ``allow_excluded`` a case may be absent from the observations when the
    ``exclusions`` records list it under ``exclusion_key`` with a non-blank
    ``reason_key``.  ``min_count`` is the least number of expected cases that
    must be observed and not excluded.
    """

    observations: ResourceRef
    key: str
    population_ids: tuple[str, ...] = ()
    population: ResourceRef | None = None
    population_key: str = ""
    exclusions: ResourceRef | None = None
    exclusion_key: str = ""
    reason_key: str = "reason"
    allow_excluded: bool = False
    min_count: int = 1
    kind: ClassVar[str] = "coverage"
    check: ClassVar[str] = "coverage"

    def inputs(self) -> tuple[tuple[str, ResourceRef], ...]:
        items: list[tuple[str, ResourceRef]] = []
        if self.population is not None:
            items.append(("population", self.population))
        items.append(("observations", self.observations))
        if self.exclusions is not None:
            items.append(("exclusions", self.exclusions))
        return tuple(items)

    def check_parameters(self) -> dict[str, Any]:
        """Parameters handed to the built-in ``coverage`` check."""

        parameters: dict[str, Any] = {"key": self.key, "allow_excluded": self.allow_excluded, "min_count": self.min_count}
        if self.population is None:
            parameters["ids"] = list(self.population_ids)
        elif self.population_key:
            parameters["population_key"] = self.population_key
        if self.exclusions is not None:
            parameters["exclusion_key"] = self.exclusion_key
            parameters["reason_key"] = self.reason_key
        return parameters

    def to_dict(self) -> dict[str, Any]:
        if self.population is None:
            population: dict[str, Any] = {"ids": list(self.population_ids)}
        else:
            population = {"ref": str(self.population)}
            if self.population_key:
                population["key"] = self.population_key
        body: dict[str, Any] = {
            "population": population,
            "observations": {"ref": str(self.observations), "key": self.key},
            "allow_excluded": self.allow_excluded,
            "min_count": self.min_count,
        }
        if self.exclusions is not None:
            body["exclusions"] = {"ref": str(self.exclusions), "key": self.exclusion_key, "reason": self.reason_key}
        return {"coverage": body}

    @classmethod
    def from_dict(cls, value: object, *, label: str) -> "CoverageRequirement":
        value = _mapping(
            value, label=label, allowed=("population", "observations", "exclusions", "allow_excluded", "min_count"),
            required=("population", "observations"),
        )
        population = _mapping(value["population"], label=f"{label} population", allowed=("ids", "ref", "key"))
        if ("ids" in population) == ("ref" in population):
            raise ValueError(f"{label} population needs exactly one of 'ids' (an explicit list) or 'ref' (a reference)")
        ids: tuple[str, ...] = ()
        population_ref: ResourceRef | None = None
        population_key = ""
        if "ids" in population:
            if "key" in population:
                raise ValueError(f"{label} population: 'key' applies to 'ref', not to an explicit 'ids' list")
            raw = _sequence(population["ids"], label=f"{label} population ids")
            converted = [case_id(item) for item in raw]
            if not raw or None in converted:
                raise ValueError(f"{label} population ids must be a non-empty list of non-blank strings or integers")
            if len(set(converted)) != len(converted):
                raise ValueError(f"{label} population ids list a case more than once")
            ids = tuple(str(item) for item in converted)
        else:
            population_ref = _ref(population["ref"], label=f"{label} population ref")
            if "key" in population:
                population_key = _column(population["key"], label=f"{label} population key")
        observations = _mapping(
            value["observations"], label=f"{label} observations", allowed=("ref", "key"), required=("ref", "key"),
        )
        allow_excluded = _flag(value.get("allow_excluded", False), label=f"{label} allow_excluded")
        exclusions_ref: ResourceRef | None = None
        exclusion_key, reason_key = "", "reason"
        if "exclusions" in value:
            if not allow_excluded:
                raise ValueError(f"{label} lists 'exclusions' but 'allow_excluded' is not true")
            exclusions = _mapping(
                value["exclusions"], label=f"{label} exclusions", allowed=("ref", "key", "reason"), required=("ref", "key"),
            )
            exclusions_ref = _ref(exclusions["ref"], label=f"{label} exclusions ref")
            exclusion_key = _column(exclusions["key"], label=f"{label} exclusions key")
            reason_key = _column(exclusions.get("reason", "reason"), label=f"{label} exclusions reason")
        elif allow_excluded:
            raise ValueError(f"{label} sets 'allow_excluded' and must name the 'exclusions' records that give the reasons")
        min_count = value.get("min_count", 1)
        if isinstance(min_count, bool) or not isinstance(min_count, int) or min_count < 1:
            raise ValueError(f"{label} min_count must be an integer of at least 1: {min_count!r}")
        observations_ref = _ref(observations["ref"], label=f"{label} observations ref")
        if (
            population_ref is not None and _same_resource(population_ref, observations_ref)
            and selections_overlap(population_ref.selector, observations_ref.selector)
        ):
            # Otherwise whatever was observed would define what was expected.
            raise ValueError(
                f"{label} takes the expected population from the observations themselves "
                f"({population_ref.kind}:{population_ref.id}); name an independent population"
            )
        return cls(
            observations=observations_ref,
            key=_column(observations["key"], label=f"{label} observations key"),
            population_ids=ids, population=population_ref, population_key=population_key,
            exclusions=exclusions_ref, exclusion_key=exclusion_key, reason_key=reason_key,
            allow_excluded=allow_excluded, min_count=min_count,
        )


@dataclass(frozen=True)
class CheckRequirement:
    """A registered validator must pass on the named inputs.

    ``check`` is the validator's registered kind (the ``kind`` key of the
    policy entry).  ``roles`` and ``refs`` are the inputs, in declaration
    order: the validator receives them by role.  ``parameters`` is strict JSON
    data handed to the validator unchanged.
    """

    check: str
    roles: tuple[str, ...]
    refs: tuple[ResourceRef, ...]
    parameters: Mapping[str, Any] = field(default_factory=dict)
    kind: ClassVar[str] = "check"

    def inputs(self) -> tuple[tuple[str, ResourceRef], ...]:
        return tuple(zip(self.roles, self.refs))

    def check_parameters(self) -> dict[str, Any]:
        return json.loads(canonical_json(self.parameters))

    def to_dict(self) -> dict[str, Any]:
        return {"check": {
            "kind": self.check,
            "inputs": {role: str(ref) for role, ref in self.inputs()},
            "parameters": self.check_parameters(),
            "must": "pass",
        }}

    @classmethod
    def from_dict(cls, value: object, *, label: str) -> "CheckRequirement":
        value = _mapping(value, label=label, allowed=("kind", "inputs", "parameters", "must"), required=("kind", "inputs"))
        check = validate_id(value["kind"], label=f"{label} kind")
        if value.get("must", "pass") != "pass":
            raise ValueError(f"{label} must: the only supported value is 'pass', got {value.get('must')!r}")
        inputs = value["inputs"]
        if not isinstance(inputs, Mapping) or not inputs:
            raise ValueError(f"{label} inputs must map at least one role to a reference")
        roles: list[str] = []
        refs: list[ResourceRef] = []
        for role, ref in inputs.items():
            validate_id(role, label=f"{label} input role")
            if role == TARGET_ROLE:
                raise ValueError(f"{label} input role {TARGET_ROLE!r} is reserved for the obligation target")
            roles.append(role)
            refs.append(_ref(ref, label=f"{label} input {role}"))
        parameters = value.get("parameters", {})
        if not isinstance(parameters, dict):
            raise ValueError(f"{label} parameters must be a mapping, got {type(parameters).__name__}")
        try:
            parameters = json.loads(canonical_json(parameters))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label} parameters must be strict JSON data: {exc}") from exc
        leaked = absolute_path_locations(parameters)
        if leaked:
            raise ValueError(
                f"{label} parameters hold text that starts like an absolute path at {', '.join(leaked)}; "
                "a receipt cannot record it (name a resource reference instead)"
            )
        return cls(check=check, roles=tuple(roles), refs=tuple(refs), parameters=parameters)


@dataclass(frozen=True)
class ViewRequirement:
    """An observation or diagnostic view must exist at a stated grain, bound to the current inputs.

    A view shows that the observations can be inspected.  It never passes a
    ``check`` requirement.  ``grain`` is an open label in logical-id grammar,
    such as ``per-case`` or ``per-group``.
    """

    artifact: ResourceRef
    grain: str
    refs: tuple[ResourceRef, ...]
    kind: ClassVar[str] = "view"

    def inputs(self) -> tuple[tuple[str, ResourceRef], ...]:
        return tuple(("input", ref) for ref in self.refs)

    def to_dict(self) -> dict[str, Any]:
        return {"view": {"artifact": str(self.artifact), "grain": self.grain, "inputs": [str(ref) for ref in self.refs]}}

    @classmethod
    def from_dict(cls, value: object, *, label: str) -> "ViewRequirement":
        value = _mapping(value, label=label, allowed=("artifact", "grain", "inputs"), required=("artifact", "grain", "inputs"))
        refs = _refs(value["inputs"], label=f"{label} inputs")
        if not refs:
            raise ValueError(f"{label} inputs must name the evidence the view is drawn from")
        return cls(
            artifact=_ref(value["artifact"], label=f"{label} artifact"),
            grain=validate_id(value["grain"], label=f"{label} grain"),
            refs=refs,
        )


@dataclass(frozen=True)
class ReviewRequirement:
    """A person or agent holding one of ``roles`` must have reviewed the current versions."""

    roles: tuple[str, ...]
    refs: tuple[ResourceRef, ...] = ()
    kind: ClassVar[str] = "review"

    def inputs(self) -> tuple[tuple[str, ResourceRef], ...]:
        return tuple(("input", ref) for ref in self.refs)

    def to_dict(self) -> dict[str, Any]:
        return {"review": {"roles": list(self.roles), "inputs": [str(ref) for ref in self.refs]}}

    @classmethod
    def from_dict(cls, value: object, *, label: str, known_roles: Mapping[str, Any]) -> "ReviewRequirement":
        value = _mapping(value, label=label, allowed=("roles", "inputs"), required=("roles",))
        return cls(
            roles=_roles(value["roles"], label=f"{label} roles", known=known_roles),
            refs=_refs(value.get("inputs", ()), label=f"{label} inputs"),
        )


Requirement = Union[CoverageRequirement, CheckRequirement, ViewRequirement, ReviewRequirement]


def _requirement(value: object, *, label: str, known_roles: Mapping[str, Any]) -> Requirement:
    if not isinstance(value, Mapping) or len(value) != 1:
        raise ValueError(f"{label} must be a mapping with exactly one key out of: {', '.join(REQUIREMENT_KINDS)}")
    (kind, body), = value.items()
    if kind not in REQUIREMENT_KINDS:
        raise ValueError(f"{label} has unknown requirement kind {kind!r} (known: {', '.join(REQUIREMENT_KINDS)})")
    label = f"{label} ({kind})"
    if kind == "coverage":
        return CoverageRequirement.from_dict(body, label=label)
    if kind == "check":
        return CheckRequirement.from_dict(body, label=label)
    if kind == "view":
        return ViewRequirement.from_dict(body, label=label)
    return ReviewRequirement.from_dict(body, label=label, known_roles=known_roles)


@dataclass(frozen=True)
class ExceptionRule:
    """Whether a scoped exception may waive an obligation, and which roles may authorize one."""

    allowed: bool = False
    roles: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed, "roles": list(self.roles)}

    @classmethod
    def from_dict(cls, value: object, *, label: str, known_roles: Mapping[str, Any]) -> "ExceptionRule":
        value = _mapping(value, label=label, allowed=("allowed", "roles"), required=("allowed",))
        allowed = _flag(value["allowed"], label=f"{label} allowed")
        if not allowed:
            if value.get("roles"):
                raise ValueError(f"{label} names roles but 'allowed' is false")
            return cls()
        return cls(True, _roles(value.get("roles", ()), label=f"{label} roles", known=known_roles))


@dataclass(frozen=True)
class Obligation:
    """What must hold for one audited target before a strict release.

    ``target`` is the ``ResourceRef`` of the audited resource.  Every entry of
    ``requires`` must be met.  ``severity`` ``required`` blocks a strict
    gate; ``advisory`` only warns.  ``exceptions`` says whether and by whom
    the obligation may be waived for a named target version.
    """

    id: str
    target: ResourceRef
    requires: tuple[Requirement, ...]
    severity: str = "required"
    exceptions: ExceptionRule = field(default_factory=ExceptionRule)
    description: str = ""

    def requirement(self, index: int) -> Requirement:
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(self.requires):
            raise ValueError(f"obligation {self.id!r} has no requirement {index!r} (it has {len(self.requires)})")
        return self.requires[index]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target": str(self.target),
            "description": self.description,
            "requires": [item.to_dict() for item in self.requires],
            "severity": self.severity,
            "exceptions": self.exceptions.to_dict(),
        }

    @classmethod
    def from_dict(cls, value: object, *, known_roles: Mapping[str, Any], position: int = 0) -> "Obligation":
        where = f"obligation #{position + 1}"
        if isinstance(value, Mapping) and isinstance(value.get("id"), str):
            where = f"obligation {value['id']!r}"
        value = _mapping(value, label=where, allowed=_OBLIGATION_KEYS, required=("id", "target", "requires"))
        identity = validate_id(value["id"], label=f"{where} id")
        severity = value.get("severity", "required")
        if severity not in SEVERITIES:
            raise ValueError(f"{where} severity must be one of {', '.join(SEVERITIES)}: {severity!r}")
        description = value.get("description", "")
        if not isinstance(description, str):
            raise ValueError(f"{where} description must be text, got {type(description).__name__}")
        requires = _sequence(value["requires"], label=f"{where} requires")
        if not requires:
            raise ValueError(f"{where} requires must list at least one requirement")
        return cls(
            id=identity,
            target=_ref(value["target"], label=f"{where} target"),
            requires=tuple(
                _requirement(item, label=f"{where} requirement {index}", known_roles=known_roles)
                for index, item in enumerate(requires)
            ),
            severity=severity,
            exceptions=ExceptionRule.from_dict(
                value.get("exceptions", {"allowed": False}), label=f"{where} exceptions", known_roles=known_roles,
            ),
            description=description,
        )


def _in_scope(target: ResourceRef, scope: ResourceRef) -> bool:
    if (target.kind, target.id) != (scope.kind, scope.id):
        return False
    return not scope.part or target.part == scope.part or target.part.startswith(scope.part + "/")


@dataclass(frozen=True)
class AuditPolicy:
    """A ``docforge.audit.policy.v1`` document.

    ``roles`` maps a role name to the actors that hold it, each written
    ``human:<id>`` or ``agent:<id>``.  A review or an exception counts only
    when its actor is listed under a role the requirement permits.

    ``digest`` is the digest of the policy content (``to_dict``), not of the
    file bytes: reformatting the file or converting it between JSON and YAML
    does not change it, any change of content does.  Every audit receipt is
    bound to this digest.
    """

    id: str
    version: str
    obligations: tuple[Obligation, ...]
    roles: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    description: str = ""

    @property
    def label(self) -> str:
        """``id@version``, the text a receipt's ``policy`` field carries."""

        return f"{self.id}@{self.version}"

    @property
    def digest(self) -> Digest:
        return digest_json(self.to_dict())

    def obligation(self, obligation_id: str) -> Obligation:
        for item in self.obligations:
            if item.id == obligation_id:
                return item
        raise ValueError(f"policy {self.id!r} has no obligation {obligation_id!r}")

    def holders(self, role: str) -> tuple[str, ...]:
        """The ``type:id`` actors listed under *role* (empty for an unknown role)."""

        return tuple(self.roles.get(role, ()))

    def select(self, scope: ResourceRef | str) -> tuple[str, ...]:
        """Ids of the obligations in *scope*, in policy order.

        *scope* is reference text without version or selector.
        ``obligation:<id>`` selects that obligation.  Any other reference
        selects the obligations whose target is that resource; without a part
        it includes every part of the resource.  A scope that selects nothing
        raises ``ValueError``, so a mistyped scope cannot pass a gate.
        """

        try:
            ref = parse_ref(scope)
        except ValueError as exc:
            raise ValueError(f"audit scope is not a resource reference: {exc}") from exc
        if ref.version or ref.selector:
            raise ValueError(f"audit scope must not carry a version or a selector: {ref}")
        if ref.kind == "obligation":
            if ref.part:
                raise ValueError(f"audit scope obligation:<id> takes no part: {ref}")
            return (self.obligation(ref.id).id,)
        selected = tuple(item.id for item in self.obligations if _in_scope(item.target, ref))
        if not selected:
            raise ValueError(f"no obligation of policy {self.id!r} has a target in scope {ref}")
        return selected

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": POLICY_SCHEMA,
            "id": self.id,
            "version": self.version,
            "description": self.description,
            "roles": {role: list(self.roles[role]) for role in sorted(self.roles)},
            "obligations": [item.to_dict() for item in self.obligations],
        }

    @classmethod
    def from_dict(cls, value: object) -> "AuditPolicy":
        """Build a policy from parsed JSON or YAML; any mistake raises ``ValueError`` naming the obligation."""

        value = _mapping(value, label="audit policy", allowed=_POLICY_KEYS, required=("schema", "id", "version", "obligations"))
        if value["schema"] != POLICY_SCHEMA:
            raise ValueError(f"unsupported audit policy schema: {value['schema']!r} (expected {POLICY_SCHEMA})")
        identity = validate_id(value["id"], label="audit policy id")
        version = value["version"]
        if isinstance(version, int) and not isinstance(version, bool):
            version = str(version)
        if not isinstance(version, str) or _VERSION_RE.fullmatch(version) is None:
            raise ValueError(
                f"audit policy {identity!r} version must be a short token of letters, digits, '.', '_', '+' or '-': "
                f"{value['version']!r}"
            )
        description = value.get("description", "")
        if not isinstance(description, str):
            raise ValueError(f"audit policy {identity!r} description must be text, got {type(description).__name__}")
        raw_roles = value.get("roles", {})
        if not isinstance(raw_roles, Mapping):
            raise ValueError(f"audit policy {identity!r} roles must map a role name to a list of actors")
        roles: dict[str, tuple[str, ...]] = {}
        for role, holders in raw_roles.items():
            validate_id(role, label=f"audit policy {identity!r} role")
            listed = [
                _holder(item, label=f"audit policy {identity!r} role {role!r} actor")
                for item in _sequence(holders, label=f"audit policy {identity!r} role {role!r}")
            ]
            if not listed or len(set(listed)) != len(listed):
                raise ValueError(f"audit policy {identity!r} role {role!r} must list at least one actor, each once")
            roles[role] = tuple(sorted(listed))
        raw_obligations = _sequence(value["obligations"], label=f"audit policy {identity!r} obligations")
        if not raw_obligations:
            raise ValueError(f"audit policy {identity!r} declares no obligations; a gate on it would pass anything")
        obligations = tuple(
            Obligation.from_dict(item, known_roles=roles, position=index) for index, item in enumerate(raw_obligations)
        )
        seen: set[str] = set()
        for item in obligations:
            if item.id in seen:
                raise ValueError(f"audit policy {identity!r} declares obligation {item.id!r} more than once")
            seen.add(item.id)
        return cls(id=identity, version=version, obligations=obligations, roles=roles, description=description)


__all__ = [
    "MET_STATUSES", "POLICY_SCHEMA", "REQUIREMENT_KINDS", "REVIEWER_TYPES", "SEVERITIES", "STATUSES", "TARGET_ROLE",
    "AuditPolicy", "CheckRequirement", "CoverageRequirement", "ExceptionRule", "Obligation", "Requirement",
    "ReviewRequirement", "ViewRequirement", "actor_text",
]
