"""Keep the on-disk identity of declarations loaded by the compile service."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from ..contracts import InputPin, digest_bytes
from ..pipeline.models import PipelineSpec, confined_path

from .source import PlanningError


@dataclass(frozen=True)
class SpecOrigin:
    path: Path
    digest: str

    def pin(self, root: Path) -> InputPin:
        relative = self.path.relative_to(root).as_posix() if self.path.is_relative_to(root) else ""
        return InputPin("pipeline-spec", "file", self.digest, path=relative)


@dataclass(frozen=True)
class FileBackedSpec(PipelineSpec):
    origin: SpecOrigin | None = field(default=None, compare=False, repr=False)


def read_spec_file(path: Path, root: Path) -> FileBackedSpec:
    path = path.absolute()
    if path.is_relative_to(root):
        path = confined_path(root, path.relative_to(root), allow_missing=False)
    content = path.read_bytes()
    payload: Any
    if path.suffix.casefold() in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:
            raise RuntimeError("YAML pipeline specs require the optional PyYAML dependency") from exc
        payload = yaml.safe_load(content.decode("utf-8"))
    else:
        payload = json.loads(content.decode("utf-8-sig"))
    if not isinstance(payload, Mapping):
        raise PlanningError("pipeline spec must contain a mapping")
    return replace(FileBackedSpec.from_dict(payload), origin=SpecOrigin(path, digest_bytes(content)))
