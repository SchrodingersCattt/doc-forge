"""Thin producer helpers: record provenance when the analysis runs.

``recorded_run`` wraps one analysis step.  The step declares what it reads
(``run.input``) and hands its results to ``run.write_json`` /
``run.write_table``.  Only when the step finishes without an exception are
the output files, one ``recorded`` receipt per output and the registry
entries written.  ``import_artifact`` registers a file that already exists
with an ``imported`` receipt.

These helpers record what they are told and what they observe.  A receipt
from ``recorded_run`` lists the inputs the step declared; a file the Python
code reads without declaring it is not detected.  This is workflow
separation, not a sandbox.
"""

from __future__ import annotations

import csv
import io
import json
import os
import platform
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from ..contracts import (
    Actor,
    Binding,
    Digest,
    Receipt,
    ResourceRef,
    canonical_json,
    digest_bytes,
    digest_file,
    portable_path,
    validate_id,
)
from ..pipeline.models import confined_path
from ..publish import publish_files, staging_path
from .errors import DataError, single_line
from .formats import parse_payload, table_delimiter
from .model import DataArtifact
from .observe import RECORDED_RUN_ACTOR, matches_input, observe
from .operations import OperationDescription, describe_script
from .registry import DEFAULT_REGISTRY, _WRITER_LOCK, DataRegistry, _registry_writer, _staged_registry, load_registry


RECEIPT_SUFFIX = ".receipt.json"
_REGISTRY_FIELDS = frozenset({"role", "description", "units"})


def _version() -> str:
    from .. import __version__

    return str(__version__)


def receipt_path_for(payload_path: str) -> str:
    """Where the helpers put the receipt of a payload: ``<payload path>.receipt.json``."""

    return f"{payload_path}{RECEIPT_SUFFIX}"


def _confine(workspace: Path, relative: str | os.PathLike[str], *, label: str, must_exist: bool = False) -> tuple[str, Path]:
    try:
        portable = portable_path(relative, label=label)
        return portable, confined_path(workspace, portable, allow_missing=not must_exist)
    except FileNotFoundError:
        raise FileNotFoundError(f"{label} does not exist in the workspace: {relative}") from None
    except ValueError as exc:
        raise DataError("data.path", f"{label} is not usable: {exc}") from exc


def _artifact(artifact_id: str, path: str, data_format: str, key: Sequence[str], fields: Mapping[str, Any], receipt: str) -> DataArtifact:
    unknown = sorted(name for name in fields if name not in _REGISTRY_FIELDS)
    if unknown:
        raise DataError(
            "data.registry_invalid",
            f"data artifact {artifact_id}: unknown registry field(s) {', '.join(unknown)} "
            f"(allowed: {', '.join(sorted(_REGISTRY_FIELDS))})",
            artifact=str(artifact_id),
        )
    return DataArtifact(id=artifact_id, path=path, format=data_format, key=tuple(key), receipt=receipt, **fields)


def _check_destination(workspace: Path, registry: DataRegistry, artifact: DataArtifact, path: Path, relative: str) -> None:
    """Refuse to overwrite a file the artifact does not already own."""

    owner = registry.find_path(relative)
    if owner is not None and owner.id != artifact.id:
        raise DataError(
            "data.path", f"{relative} is the payload of data:{owner.id}, not of data:{artifact.id}", artifact=artifact.id,
        )
    for other in registry.artifacts:
        if other.receipt == relative and other.id != artifact.id:
            raise DataError(
                "data.path", f"{relative} is the receipt of data:{other.id}", artifact=artifact.id,
            )
    if path.exists() and owner is None and not any(item.receipt == relative for item in registry.artifacts):
        raise DataError(
            "data.path",
            f"{relative} exists and is not registered to data:{artifact.id}; refusing to overwrite it",
            artifact=artifact.id,
        )


