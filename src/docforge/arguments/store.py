"""Read and write the argument sidecar and the inputs of the checks.

Every path is relative to a root directory and confined to it.  The graph is
JSON; a ``.yaml`` / ``.yml`` file is read and written with PyYAML when it is
installed.  YAML is loaded with the safe loader, so a graph file cannot run
code.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

from ..contracts import Digest, parse_digest, validate_id
from ..pipeline.models import confined_path
from ..publish import publish_file, staged_output
from ..semantic import SemanticDocument
from .model import DEFAULT_GRAPH_NAME, ArgumentGraph


_YAML_SUFFIXES = (".yaml", ".yml")


def _yaml() -> Any:
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError(
            "a YAML argument graph needs PyYAML (pip install 'docforge[pipeline]'); use a .json file without it"
        ) from exc
    return yaml


def _is_yaml(path: str | os.PathLike[str]) -> bool:
    return Path(path).suffix.casefold() in _YAML_SUFFIXES


def _parse(payload: bytes, *, as_yaml: bool, label: str) -> Any:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} is not UTF-8 text: {exc}") from exc
    if as_yaml:
        yaml = _yaml()
        try:
            return yaml.load(text, Loader=_unique_key_loader(yaml))  # noqa: S506 - a SafeLoader subclass
        except yaml.YAMLError as exc:
            raise ValueError(f"{label} is not valid YAML: {exc}") from exc
    try:
        return json.loads(text, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{label} is not valid JSON: {exc}") from exc


def _unique_key_loader(yaml: Any) -> Any:
    """A ``SafeLoader`` that refuses a repeated mapping key, which PyYAML would resolve silently."""

    class UniqueKeyLoader(yaml.SafeLoader):
        def construct_mapping(self, node: Any, deep: bool = False) -> Any:
            seen: list[Any] = []
            for key_node, _ in node.value:
                # A list, not a set: an unhashable key is left for the base class to report.
                key = self.construct_object(key_node, deep=deep)
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"repeated key {key!r}", key_node.start_mark,
                    )
                seen.append(key)
            return super().construct_mapping(node, deep=deep)

    return UniqueKeyLoader


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a JSON object and refuse a repeated key, which ``json`` would resolve silently."""

    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"repeated key {key!r}")
        result[key] = value
    return result


def dumps_graph(graph: ArgumentGraph, *, as_yaml: bool = False) -> str:
    """Serialize *graph*: sorted keys, two-space indentation, trailing newline.

    The same graph always gives the same text.
    """

    if as_yaml:
        return _yaml().safe_dump(graph.to_dict(), sort_keys=True, allow_unicode=True, default_flow_style=False)
    return json.dumps(graph.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _load(path: Path, *, as_yaml: bool, label: str) -> ArgumentGraph:
    try:
        return ArgumentGraph.from_dict(_parse(path.read_bytes(), as_yaml=as_yaml, label=f"argument graph {label}"))
    except ValueError as exc:
        if str(exc).startswith(f"argument graph {label}"):
            raise
        raise ValueError(f"argument graph {label}: {exc}") from exc


def load_graph(root: str | os.PathLike[str], relative_path: str | os.PathLike[str] = DEFAULT_GRAPH_NAME) -> ArgumentGraph:
    """Read and validate the graph at *relative_path* under *root*.

    A missing file raises ``FileNotFoundError``; anything that is not a valid
    ``docforge.arguments.v1`` graph raises ``ValueError`` naming the file and
    the offending id.
    """

    path = confined_path(Path(root), relative_path, allow_missing=False)
    return _load(path, as_yaml=_is_yaml(relative_path), label=str(relative_path))


def write_graph(
    graph: ArgumentGraph,
    root: str | os.PathLike[str],
    relative_path: str | os.PathLike[str] = DEFAULT_GRAPH_NAME,
    *,
    overwrite: bool = False,
) -> Path:
    """Write *graph* at *relative_path* under *root* and return the file path.

    The file is staged beside its destination, read back and compared with
    *graph*, and only then moved into place.  An existing file is kept and
    ``FileExistsError`` raised unless *overwrite* is true.
    """

    if not isinstance(graph, ArgumentGraph):
        raise TypeError(f"write_graph expects an ArgumentGraph, got {type(graph).__name__}")
    destination = confined_path(Path(root), relative_path)
    as_yaml = _is_yaml(relative_path)
    label = str(relative_path)

    def verify(staged: Path) -> None:
        if _load(staged, as_yaml=as_yaml, label=label) != graph:
            raise ValueError(f"argument graph {label} did not read back as written")

    with staged_output(destination) as staged:
        staged.write_bytes(dumps_graph(graph, as_yaml=as_yaml).encode("utf-8"))
        publish_file(staged, destination, verify=verify, overwrite=overwrite)
    return destination


def load_evidence_versions(root: str | os.PathLike[str], relative_path: str | os.PathLike[str]) -> dict[str, Digest]:
    """Read a JSON object that maps unversioned reference text to its current version digest.

    The keys are checked later by the functions that use the mapping; here
    the file must be a JSON object whose values are digests.
    """

    label = f"evidence versions file {relative_path}"
    path = confined_path(Path(root), relative_path, allow_missing=False)
    payload = _parse(path.read_bytes(), as_yaml=False, label=label)
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must hold a JSON object, got {type(payload).__name__}")
    return {key: parse_digest(value, label=f"{label}: version of entry {index}") for index, (key, value) in enumerate(payload.items(), start=1)}


def read_sources(root: str | os.PathLike[str], sources: Mapping[str, str | os.PathLike[str]]) -> dict[str, SemanticDocument]:
    """Read source files into documents, keyed by document id.

    *sources* maps a document id to a Markdown, TeX or DOCX path under
    *root*.  Each file is read with ``docforge.api.read``.  A read that
    reports an error raises ``ValueError``; warnings (conversion-fidelity
    notes such as constructs a writer would lose) do not affect which blocks
    exist and are not returned.
    """

    from ..api import read

    documents: dict[str, SemanticDocument] = {}
    for document_id, relative_path in sources.items():
        validate_id(document_id, label="document id")
        path = confined_path(Path(root), relative_path, allow_missing=False)
        result = read(path)
        errors = [item for item in result.diagnostics if item.severity == "error"]
        if errors:
            raise ValueError(
                f"source of document {document_id} ({relative_path}) could not be read: "
                + "; ".join(f"{item.code}: {item.message}" for item in errors)
            )
        documents[document_id] = result.document
    return documents


__all__ = ["dumps_graph", "load_evidence_versions", "load_graph", "read_sources", "write_graph"]
