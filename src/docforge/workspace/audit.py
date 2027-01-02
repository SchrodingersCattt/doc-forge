"""Resolve audit evidence against the same scientific versions used by compilation."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts import Digest, ResourceRef, parse_ref, version_id
from ..data import KEYED_FORMATS, DataError, DataResolver, load_lock, load_registry
from ..data.formats import table_delimiter
from ..obligations import AuditPolicy, EvidenceError, EvidenceResolver, FileEvidenceResolver, ReceiptStore, load_policy
from ..obligations.resolver import ArtifactEntry, artifact_name
from ..pipeline.models import PipelineSpec, confined_path
from .inputs import WorkspaceInputs
from .policy import ScientificPolicy


MAPPING_MISMATCH = "audit evidence differs from the materialized scientific data"
VERSION_SCHEMA = "docforge.audit.scientific-evidence.v1"


@dataclass(frozen=True)
class WorkspaceAudit:
    """Policy, evidence snapshot and receipt store from one scientific workspace spec."""

    policy: AuditPolicy
    resolver: EvidenceResolver
    store: ReceiptStore


class _ScientificEvidenceResolver(FileEvidenceResolver):
    def __init__(
        self, root: Path, settings: ScientificPolicy, *, data: DataResolver | None = None,
        mode: str = "pinned", inputs: WorkspaceInputs | None = None,
    ) -> None:
        assert settings.audit is not None
        path = confined_path(root, settings.audit.artifacts, allow_missing=False)
        super().__init__(root, self._read_map(path))
        self._settings = settings
        self._data = data if data is not None else DataResolver(
            root, load_registry(root, settings.registry), load_lock(root, settings.lock), mode=mode,
        )
        self._inputs = inputs
        self._scientific_versions: dict[str, Digest | None] = {}
        self._positions = {entry.ref: index for index, entry in enumerate(self.entries())}
        if inputs is not None:
            inputs.protected_paths.update(entry.path for entry in self.entries())

    def fresh(self) -> FileEvidenceResolver:
        try:
            return type(self)(self.workspace, self._settings, mode=self._data.mode)
        except (OSError, ValueError, RuntimeError):
            # An unreadable declaration must not fall back to usable file-only evidence.
            return FileEvidenceResolver(self.workspace, {})

    def _load(self, entry: ArtifactEntry) -> Any:
        if entry.ref in self._scientific_versions:
            return super()._load(entry)
        ref = parse_ref(entry.ref)
        artifact = self._data.registry.find(ref.id) if ref.kind == "data" else None
        if self._inputs is not None:
            self._inputs.add(f"audit-resource.{self._positions[entry.ref]}", entry.path)
            if artifact is not None:
                self._inputs.data(artifact.id)
        content = super()._load(entry)
        version = None
        if artifact is not None:
            try:
                current = self._data.resolve_table(ref) if artifact.format in KEYED_FORMATS else self._data.resolve(ref)
            except DataError:
                raise EvidenceError("audit evidence could not resolve against the scientific data snapshot") from None
            if self._digests[entry.ref] != current.payload_digest:
                raise EvidenceError(MAPPING_MISMATCH)
            if entry.format != "file" and not (
                (entry.format == artifact.format == "json")
                or (entry.format == "csv" and artifact.format == "table" and table_delimiter(artifact.path) == ",")
            ):
                raise EvidenceError(MAPPING_MISMATCH + " decoding")
            version = current.version
        self._scientific_versions[entry.ref] = version
        return content

    def digest(self, ref: ResourceRef) -> Digest:
        mapped_version = super().digest(ref)
        scientific_version = self._scientific_versions[artifact_name(ref)]
        if scientific_version is None:
            return mapped_version
        return version_id(mapped_version, provenance_digest=scientific_version, schema=VERSION_SCHEMA)


def _workspace_audit(
    root: Path, settings: ScientificPolicy, *, data: DataResolver | None = None, inputs: WorkspaceInputs | None = None,
) -> WorkspaceAudit:
    if settings.audit is None:
        raise ValueError("the scientific workspace specification declares no audit policy")
    definition = settings.audit
    if inputs is not None:
        inputs.add("audit-policy", definition.policy)
        inputs.add("audit-artifact-map", definition.artifacts)
        inputs.add("audit-receipts", definition.receipts, directory=True)
    policy = load_policy(confined_path(root, definition.policy, allow_missing=False))
    return WorkspaceAudit(
        policy, _ScientificEvidenceResolver(root, settings, data=data, inputs=inputs), ReceiptStore(root, definition.receipts),
    )


def load_workspace_audit(workspace: Path | str, spec: PipelineSpec | None = None) -> WorkspaceAudit:
    """Open the audit named in the pipeline spec against its accepted data lock.

    Pass the policy, resolver and store to the ordinary audit functions. Call
    again after changing the declaration or accepting a new data version.
    """
    from ..compile import load_spec

    root = Path(workspace).resolve()
    declaration = spec if spec is not None else load_spec(root)
    if "scientific" not in declaration.policy:
        raise ValueError("workspace audit needs policy.scientific in the pipeline specification")
    return _workspace_audit(root, ScientificPolicy.from_spec(declaration))