def _encode_json(artifact_id: str, payload: Any) -> bytes:
    try:
        canonical_json(payload)  # strict check with the JSON path of any offending value
    except (TypeError, ValueError) as exc:
        raise DataError("data.payload_invalid", f"data:{artifact_id}: payload is not strict JSON data: {exc}", artifact=artifact_id) from exc
    return (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _cell_text(artifact_id: str, column: str, value: Any, *, is_key: bool) -> tuple[str, Any]:
    """Text written for one cell and the value the table loader must read back from it."""

    where = f"data:{artifact_id}: column {column!r}"
    if is_key:
        if not isinstance(value, str) or not value:
            raise DataError("data.payload_invalid", f"{where}: key cells must be non-empty text, got {value!r}", artifact=artifact_id)
        return value, value
    if value is None:
        return "", None
    if isinstance(value, bool):
        raise DataError(
            "data.payload_invalid", f"{where}: a table cell cannot hold a boolean (it would read back as text)",
            artifact=artifact_id,
        )
    if isinstance(value, int):
        return str(value), value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise DataError("data.payload_invalid", f"{where}: {value!r} is not a finite number", artifact=artifact_id)
        # repr is the shortest text that reads back as the same float; it
        # always has a '.' or an exponent, so the loader reads a Decimal.
        text = repr(value)
        return text, Decimal(text)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise DataError("data.payload_invalid", f"{where}: {value} is not a finite number", artifact=artifact_id)
        text = str(value)
        return text, value
    if isinstance(value, str):
        return value, value
    raise DataError(
        "data.payload_invalid", f"{where}: unsupported cell type {type(value).__name__}", artifact=artifact_id,
    )


def _encode_table(artifact: DataArtifact, rows: Sequence[Mapping[str, Any]], columns: Sequence[str] | None) -> bytes:
    if isinstance(rows, (str, bytes, Mapping)) or not isinstance(rows, Sequence):
        raise DataError("data.payload_invalid", f"data:{artifact.id}: rows must be a list of mappings", artifact=artifact.id)
    if columns is None:
        if not rows:
            raise DataError(
                "data.payload_invalid", f"data:{artifact.id}: give columns= for a table without rows", artifact=artifact.id,
            )
        columns = list(rows[0])
    columns = [str(name) for name in columns]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=table_delimiter(artifact.path), lineterminator="\n", strict=True)
    writer.writerow(columns)
    expected: list[tuple[Any, ...]] = []
    for number, row in enumerate(rows, start=1):
        if not isinstance(row, Mapping) or set(row) != set(columns):
            raise DataError(
                "data.payload_invalid", f"data:{artifact.id}: row {number} must have exactly the columns {', '.join(columns)}",
                artifact=artifact.id,
            )
        cells = [_cell_text(artifact.id, name, row[name], is_key=name in artifact.key) for name in columns]
        writer.writerow([text for text, _ in cells])
        expected.append(tuple(value for _, value in cells))
    payload = buffer.getvalue().encode("utf-8")
    table = parse_payload(artifact, payload)
    for number, (want, got) in enumerate(zip(expected, table.rows), start=1):
        for name, left, right in zip(columns, want, got):
            if left != right or type(left) is not type(right):
                raise DataError(
                    "data.payload_invalid",
                    f"data:{artifact.id}: row {number}, column {name!r}: {left!r} would read back as {right!r}; "
                    "write numbers as numbers and avoid text that looks like a number or is empty",
                    artifact=artifact.id,
                )
    return payload


@dataclass(frozen=True)
class _Output:
    artifact: DataArtifact
    payload: bytes


