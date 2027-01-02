"""Optional human-readable annotations on an existing recorded operation."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal, Mapping

from ..contracts import (
    canonical_json,
    Digest,
    Receipt,
    digest_bytes,
    parse_digest,
    portable_path,
)
from ..pipeline.models import confined_path
from .errors import DataError
from .observe import RECORDED_RUN_ACTOR


Stage = Literal["import", "analysis", "plot-data", "render"]
_STAGES = ("import", "analysis", "plot-data", "render")
_DOCSTRING_BYTES = 256 * 1024


def _text(value: str, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str) or any(
        ord(ch) < 32 and ch not in "\r\n\t" for ch in value
    ):
        raise ValueError("operation annotation must be plain text")
    value = " ".join(value.split())
    if len(value) > limit or (required and not value):
        raise ValueError(
            f"operation annotation must contain {'1' if required else '0'}–{limit} characters"
        )
    return value


@dataclass(frozen=True)
class OperationDescription:
    """An explanation, not evidence, of a recorded step.

    A module docstring can substitute for an explicit summary. Its file
    must already be in the run's declared code list. It is parsed, never
    imported or executed. The run's existing inputs and outputs remain
    the only dependency declarations.
    """

    title: str
    stage: Stage
    summary: str = ""
    docstring_from: str | None = None
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    parameters: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.stage not in _STAGES:
            raise ValueError(f"unknown operation stage: {self.stage!r}")
        object.__setattr__(self, "title", _text(self.title, 100, required=True))
        object.__setattr__(self, "summary", _text(self.summary, 280))
        for name in ("inputs", "outputs"):
            values = getattr(self, name)
            if not isinstance(values, (list, tuple)) or len(values) > 64:
                raise ValueError("expected an array of declared names")
            object.__setattr__(
                self, name, tuple(_text(v, 100, required=True) for v in values)
            )
        if (
            not isinstance(self.parameters, dict)
            or len(canonical_json(self.parameters)) > 8192
        ):
            raise ValueError("parameters must be a small JSON object")
        if self.docstring_from is not None:
            if self.summary:
                raise ValueError("use a summary or docstring_from, not both")
            path = portable_path(self.docstring_from, label="operation docstring file")
            if PurePosixPath(path).suffix != ".py":
                raise ValueError(
                    "an operation docstring must come from a Python code file"
                )
            object.__setattr__(self, "docstring_from", path)

    def to_dict(self) -> dict[str, object]:
        return dict(
            schema="docforge.operation.v1",
            title=self.title,
            summary=self.summary,
            stage=self.stage,
            inputs=list(self.inputs),
            outputs=list(self.outputs),
            parameters=dict(self.parameters),
        )

    def _receipt_fields(self, root: Path, code: Mapping[str, Digest]) -> dict[str, str]:
        summary = self.summary
        if (source := self.docstring_from) is not None:
            if source not in code:
                raise DataError(
                    "data.operation_description",
                    "docstring_from must name a declared code file",
                )
            path = confined_path(root, source, allow_missing=False)
            try:
                with path.open("rb") as handle:
                    payload = handle.read(_DOCSTRING_BYTES + 1)
                if len(payload) > _DOCSTRING_BYTES:
                    raise ValueError(
                        "code file is too large; supply an explicit operation summary"
                    )
                if digest_bytes(payload) != code[source]:
                    raise ValueError("code file changed while reading its docstring")
                parsed = ast.parse(payload.decode("utf-8-sig"))
                docstring = ast.get_docstring(parsed) or ""
                summary = _text(docstring.split("\n\n", 1)[0], 280, required=True)
            except (OSError, ValueError, SyntaxError, RecursionError) as exc:
                raise DataError(
                    "data.operation_description",
                    f"cannot read operation docstring: {exc}",
                ) from exc
        return {"title": self.title, "stage": self.stage, "summary": summary}


def public_operation(receipt: Receipt | None) -> dict[str, object] | None:
    """Select only the description and code basenames from an opted-in recorded receipt.

    The caller must check disclosure policy first. No script contents,
    path, parameters, proof or new dependency are exposed by this helper.
    """
    if (
        receipt is None
        or receipt.evidence != "recorded"
        or receipt.actor.id != RECORDED_RUN_ACTOR
    ):
        return None
    value = receipt.parameters.get("operation_description")
    if not isinstance(value, dict) or set(value) != {"title", "stage", "summary"}:
        return None
    code = receipt.parameters.get("code")
    if not isinstance(code, dict):
        return None
    try:
        desc = OperationDescription(**value)
        names = set()
        for path, digest in code.items():
            parse_digest(digest)
            names.add(PurePosixPath(portable_path(path)).name)
    except (ValueError, TypeError):
        return None
    return {
        "id": "activity:" + receipt.digest,
        "title": desc.title,
        "stage": desc.stage,
        "summary": desc.summary,
        "code": sorted(names),
    }


def describe_script(
    path: str | Path, *, stage: Stage = "analysis", expected: Digest | None = None
) -> OperationDescription:
    """Read a bounded, digest-checked module without importing it."""
    file = Path(path)
    with file.open("rb") as handle:
        payload = handle.read(_DOCSTRING_BYTES + 1)
    if len(payload) > _DOCSTRING_BYTES or (
        expected is not None and digest_bytes(payload) != expected
    ):
        raise ValueError(
            "operation source exceeds the size limit or differs from its pin"
        )
    try:
        module = ast.parse(payload.decode("utf-8-sig"))
        description = (ast.get_docstring(module) or "").strip().split("\n\n", 1)[0]
        declarations = [
            node.value
            for node in module.body
            if isinstance(node, (ast.Assign, ast.AnnAssign))
            and any(
                isinstance(t, ast.Name) and t.id == "OPERATION"
                for t in (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
            )
        ]
        if len(declarations) > 1:
            raise ValueError("ambiguous operation declaration")
        fields = ast.literal_eval(declarations[0]) if declarations else {}
        if not isinstance(fields, dict) or set(fields) - {
            "title",
            "summary",
            "stage",
            "inputs",
            "outputs",
            "parameters",
        }:
            raise ValueError("unsupported operation declaration")
        if not fields and not description:
            raise ValueError("no module description")
        fields.setdefault(
            "title", file.stem.replace("_", " ").replace("-", " ").capitalize()
        )
        fields.setdefault("summary", description)
        fields.setdefault("stage", stage)
        return OperationDescription(**fields)
    except (ValueError, TypeError, SyntaxError, RecursionError) as exc:
        raise ValueError(f"invalid operation description: {exc}") from exc
