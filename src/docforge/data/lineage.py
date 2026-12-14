"""Provenance lineage of registered artifacts, and the usage records that name their consumers.

The lineage graph is built from the receipts of registered artifacts: each
receipt input that is a registered ``data:`` artifact is an edge from that
artifact to the receipt's output.  Nothing else is inferred.  An artifact
without a receipt is a root whose provenance is unknown; an input the
receipt names but the registry does not hold is reported as unregistered.

``trace(ref)`` walks upstream, ``impact(ref, usage)`` downstream.  Consumers
outside the data layer (figures, document occurrences) are known only from
*usage records* (schema ``docforge.usage.v1``) that the binding and figure
packages write: ``{"consumer": <ref text>, "uses": [<data ref>, ...]}``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..contracts import Digest, ResourceRef, is_digest, parse_ref
from ..pipeline.models import confined_path
from ..publish import publish_file, staged_output
from .errors import DataError, loads_strict
from .observe import Observation, Observations, matches_input
from .registry import DataRegistry
from .selectors import selectors_overlap


USAGE_SCHEMA = "docforge.usage.v1"


# --- usage records -------------------------------------------------------------

@dataclass(frozen=True)
class UsageRecord:
    """One consumer and the data references it uses.

    ``consumer`` is ``ResourceRef`` text of any kind, typically
    ``figure:<id>[/panel]`` or an occurrence ``occurrence:<doc>/<anchor>``.
    ``uses`` are ``data:`` references; a pinned ``@version`` records which
    version the consumer was built from, and a selector narrows the use.
    """

    consumer: str
    uses: tuple[str, ...]

    def __post_init__(self) -> None:
        try:
            consumer = str(parse_ref(self.consumer))
            if isinstance(self.uses, (str, bytes)) or not isinstance(self.uses, (list, tuple)) or not self.uses:
                raise ValueError(f"usage record {consumer}: uses must be a non-empty list of data references")
            uses = tuple(str(parse_ref(item)) for item in self.uses)
        except ValueError as exc:
            if isinstance(exc, DataError):
                raise
            raise DataError("data.usage_invalid", str(exc)) from exc
        for item in uses:
            if ResourceRef.parse(item).kind != "data":
                raise DataError("data.usage_invalid", f"usage record {consumer}: {item} is not a data reference")
        if len(set(uses)) != len(uses):
            raise DataError("data.usage_invalid", f"usage record {consumer} lists a data reference twice")
        object.__setattr__(self, "consumer", consumer)
        object.__setattr__(self, "uses", uses)

    def to_dict(self) -> dict[str, Any]:
        return {"consumer": self.consumer, "uses": list(self.uses)}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "UsageRecord":
        if not isinstance(value, Mapping) or set(value) != {"consumer", "uses"}:
            raise DataError("data.usage_invalid", "a usage record has exactly the fields 'consumer' and 'uses'")
        return cls(value["consumer"], value["uses"])


@dataclass(frozen=True)
class UsageSet:
    """The content of one ``docforge.usage.v1`` file."""

    records: tuple[UsageRecord, ...] = ()

    def __post_init__(self) -> None:
        records = tuple(self.records)
        for item in records:
            if not isinstance(item, UsageRecord):
                raise DataError("data.usage_invalid", f"usage records must be UsageRecord, got {type(item).__name__}")
        object.__setattr__(self, "records", records)

    def to_dict(self) -> dict[str, Any]:
        return {"schema": USAGE_SCHEMA, "records": [item.to_dict() for item in self.records]}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "UsageSet":
        if not isinstance(value, Mapping) or value.get("schema") != USAGE_SCHEMA:
            schema = value.get("schema") if isinstance(value, Mapping) else None
            raise DataError("data.usage_invalid", f"unsupported usage schema: {schema!r} (expected {USAGE_SCHEMA})")
        if set(value) != {"schema", "records"} or not isinstance(value["records"], list):
            raise DataError("data.usage_invalid", "a usage file has exactly 'schema' and a 'records' list")
        return cls(tuple(UsageRecord.from_dict(item) for item in value["records"]))


def read_usage(workspace: str | os.PathLike[str], path: str | os.PathLike[str]) -> UsageSet:
    """Read the usage file at workspace-relative *path*."""

    try:
        location = confined_path(Path(workspace), path, allow_missing=False)
    except FileNotFoundError:
        raise FileNotFoundError(f"usage file not found in the workspace: {path}") from None
    except ValueError as exc:
        raise DataError("data.path", f"usage file path is not usable: {exc}") from exc
    try:
        value = loads_strict(location.read_bytes())
    except ValueError as exc:
        raise DataError("data.usage_invalid", f"usage file {path} is not valid JSON: {exc}") from exc
    try:
        return UsageSet.from_dict(value)
    except DataError as exc:
        raise DataError(exc.code, f"usage file {path}: {exc}") from exc


def write_usage(workspace: str | os.PathLike[str], usage: UsageSet, path: str | os.PathLike[str]) -> Path:
    """Write *usage* at workspace-relative *path* (staged, read back, replaced atomically)."""

    try:
        destination = confined_path(Path(workspace), path)
    except ValueError as exc:
        raise DataError("data.path", f"usage file path is not usable: {exc}") from exc
    payload = (json.dumps(usage.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    def verify(staged: Path) -> None:
        if UsageSet.from_dict(loads_strict(staged.read_bytes())) != usage:
            raise DataError("data.usage_invalid", f"usage file {path} did not read back as written")

    with staged_output(destination) as staged:
        staged.write_bytes(payload)
        publish_file(staged, destination, verify=verify, overwrite=True)
    return destination


# --- the graph -------------------------------------------------------------------

@dataclass(frozen=True)
class TraceInput:
    """One input of a receipt.

    ``artifact`` is the registered artifact id, or ``""`` when the input is
    not registered (then ``ref`` holds the reference the receipt names, or
    ``path`` the workspace-relative path of an unregistered file).
    ``digest`` is what the producer read.  ``current`` says whether that is
    verified against the current workspace. A recorded local file that is
    missing or mismatched yields ``False``. Archived input with no local
    declaration yields ``None``.
    """

    role: str
    digest: Digest
    artifact: str = ""
    ref: str = ""
    path: str = ""
    current: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role, "digest": self.digest, "artifact": self.artifact or None, "ref": self.ref or None,
            "path": self.path or None, "registered": bool(self.artifact), "current": self.current,
        }


@dataclass(frozen=True)
class TraceHop:
    """One artifact on a lineage path and how it came to be.

    ``state`` is ``present`` or ``missing``.  ``evidence`` is the receipt's
    level, ``unknown`` when there is no receipt, ``unavailable`` when the
    payload is missing so the receipt cannot be checked.  ``note`` says
    plainly what is not known.
    """

    artifact: str
    path: str
    state: str
    evidence: str
    receipt_kind: str = ""
    receipt_digest: Digest | None = None
    actor: Mapping[str, str] | None = None
    parameters: Mapping[str, Any] | None = None
    payload_digest: Digest | None = None
    version: Digest | None = None
    inputs: tuple[TraceInput, ...] = ()
    note: str = ""

    @property
    def outdated(self) -> bool:
        """True when an input this artifact was produced from has changed since."""

        return any(item.current is False for item in self.inputs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact": self.artifact, "path": self.path, "state": self.state, "evidence": self.evidence,
            "receipt_kind": self.receipt_kind or None, "receipt_digest": self.receipt_digest,
            "actor": dict(self.actor) if self.actor else None,
            "parameters": self.parameters, "payload_digest": self.payload_digest, "version": self.version,
            "inputs": [item.to_dict() for item in self.inputs], "outdated": self.outdated, "note": self.note or None,
        }


class Lineage:
    """The provenance graph of one workspace, built once from the current files and receipts."""

    def __init__(self, workspace: str | os.PathLike[str], registry: DataRegistry) -> None:
        self.registry = registry
        self._snapshot = Observations(workspace, registry)
        self._observations = {artifact.id: self._snapshot.get(artifact.id) for artifact in registry.artifacts}
        self._hops: dict[str, TraceHop] = {}
        for artifact_id, observation in self._observations.items():
            if observation.state != "corrupt":
                self._hops[artifact_id] = self._hop(observation)
        self._check_cycles()

    def _hop(self, observation: Observation) -> TraceHop:
        artifact = observation.artifact
        base = {"artifact": artifact.id, "path": artifact.path}
        if observation.state == "missing":
            return TraceHop(
                **base, state="missing", evidence="unavailable",
                note="payload file is missing; its receipt cannot be checked against it",
            )
        receipt = observation.receipt
        common = {"payload_digest": observation.payload_digest, "version": observation.version}
        if receipt is None:
            return TraceHop(
                **base, state="present", evidence="unknown", note="no receipt: provenance unknown", **common,
            )
        inputs: list[TraceInput] = []
        for binding in receipt.inputs:
            ref = ResourceRef.parse(binding.ref)
            if ref.kind == "data" and not ref.part and self.registry.find(ref.id) is not None:
                inputs.append(TraceInput(
                    binding.role, binding.digest, artifact=ref.id, ref=binding.ref,
                    current=matches_input(binding, self._observations[ref.id]),
                ))
            else:
                inputs.append(TraceInput(binding.role, binding.digest, ref=binding.ref))
        inputs.extend(
            TraceInput(item.role, item.digest, path=item.path, current=self._snapshot.matches_local_file(item))
            for item in observation.local_files
        )
        extra = receipt.parameters.get("unregistered_inputs")
        if not observation.local_files and isinstance(extra, dict):
            for path, digest in sorted(extra.items()):
                if isinstance(path, str) and is_digest(digest):
                    inputs.append(TraceInput("input", digest, path=path))
        return TraceHop(
            **base, state="present", evidence=receipt.evidence, receipt_kind=receipt.kind,
            receipt_digest=receipt.digest, actor=receipt.actor.to_dict(), parameters=receipt.parameters,
            inputs=tuple(inputs), **common,
        )

    def _node(self, artifact_id: str) -> TraceHop:
        observation = self._observations[artifact_id]
        if observation.state == "corrupt":
            assert observation.error is not None
            raise observation.error
        return self._hops[artifact_id]

    def _upstream(self, artifact_id: str) -> tuple[str, ...]:
        hop = self._hops.get(artifact_id)
        return tuple(item.artifact for item in hop.inputs if item.artifact and item.current is True) if hop else ()

    def _check_cycles(self) -> None:
        state: dict[str, int] = {}
        stack: list[str] = []

        def visit(node: str) -> None:
            state[node] = 1
            stack.append(node)
            for parent in self._upstream(node):
                if state.get(parent) == 1:
                    cycle = stack[stack.index(parent):] + [parent]
                    raise DataError(
                        "data.lineage_cycle",
                        f"receipts form a cycle: {' <- '.join('data:' + item for item in cycle)}",
                        details={"artifacts": cycle},
                    )
                if parent not in state:
                    visit(parent)
            stack.pop()
            state[node] = 2

        for node in sorted(self._hops):
            if node not in state:
                visit(node)

    def _target(self, ref: ResourceRef | str) -> ResourceRef:
        ref = parse_ref(ref)
        if ref.kind != "data" or ref.part:
            raise DataError("data.ref_kind", f"{ref} is not a reference to a data artifact")
        self.registry.get(ref.id)
        if ref.version and self._observations[ref.id].version != ref.version:
            raise DataError("data.version_mismatch", f"{ref}: requested version is unavailable", artifact=ref.id)
        return ref

    def trace(self, ref: ResourceRef | str) -> "Trace":
        """The upstream lineage of the queried version, nearest first."""

        target = self._target(ref)
        hops: list[TraceHop] = []
        seen: set[str] = set()
        unavailable: set[tuple[str, str]] = set()
        queue = [target.id]
        while queue:
            current = queue.pop(0)
            if current in seen:
                continue
            seen.add(current)
            hop = self._node(current)
            hops.append(hop)
            for item in hop.inputs:
                if not item.artifact:
                    continue
                if item.current:
                    queue.append(item.artifact)
                elif (item.ref, item.digest) not in unavailable:
                    unavailable.add((item.ref, item.digest))
                    hops.append(TraceHop(
                        item.artifact, self.registry.get(item.artifact).path, "unavailable", "unavailable",
                        payload_digest=item.digest, version=ResourceRef.parse(item.ref).version or None,
                        note="the recorded input version is unavailable in this workspace",
                    ))
        return Trace(str(target), tuple(hops))

    def impact(self, ref: ResourceRef | str, usage: Iterable["UsageSet | UsageRecord"] = ()) -> "Impact":
        """Everything downstream of *ref*: derived artifacts and recorded consumers.

        A derived artifact is reached through receipt inputs; it is
        ``outdated`` when the input digest its receipt recorded is no longer
        the input's current payload digest.  A consumer is a usage record
        that uses the artifact (with an overlapping selector when *ref* has
        a selector) or any derived artifact.  A consumer whose use pins a
        version other than the artifact's current version is ``outdated``.
        """

        target = self._target(ref)
        self._node(target.id)
        derived: list[DerivedArtifact] = []
        depth = {target.id: 0}
        queue = [target.id]
        while queue:
            upstream = queue.pop(0)
            for artifact_id in sorted(self._hops):
                hop = self._hops[artifact_id]
                links = [item for item in hop.inputs if item.artifact == upstream]
                if not links or artifact_id in depth:
                    continue
                self._node(artifact_id)
                depth[artifact_id] = depth[upstream] + 1
                derived.append(DerivedArtifact(
                    artifact_id, upstream, hop.receipt_kind, hop.evidence, depth[artifact_id],
                    bool(self._snapshot.stale_dependency(artifact_id)),
                ))
                queue.append(artifact_id)
        records: list[UsageRecord] = []
        for item in usage:
            if isinstance(item, UsageSet):
                records.extend(item.records)
            elif isinstance(item, UsageRecord):
                records.append(item)
            else:
                raise TypeError(f"usage must be UsageSet or UsageRecord items, got {type(item).__name__}")
        consumers: list[Consumer] = []
        for record in records:
            for text in record.uses:
                use = ResourceRef.parse(text)
                if use.id not in depth:
                    continue
                if use.id == target.id and target.selector and use.selector:
                    if not selectors_overlap(self.registry.get(use.id).format, target.selector, use.selector):
                        continue
                observation = self._observations.get(use.id)
                current_version = observation.version if observation is not None else None
                outdated = bool(self._snapshot.stale_dependency(use.id)) or (bool(use.version) and use.version != current_version)
                consumers.append(Consumer(record.consumer, text, use.id, outdated))
        return Impact(str(target), tuple(derived), tuple(consumers))


@dataclass(frozen=True)
class Trace:
    """``trace`` result: ``hops[0]`` is the traced artifact, then its inputs breadth-first."""

    ref: str
    hops: tuple[TraceHop, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"ref": self.ref, "hops": [item.to_dict() for item in self.hops]}


@dataclass(frozen=True)
class DerivedArtifact:
    """An artifact produced, directly or through others, from the queried one."""

    id: str
    via: str
    receipt_kind: str
    evidence: str
    depth: int
    outdated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "via": self.via, "receipt_kind": self.receipt_kind, "evidence": self.evidence,
            "depth": self.depth, "outdated": self.outdated,
        }


@dataclass(frozen=True)
class Consumer:
    """A usage-record consumer of the queried artifact or of something derived from it."""

    consumer: str
    use: str
    artifact: str
    outdated: bool

    def to_dict(self) -> dict[str, Any]:
        return {"consumer": self.consumer, "use": self.use, "artifact": self.artifact, "outdated": self.outdated}


@dataclass(frozen=True)
class Impact:
    """``impact`` result."""

    ref: str
    derived: tuple[DerivedArtifact, ...]
    consumers: tuple[Consumer, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref, "derived": [item.to_dict() for item in self.derived],
            "consumers": [item.to_dict() for item in self.consumers],
        }


def trace(workspace: str | os.PathLike[str], registry: DataRegistry, ref: ResourceRef | str) -> Trace:
    """``Lineage(workspace, registry).trace(ref)``."""

    return Lineage(workspace, registry).trace(ref)


def impact(
    workspace: str | os.PathLike[str], registry: DataRegistry, ref: ResourceRef | str,
    usage: Iterable[UsageSet | UsageRecord] = (),
) -> Impact:
    """``Lineage(workspace, registry).impact(ref, usage)``."""

    return Lineage(workspace, registry).impact(ref, usage)


__all__ = [
    "USAGE_SCHEMA", "Consumer", "DerivedArtifact", "Impact", "Lineage", "Trace", "TraceHop", "TraceInput",
    "UsageRecord", "UsageSet", "impact", "read_usage", "trace", "write_usage",
]