class RecordedRun:
    """The handle ``recorded_run`` yields; see there."""

    def __init__(self, workspace: Path, registry: DataRegistry, run_id: str) -> None:
        self._workspace = workspace
        self._registry = registry
        self._run_id = run_id
        self._inputs: list[Binding] = []
        self._unregistered: dict[str, Digest] = {}
        self._input_paths: set[str] = set()
        self._outputs: dict[str, _Output] = {}

    def input(self, source: ResourceRef | str | os.PathLike[str], *, role: str = "input") -> Digest:
        """Declare that the step reads *source*, and return the digest of its bytes now.

        *source* is a ``data:`` reference (text or ``ResourceRef``) or a
        workspace-relative path.  A path that is a registered payload is
        recorded as that artifact's reference.  A registered artifact must be
        present and not corrupt; its binding pins the version that was read.
        Any other file inside the workspace is recorded by path and digest
        as an unregistered input.
        """

        validate_id(role, label="input role")
        version = ""
        if isinstance(source, ResourceRef) or (isinstance(source, str) and source.startswith("data:")):
            ref = source if isinstance(source, ResourceRef) else ResourceRef.parse(source)
            if ref.kind != "data" or ref.part or ref.selector:
                raise DataError("data.ref_kind", f"run input {ref} must name a whole data artifact")
            artifact = self._registry.get(ref.id)
            version = ref.version
        else:
            relative, location = _confine(self._workspace, source, label="run input", must_exist=True)
            artifact = self._registry.find_path(relative)
            if artifact is None:
                if not location.is_file():
                    raise DataError("data.path", f"run input {relative} is not a regular file")
                if relative in self._unregistered:
                    raise DataError("data.path", f"run input {relative} is declared twice")
                digest = digest_file(location)
                self._unregistered[relative] = digest
                self._input_paths.add(relative)
                return digest
        observation = observe(self._workspace, artifact)
        if observation.error is not None:
            raise observation.error
        if version and version != observation.version:
            raise DataError(
                "data.version_mismatch", f"input data:{artifact.id} requested {version}, observed {observation.version}",
                artifact=artifact.id,
            )
        binding = Binding(role, str(ResourceRef("data", artifact.id, version=observation.version)), observation.payload_digest)
        if any(item.ref == binding.ref for item in self._inputs):
            raise DataError("data.path", f"run input data:{artifact.id} is declared twice", artifact=artifact.id)
        self._inputs.append(binding)
        self._input_paths.add(artifact.path)
        return observation.payload_digest

    def _verify_inputs(self, registry: DataRegistry) -> None:
        for relative, digest in self._unregistered.items():
            location = confined_path(self._workspace, relative)
            if registry.find_path(relative) is not None or not location.is_file() or digest_file(location) != digest:
                raise DataError("data.input_changed", f"run {self._run_id}: input {relative} changed during the run")
        for binding in self._inputs:
            ref = ResourceRef.parse(binding.ref)
            artifact = registry.find(ref.id)
            if artifact is None or not matches_input(binding, observe(self._workspace, artifact)):
                raise DataError(
                    "data.input_changed", f"run {self._run_id}: input {ref} changed during the run", artifact=ref.id,
                )

    def _add(self, artifact: DataArtifact, payload: bytes) -> str:
        if artifact.id in self._outputs:
            raise DataError("data.path", f"run output data:{artifact.id} is written twice", artifact=artifact.id)
        if any(item.artifact.path == artifact.path for item in self._outputs.values()):
            raise DataError("data.path", f"run output path {artifact.path} is written twice", artifact=artifact.id)
        if artifact.path in self._input_paths:
            raise DataError(
                "data.path", f"run output {artifact.path} is also a declared input of this run", artifact=artifact.id,
            )
        self._outputs[artifact.id] = _Output(artifact, payload)
        return str(artifact.ref)

    def write_json(self, artifact_id: str, relative_path: str, payload: Any, **registry_fields: Any) -> str:
        """Queue a JSON output; returns its reference.  Written only when the run ends cleanly.

        *registry_fields* are ``role``, ``description`` and ``units``.
        """

        relative, _ = _confine(self._workspace, relative_path, label=f"output path of data:{artifact_id}")
        artifact = _artifact(artifact_id, relative, "json", (), registry_fields, receipt_path_for(relative))
        data = _encode_json(artifact.id, payload)
        parse_payload(artifact, data)
        return self._add(artifact, data)

    def write_table(
        self, artifact_id: str, relative_path: str, rows: Sequence[Mapping[str, Any]], *, key: Sequence[str],
        columns: Sequence[str] | None = None, **registry_fields: Any,
    ) -> str:
        """Queue a keyed table output (CSV, or TSV for ``.tsv``/``.tab``); returns its reference.

        Each row is a mapping with exactly the table's columns (``columns``,
        or the keys of the first row in order).  Key cells are non-empty
        text; other cells are numbers, text or ``None`` (empty).  The bytes
        are parsed back before the run may finish, and a cell that would not
        read back as written is refused.
        """

        relative, _ = _confine(self._workspace, relative_path, label=f"output path of data:{artifact_id}")
        if isinstance(key, str):
            key = (key,)
        artifact = _artifact(artifact_id, relative, "table", key, registry_fields, receipt_path_for(relative))
        return self._add(artifact, _encode_table(artifact, rows, columns))


def _code_digests(workspace: Path, code: Sequence[str | os.PathLike[str]]) -> dict[str, Digest]:
    if isinstance(code, (str, bytes)):
        code = (code,)
    digests: dict[str, Digest] = {}
    for item in code:
        relative, location = _confine(workspace, item, label="code file", must_exist=True)
        if not location.is_file():
            raise DataError("data.path", f"code file {relative} is not a regular file")
        digests[relative] = digest_file(location)
    return digests


