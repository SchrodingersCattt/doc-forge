"""Versioned, portable declarations for composed scientific figures."""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from ..contracts import ResourceRef, canonical_json, portable_path, validate_id


SCHEMA = "docforge.figure.v1"
PANEL_KINDS = frozenset({"scatter", "line", "asset", "scene"})
_COLOR = re.compile(r"#[0-9a-fA-F]{6}\Z")


def _record(value: Any, *, keys: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise ValueError(f"{label} must be a mapping with string keys")
    unknown = sorted(set(value) - keys)
    if unknown:
        raise ValueError(f"{label} has unknown fields: {', '.join(unknown)}")
    return dict(value)


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [json_value(item) for item in value]
    return value


def _positive(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError(f"{label} must be a positive finite number")
    try:
        number = float(value)
    except OverflowError as error:
        raise ValueError(f"{label} must be a positive finite number") from error
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{label} must be a positive finite number")
    return number


def _text(value: Any, label: str, *, required: bool = False) -> str:
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"{label} must be {'nonempty ' if required else ''}text")
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise ValueError(f"{label} must be UTF-8 text") from error
    if any(ord(character) < 32 for character in value):
        raise ValueError(f"{label} contains a control character")
    return value


def _style(raw: Mapping[str, Any]) -> dict[str, Any]:
    style = _record(raw, keys={"color", "marker_size", "line_width"}, label="panel style")
    color = _text(style.get("color", "#245d78"), "panel color")
    if _COLOR.fullmatch(color) is None:
        raise ValueError("panel color must be a six-digit hex RGB color")
    return {
        "color": color.lower(),
        "marker_size": _positive(style.get("marker_size", 2.5), "marker_size"),
        "line_width": _positive(style.get("line_width", 1.3), "line_width"),
    }


@dataclass(frozen=True)
class PanelSpec:
    id: str
    kind: str
    title: str = ""
    dataset: str = ""
    x: str = ""
    y: str = ""
    path: str = ""
    provider: str = ""
    inputs: Mapping[str, str] = field(default_factory=dict)
    settings: Mapping[str, Any] = field(default_factory=dict)
    style: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_id(self.id, label="panel id")
        if not isinstance(self.kind, str) or self.kind not in PANEL_KINDS:
            raise ValueError(f"panel {self.id} has unsupported kind {self.kind!r}")
        _text(self.title, f"panel {self.id} title")
        if not isinstance(self.inputs, Mapping) or not isinstance(self.settings, Mapping):
            raise ValueError(f"panel {self.id} inputs and settings must be mappings")
        if self.kind in {"scatter", "line"}:
            ref = ResourceRef.parse(self.dataset)
            if ref.kind != "data" or ref.part or ref.selector:
                raise ValueError(f"panel {self.id} dataset must name a whole data artifact")
            _text(self.x, "x column", required=True)
            _text(self.y, "y column", required=True)
            if self.path or self.provider or self.inputs or self.settings:
                raise ValueError(f"plot panel {self.id} accepts dataset columns and style")
            object.__setattr__(self, "style", _freeze(_style(self.style)))
        else:
            if self.dataset or self.x or self.y or self.style:
                raise ValueError(f"{self.kind} panel {self.id} accepts rendered assets and a title")
            if self.kind == "asset":
                if self.provider or self.inputs or self.settings:
                    raise ValueError(f"asset panel {self.id} accepts one path")
                object.__setattr__(self, "path", portable_path(self.path))
            else:
                validate_id(self.provider, label="scene provider id")
                if self.path or not self.inputs:
                    raise ValueError(f"scene panel {self.id} needs declared materialized inputs")
                paths = {}
                for name, path in self.inputs.items():
                    paths[validate_id(name, label="scene input id")] = portable_path(path)
                object.__setattr__(self, "inputs", _freeze(paths))
                object.__setattr__(self, "settings", _freeze(json.loads(canonical_json(dict(self.settings)))))

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PanelSpec:
        values = _record(payload, keys=set(cls.__dataclass_fields__), label="panel")
        if not {"id", "kind"} <= values.keys():
            raise ValueError("panel needs id and kind")
        return cls(**values)

    def input_files(self) -> Mapping[str, str]:
        """The workspace files supplied directly to this panel."""
        return {"asset": self.path} if self.kind == "asset" else self.inputs

    def to_dict(self) -> dict[str, Any]:
        record: dict[str, Any] = {"id": self.id, "kind": self.kind, "title": self.title}
        if self.kind in {"scatter", "line"}:
            record.update(dataset=self.dataset, x=self.x, y=self.y, style=dict(self.style))
        elif self.kind == "asset":
            record["path"] = self.path
        else:
            record.update(provider=self.provider, inputs=dict(self.inputs), settings=json_value(self.settings))
        return record


@dataclass(frozen=True)
class FigureSpec:
    id: str
    width_mm: float
    height_mm: float
    panels: tuple[PanelSpec, ...]
    columns: int = 1
    dpi: int = 150

    def __post_init__(self) -> None:
        validate_id(self.id, label="figure id")
        object.__setattr__(self, "width_mm", _positive(self.width_mm, "figure width_mm"))
        object.__setattr__(self, "height_mm", _positive(self.height_mm, "figure height_mm"))
        if not isinstance(self.panels, (tuple, list)) or not self.panels or any(not isinstance(p, PanelSpec) for p in self.panels):
            raise ValueError("figure needs ordered PanelSpec objects")
        object.__setattr__(self, "panels", tuple(self.panels))
        if len({panel.id for panel in self.panels}) != len(self.panels):
            raise ValueError("figure panel ids must be unique")
        if type(self.columns) is not int or not 1 <= self.columns <= len(self.panels):
            raise ValueError("figure columns must be between one and the panel count")
        if type(self.dpi) is not int or self.dpi <= 0:
            raise ValueError("figure dpi must be a positive integer")

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> FigureSpec:
        values = _record(payload, keys=set(cls.__dataclass_fields__) | {"schema"}, label="figure")
        if values.pop("schema", None) != SCHEMA:
            raise ValueError(f"figure schema must be {SCHEMA}")
        if not {"id", "width_mm", "height_mm", "panels"} <= values.keys() or not isinstance(values["panels"], list):
            raise ValueError("figure needs id, width_mm, height_mm and a panels list")
        values["panels"] = tuple(PanelSpec.from_dict(panel) for panel in values["panels"])
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA, "id": self.id, "width_mm": self.width_mm, "height_mm": self.height_mm,
            "dpi": self.dpi, "columns": self.columns, "panels": [panel.to_dict() for panel in self.panels],
        }


def load_figure(path: str | os.PathLike[str]) -> FigureSpec:
    """Read a saved JSON figure declaration."""

    return FigureSpec.from_dict(json.loads(Path(path).read_text(encoding="utf-8-sig")))
