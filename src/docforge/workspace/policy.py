"""The opt-in scientific settings of an ordinary PipelineSpec."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from ..contracts import ResourceRef, parse_ref, portable_path, validate_id
from ..pipeline.models import PipelineSpec


def _object(value: object, fields: set[str], label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a mapping")
    stray = value.keys() - fields
    if stray:
        raise ValueError(f"{label} has unknown keys: {', '.join(sorted(map(str, stray)))}")
    return value


def _public_ref(value: object) -> str:
    ref = parse_ref(value)
    if ref.version:
        raise ValueError("public_evidence entries must be versionless")
    return str(ref)


def _operation_ref(value: object) -> str:
    ref = parse_ref(_public_ref(value))
    if ref.kind != "data" or ref.selector:
        raise ValueError("public_operations entries must name whole, versionless data artifacts")
    return str(ref)


def _list(value: object, label: str) -> tuple[Any, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} must be a list")
    return tuple(value)


@dataclass(frozen=True)
class TargetPolicy:
    figures: Mapping[str, str] = field(default_factory=dict)
    public_evidence: frozenset[str] = frozenset()
    required: tuple[Any, ...] = ()
    exemptions: tuple[str, ...] = ()
    public_operations: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, name: str, value: object) -> TargetPolicy:
        label = f"scientific target {name!r}"
        value = _object(value, {"figures", "public_evidence", "required", "exemptions", "public_operations"}, label)
        figures = value.get("figures", {})
        if not isinstance(figures, Mapping):
            raise ValueError(f"{label} figures must map figure ids to spec paths")
        return cls(
            figures={validate_id(key, label="figure id"): portable_path(path) for key, path in figures.items()},
            public_evidence=frozenset(
                _public_ref(ref) for ref in _list(value.get("public_evidence", []), f"{label} public_evidence")
            ),
            public_operations=frozenset(
                _operation_ref(ref) for ref in _list(value.get("public_operations", []), f"{label} public_operations")
            ),
            required=_list(value.get("required", []), f"{label} required"),
            exemptions=tuple(portable_path(path) for path in _list(value.get("exemptions", []), f"{label} exemptions")),
        )

    def permits(self, ref: ResourceRef) -> bool:
        return str(ref.unpinned()) in self.public_evidence

    def permits_operation(self, ref: ResourceRef) -> bool:
        return self.permits(ref) and str(ref.without_selector().unpinned()) in self.public_operations


@dataclass(frozen=True)
class AuditPolicy:
    policy: str
    artifacts: str
    receipts: str


@dataclass(frozen=True)
class ScientificPolicy:
    registry: str
    lock: str
    arguments: str | None
    audit: AuditPolicy | None
    targets: Mapping[str, TargetPolicy]

    @classmethod
    def from_spec(cls, spec: PipelineSpec) -> ScientificPolicy:
        value = _object(
            spec.policy["scientific"], {"registry", "lock", "arguments", "audit", "targets"}, "policy.scientific",
        )
        argument_path = value.get("arguments")
        audit = None
        if "audit" in value:
            definition = _object(value["audit"], {"policy", "artifacts", "receipts"}, "scientific audit")
            if missing := {"policy", "artifacts"} - definition.keys():
                raise ValueError(f"scientific audit requires: {', '.join(sorted(missing))}")
            audit = AuditPolicy(
                portable_path(definition["policy"]), portable_path(definition["artifacts"]),
                portable_path(definition.get("receipts", "audit/receipts")),
            )
        targets = value.get("targets", {})
        if not isinstance(targets, Mapping):
            raise ValueError("policy.scientific.targets must be a mapping")
        unknown = targets.keys() - {document.id for document in spec.documents}
        if unknown:
            raise ValueError(f"scientific settings name unknown targets: {', '.join(sorted(map(str, unknown)))}")
        return cls(
            registry=portable_path(value.get("registry", "docforge.data.json")),
            lock=portable_path(value.get("lock", "docforge.data.lock.json")),
            arguments=portable_path(argument_path) if argument_path is not None else None,
            audit=audit, targets={name: TargetPolicy.parse(name, target) for name, target in targets.items()},
        )