@contextmanager
def recorded_run(
    workspace: str | os.PathLike[str],
    *,
    id: str,
    kind: str = "data.transform",
    parameters: Mapping[str, Any] | None = None,
    code: Sequence[str | os.PathLike[str]] = (),
    description: OperationDescription | None = None,
    registry: str | os.PathLike[str] = DEFAULT_REGISTRY,
) -> Iterator[RecordedRun]:
    """Run one analysis step and record its provenance when it succeeds.

    ``id`` is the step's logical id; ``kind`` the receipt kind;
    ``parameters`` strict JSON data describing the step's settings; ``code``
    workspace-relative files whose digests identify the code that ran.
    A description optionally annotates that same receipt; it does not declare dependencies.

    On a clean exit, for every queued output: the payload is written at its
    path and a ``recorded`` receipt at ``<path>.receipt.json``, binding the
    declared inputs (with the digests taken when they were declared), that
    one output, and the parameters ``{"run", "arguments", "code", "python",
    "unregistered_inputs"}``; then the registry entries are added or
    replaced. Code digests and complete input versions are checked again
    before publication. A change during the step makes it fail. The accepted data lock is
    never touched.  If the block raises, nothing is written.

    A workspace writer lock serializes publication. The registry joins the
    staged payloads and receipts in the same publish_files rollback operation.
    """

    root = Path(workspace)
    validate_id(id, label="run id")
    validate_id(kind, label="receipt kind")
    arguments = dict(parameters or {})
    try:
        canonical_json(arguments)
    except (TypeError, ValueError) as exc:
        raise DataError("data.payload_invalid", f"run {id}: parameters are not strict JSON data: {exc}") from exc
    code_digests = _code_digests(root, code)
    if description is not None and not isinstance(description, OperationDescription):
        raise DataError("data.operation_description", "description must be an OperationDescription")
    if description is None and len(code_digests) == 1:
        source, expected = next(iter(code_digests.items()))
        if source.endswith(".py"):
            try:
                description = describe_script(root / source, expected=expected)
            except (ValueError, OSError, TypeError):
                # An optional annotation must never break a legacy data run.
                description = None
    annotation = description._receipt_fields(root, code_digests) if description is not None else None
    registry_path = str(registry)
    before = load_registry(root, registry_path)
    run = RecordedRun(root, before, id)
    yield run
    if not run._outputs:
        raise DataError("data.payload_invalid", f"run {id} wrote no outputs; nothing to record")
    receipt_parameters: dict[str, Any] = {
        "run": id, "arguments": arguments, "code": code_digests, "python": platform.python_version(),
        "unregistered_inputs": dict(sorted(run._unregistered.items())),
    }
    if annotation is not None:
        receipt_parameters["operation_description"] = annotation
        receipt_parameters["operation_declaration"] = {**description.to_dict(), **annotation}
    actor = Actor("tool", RECORDED_RUN_ACTOR, _version())
    limitations = ("inputs are the ones the run declared; undeclared reads are not detected",)
    files: list[tuple[DataArtifact, str, bytes]] = []
    for output in run._outputs.values():
        artifact = output.artifact
        receipt = Receipt(
            kind=kind, subject=str(artifact.ref), actor=actor, evidence="recorded", status="pass",
            inputs=tuple(run._inputs), outputs=(Binding("output", str(artifact.ref), digest_bytes(output.payload)),),
            parameters=receipt_parameters, limitations=limitations,
        )
        files.append((artifact, artifact.path, output.payload))
        files.append((artifact, artifact.receipt, _receipt_bytes(receipt)))
    with _registry_writer(root, registry_path) as registry_destination:
        current = load_registry(root, registry_path)
        after = current
        for output in run._outputs.values():
            artifact = output.artifact
            if current.find(artifact.id) != before.find(artifact.id):
                raise DataError(
                    "data.registry_changed", f"data:{artifact.id} was registered or redeclared during run {id}; retry the run",
                    artifact=artifact.id,
                )
            after = after.with_artifact(artifact)

        def verify_inputs() -> None:
            if _code_digests(root, code) != code_digests:
                raise DataError("data.input_changed", f"run {id}: a code file changed during the run")
            run._verify_inputs(current)

        _publish(root, current, after, files, registry_destination, verify_inputs)


