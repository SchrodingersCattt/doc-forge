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
NATIVE_KINDS = frozenset({"scatter", "line"})
PANEL_KINDS = NATIVE_KINDS | {"asset", "scene"}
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


def _ratios(values: Any, count: int, label: str) -> tuple[float, ...]:
    if not isinstance(values, (tuple, list)) or (values and len(values) != count):
        raise ValueError(f"{label} must list {count} positive numbers")
    return tuple(_positive(value, label) for value in values)


def _inset(raw: Mapping[str, Any], panel_id: str) -> dict[str, Any]:
    """A host panel id and a box given as fractions of the host's drawing area, from its top left."""

    values = _record(raw, keys={"panel", "box"}, label=f"panel {panel_id} inset")
    if not values:
        return {}
    box = values.get("box")
    if "panel" not in values or not isinstance(box, (tuple, list)) or len(box) != 4:
        raise ValueError(f"panel {panel_id} inset needs a host panel and a box of four fractions")
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item) for item in box):
        raise ValueError(f"panel {panel_id} inset box needs finite numbers")
    x, y, width, height = (float(item) for item in box)
    if min(x, y) < 0 or min(width, height) <= 0 or x + width > 1 + 1e-9 or y + height > 1 + 1e-9:
        raise ValueError(f"panel {panel_id} inset box must lie inside its host")
    return {"panel": validate_id(values["panel"], label="inset host panel id"), "box": [x, y, width, height]}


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
    series: str = ""
    inset: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_id(self.id, label="panel id")
        if not isinstance(self.kind, str) or self.kind not in PANEL_KINDS:
            raise ValueError(f"panel {self.id} has unsupported kind {self.kind!r}")
        _text(self.title, f"panel {self.id} title")
        if not isinstance(self.inputs, Mapping) or not isinstance(self.settings, Mapping):
            raise ValueError(f"panel {self.id} inputs and settings must be mappings")
        object.__setattr__(self, "inset", _freeze(_inset(self.inset, self.id)))
        _text(self.series, f"panel {self.id} series column")
        if self.kind in NATIVE_KINDS:
            ref = ResourceRef.parse(self.dataset)
            if ref.kind != "data" or ref.part or ref.selector:
                raise ValueError(f"panel {self.id} dataset must name a whole data artifact")
            _text(self.x, "x column", required=True)
            _text(self.y, "y column", required=True)
            if self.path or self.provider or self.inputs or self.settings:
                raise ValueError(f"plot panel {self.id} accepts dataset columns and style")
            object.__setattr__(self, "style", _freeze(_style(self.style)))
        else:
            if self.dataset or self.x or self.y or self.style or self.series:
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
        # Later fields are written only when used, so earlier figures keep their versions.
        if self.inset:
            record["inset"] = json_value(self.inset)
        if self.kind in NATIVE_KINDS:
            record.update(dataset=self.dataset, x=self.x, y=self.y, style=dict(self.style))
            if self.series:
                record["series"] = self.series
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
    column_widths: tuple[float, ...] = ()
    row_heights: tuple[float, ...] = ()
    shared_x: tuple[tuple[str, ...], ...] = ()
    shared_y: tuple[tuple[str, ...], ...] = ()
    legend: str = ""
    min_panel_mm: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        validate_id(self.id, label="figure id")
        object.__setattr__(self, "width_mm", _positive(self.width_mm, "figure width_mm"))
        object.__setattr__(self, "height_mm", _positive(self.height_mm, "figure height_mm"))
        if not isinstance(self.panels, (tuple, list)) or not self.panels or any(not isinstance(p, PanelSpec) for p in self.panels):
            raise ValueError("figure needs ordered PanelSpec objects")
        object.__setattr__(self, "panels", tuple(self.panels))
        if len({panel.id for panel in self.panels}) != len(self.panels):
            raise ValueError("figure panel ids must be unique")
        hosts = [panel.id for panel in self.panels if not panel.inset]
        for panel in self.panels:
            if panel.inset and panel.inset["panel"] not in hosts:
                raise ValueError(f"panel {panel.id} inset needs a host among the grid panels")
        if type(self.columns) is not int or not 1 <= self.columns <= len(hosts):
            raise ValueError("figure columns must be between one and the panel count")
        for name, count in (("column_widths", self.columns), ("row_heights", self.rows), ("min_panel_mm", 2)):
            object.__setattr__(self, name, _ratios(getattr(self, name), count, f"figure {name}"))
        if not isinstance(self.legend, str) or self.legend not in {"", "top", "bottom"}:
            raise ValueError("figure legend must be 'top' or 'bottom'")
        native = {panel.id for panel in self.panels if panel.kind in NATIVE_KINDS}
        for name in ("shared_x", "shared_y"):
            groups = getattr(self, name)
            if not isinstance(groups, (tuple, list)) or any(not isinstance(group, (tuple, list)) for group in groups):
                raise ValueError(f"figure {name} must list groups of panel ids")
            members = [member for group in groups for member in group]
            if any(len(group) < 2 for group in groups) or any(
                not isinstance(member, str) or member not in native for member in members
            ) or len(set(members)) != len(members):
                raise ValueError(f"figure {name} groups need two or more plot panels, each in one group")
            object.__setattr__(self, name, tuple(tuple(group) for group in groups))
        if type(self.dpi) is not int or self.dpi <= 0:
            raise ValueError("figure dpi must be a positive integer")

    @property
    def rows(self) -> int:
        count = sum(1 for panel in self.panels if not panel.inset)
        return (count + self.columns - 1) // self.columns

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
        record = {
            "schema": SCHEMA, "id": self.id, "width_mm": self.width_mm, "height_mm": self.height_mm,
            "dpi": self.dpi, "columns": self.columns, "panels": [panel.to_dict() for panel in self.panels],
        }
        for name in ("column_widths", "row_heights", "shared_x", "shared_y", "min_panel_mm"):
            if getattr(self, name):
                record[name] = json_value(getattr(self, name))
        if self.legend:
            record["legend"] = self.legend
        return record


def load_figure(path: str | os.PathLike[str]) -> FigureSpec:
    """Read a saved JSON figure declaration."""

    return FigureSpec.from_dict(json.loads(Path(path).read_text(encoding="utf-8-sig")))
