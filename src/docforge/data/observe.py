"""Read one registered artifact as it is on disk now: bytes, receipt and version.

The lock, the resolver, lineage and the producer helpers all need the same
facts about an artifact's current state, and they must agree on them, so
they are computed here once.  The payload is read once and its digest is
taken from those same bytes before they are parsed, so the digest and the
parsed content always describe one byte string.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts import Binding, Digest, Receipt, ResourceRef, digest_bytes, read_receipt, version_id
from ..pipeline.models import confined_path
from .errors import DataError
from .formats import parse_payload
from .model import DataArtifact
from .registry import DataRegistry


@dataclass(frozen=True)
class Observation:
    """The current state of one registered artifact.

    ``error`` is set when the artifact cannot be used at all: its payload is
    missing (``data.missing``), unreadable as its format (``data.corrupt``),
    or its receipt is missing, does not verify against its own digest
    (``data.receipt_invalid``) or does not record these payload bytes as an
    output (``data.receipt_mismatch``).  Then ``state`` is ``missing`` or
    ``corrupt``; otherwise it is ``present`` and ``version`` is set.
    ``content`` is the parsed payload when parsing was asked for.
    """

    artifact: DataArtifact
    state: str
    payload_digest: Digest | None = None
    size: int | None = None
    receipt: Receipt | None = None
    receipt_digest: Digest | None = None
    version: Digest | None = None
    content: Any = None
    error: DataError | None = None


def _binds_payload(receipt: Receipt, artifact_id: str, payload_digest: Digest) -> bool:
    for binding in receipt.outputs:
        ref = ResourceRef.parse(binding.ref)
        if ref.kind == "data" and ref.id == artifact_id and not ref.part and binding.digest == payload_digest:
            return True
    return False


def observe(workspace: str | os.PathLike[str], artifact: DataArtifact, *, parse: bool = True) -> Observation:
    """Observe *artifact* in *workspace*.

    A registry path that leaves the workspace or passes through a link
    raises ``DataError`` (``data.path``); that is a broken declaration, not a
    state of the data.  A receipt counts as the artifact's provenance only if
    it verifies and binds ``data:<id>`` with the current payload digest as an
    output: a receipt written for other bytes describes other bytes.
    """

    label = f"data:{artifact.id}"
    try:
        location = confined_path(Path(workspace), artifact.path, allow_missing=False)
    except FileNotFoundError:
        error = DataError(
            "data.missing", f"{label}: payload {artifact.path} does not exist", artifact=artifact.id,
            details={"path": artifact.path},
        )
        return Observation(artifact, "missing", error=error)
    except ValueError as exc:
        raise DataError("data.path", f"{label}: payload path is not usable: {exc}", artifact=artifact.id) from exc
    if not location.is_file():
        error = DataError(
            "data.corrupt", f"{label}: payload {artifact.path} is not a regular file", artifact=artifact.id,
            details={"path": artifact.path},
        )
        return Observation(artifact, "corrupt", error=error)
    payload = location.read_bytes()
    payload_digest = digest_bytes(payload)
    base = {"payload_digest": payload_digest, "size": len(payload)}
    content = None
    if parse:
        try:
            content = parse_payload(artifact, payload)
        except DataError as exc:
            if exc.code != "data.corrupt":
                raise
            return Observation(artifact, "corrupt", error=exc, **base)
    receipt: Receipt | None = None
    if artifact.receipt:
        try:
            receipt = read_receipt(workspace, artifact.receipt)
        except FileNotFoundError:
            error = DataError(
                "data.receipt_invalid", f"{label}: receipt {artifact.receipt} does not exist", artifact=artifact.id,
                details={"receipt": artifact.receipt},
            )
            return Observation(artifact, "corrupt", error=error, **base)
        except ValueError as exc:
            error = DataError(
                "data.receipt_invalid", f"{label}: receipt {artifact.receipt} does not verify: {exc}",
                artifact=artifact.id, details={"receipt": artifact.receipt},
            )
            return Observation(artifact, "corrupt", error=error, **base)
        if not _binds_payload(receipt, artifact.id, payload_digest):
            error = DataError(
                "data.receipt_mismatch",
                f"{label}: receipt {artifact.receipt} does not record the current bytes of {artifact.path} as an "
                "output; the payload changed after the receipt was written",
                artifact=artifact.id, details={"receipt": artifact.receipt},
            )
            return Observation(artifact, "corrupt", error=error, **base)
    receipt_digest = receipt.digest if receipt is not None else None
    version = version_id(payload_digest, provenance_digest=receipt_digest, schema=artifact.version_schema())
    return Observation(
        artifact, "present", receipt=receipt, receipt_digest=receipt_digest, version=version, content=content, **base,
    )


def matches_input(binding: Binding, observation: Observation) -> bool:
    """Match the producer's bytes and, when provided, its complete input version."""
    ref = ResourceRef.parse(binding.ref)
    return (
        observation.state == "present" and observation.payload_digest == binding.digest
        and (not ref.version or ref.version == observation.version)
    )


class Observations:
    """Read each materialized dependency once during a resolution or lock check."""

    def __init__(self, workspace: str | os.PathLike[str], registry: DataRegistry) -> None:
        self.workspace = workspace
        self.artifacts = {artifact.id: artifact for artifact in registry.artifacts}
        self._read: dict[str, Observation] = {}
        self._problems: dict[str, str] = {}

    def get(self, artifact_id: str) -> Observation:
        if artifact_id not in self._read:
            self._read[artifact_id] = observe(self.workspace, self.artifacts[artifact_id])
        return self._read[artifact_id]

    def stale_dependency(self, artifact_id: str, visiting: tuple[str, ...] = ()) -> str:
        """First mismatched materialized input, including transitive dependencies."""
        if artifact_id in self._problems:
            return self._problems[artifact_id]
        if artifact_id in visiting:
            cycle = (*visiting[visiting.index(artifact_id):], artifact_id)
            return "cyclic dependencies " + " -> ".join(cycle)
        receipt = self.get(artifact_id).receipt
        problem = ""
        for binding in receipt.inputs if receipt else ():
            ref = ResourceRef.parse(binding.ref)
            if ref.kind != "data" or ref.part:
                continue
            if ref.id not in self.artifacts:
                # A local producer bound a registered input. An imported
                # receipt may instead refer to observations archived elsewhere.
                if receipt.actor.id == "docforge.data.recorded_run":
                    problem = str(ref)
                    break
                continue
            if not matches_input(binding, self.get(ref.id)):
                problem = str(ref)
                break
            problem = self.stale_dependency(ref.id, (*visiting, artifact_id))
            if problem:
                break
        self._problems[artifact_id] = problem
        return problem


__all__ = ["Observation", "Observations", "matches_input", "observe"]