def _receipt_bytes(receipt: Receipt) -> bytes:
    return (json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _publish(
    root: Path, before: DataRegistry, after: DataRegistry, files: list[tuple[DataArtifact, str, bytes]],
    registry_destination: Path, verify_inputs: Callable[[], None],
) -> None:
    """Stage the outputs and registry, recheck inputs, and publish in one rollback group."""

    destinations = []
    controls = {registry_destination, root.resolve() / _WRITER_LOCK}
    for artifact, relative, _payload in files:
        _, location = _confine(root, relative, label=f"file of data:{artifact.id}")
        if location in controls or confined_path(root, artifact.path) in controls:
            raise DataError("data.path", f"data:{artifact.id} overlaps a registry control file", artifact=artifact.id)
        _check_destination(root, before, artifact, location, relative)
        destinations.append(location)
    staged: list[Path] = []
    try:
        for (artifact, relative, payload), location in zip(files, destinations):
            path = staging_path(location)
            staged.append(path)
            path.write_bytes(payload)
            if path.read_bytes() != payload:
                raise DataError("data.write_failed", f"{relative} did not read back as written", artifact=artifact.id)
            if relative == artifact.receipt:
                Receipt.from_dict(json.loads(payload.decode("utf-8")))
            else:
                parse_payload(artifact, payload)
        with _staged_registry(after, registry_destination) as registry_stage:
            verify_inputs()
            publish_files([*zip(staged, destinations), (registry_stage, registry_destination)], overwrite=True)
    finally:
        for path in staged:
            if path.exists():
                path.unlink()


def import_artifact(
    workspace: str | os.PathLike[str],
    *,
    id: str,
    path: str | os.PathLike[str],
    format: str,
    key: Sequence[str] = (),
    role: str = "observation",
    description: str = "",
    units: Mapping[str, str] | None = None,
    actor: Actor | None = None,
    note: str = "",
    registry: str | os.PathLike[str] = DEFAULT_REGISTRY,
) -> DataArtifact:
    """Register an existing file with an ``imported`` receipt and return its declaration.

    The file must already be in the workspace and parse as *format*.  The
    receipt (``<path>.receipt.json``) has evidence ``imported`` and status
    ``not_applicable``: it states that these bytes were registered, by
    *actor* (default: this tool), with *note* as a parameter.  It says
    nothing about how the bytes were produced, and it is never a
    ``recorded`` receipt.  The lock is not touched.
    """

    root = Path(workspace)
    relative, location = _confine(root, path, label=f"path of data:{id}", must_exist=True)
    if not location.is_file():
        raise DataError("data.path", f"data:{id}: {relative} is not a regular file", artifact=str(id))
    if isinstance(key, str):
        key = (key,)
    artifact = _artifact(
        id, relative, format, key, {"role": role, "description": description, "units": dict(units or {})},
        receipt_path_for(relative),
    )
    single_line(note, label=f"data:{id}: import note")
    registry_path = str(registry)
    payload = location.read_bytes()
    parse_payload(artifact, payload)
    receipt = Receipt(
        kind="data.import", subject=str(artifact.ref), actor=actor or Actor("tool", "docforge.data.import_artifact", _version()),
        evidence="imported", status="not_applicable",
        outputs=(Binding("output", str(artifact.ref), digest_bytes(payload)),),
        parameters={"note": note} if note else {},
        limitations=("the payload was registered as found; how it was produced is not recorded",),
    )
    def verify_input() -> None:
        _, actual = _confine(root, relative, label=f"path of data:{id}")
        if not actual.is_file() or digest_file(actual) != receipt.outputs[0].digest:
            raise DataError("data.input_changed", f"data:{id}: {relative} changed while it was being imported", artifact=artifact.id)

    with _registry_writer(root, registry_path) as registry_destination:
        before = load_registry(root, registry_path)
        owner = before.find_path(relative)
        if owner is not None and owner.id != artifact.id:
            raise DataError("data.path", f"{relative} is already registered as data:{owner.id}", artifact=artifact.id)
        files = [(artifact, artifact.receipt, _receipt_bytes(receipt))]
        _publish(root, before, before.with_artifact(artifact), files, registry_destination, verify_input)
    return artifact


__all__ = ["RECEIPT_SUFFIX", "RecordedRun", "import_artifact", "receipt_path_for", "recorded_run"]
