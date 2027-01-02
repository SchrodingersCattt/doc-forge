"""Describe a backend's typed config dataclass as form fields; the compiler keeps validating values."""

from __future__ import annotations

import dataclasses
import types
import typing
from pathlib import PurePath
from typing import Any, Literal

from ..compile import Backend


def _kind(hint: Any) -> tuple[str, bool, list[str]]:
    nullable = False
    if typing.get_origin(hint) in (typing.Union, types.UnionType):
        members = [item for item in typing.get_args(hint) if item is not type(None)]
        nullable = len(members) < len(typing.get_args(hint))
        if len(members) != 1:
            return "json", nullable, []
        hint = members[0]
    if typing.get_origin(hint) is Literal:
        return "choice", nullable, [str(item) for item in typing.get_args(hint)]
    if isinstance(hint, type) and issubclass(hint, PurePath):
        return "path", nullable, []
    return {bool: "boolean", int: "integer", float: "number", str: "text"}.get(hint, "json"), nullable, []


def form(backend: Backend, permitted: tuple[str, ...] | None) -> dict[str, Any]:
    """The fields of ``backend.config_schema``: the same class ``plan_build`` resolves into."""

    hints = typing.get_type_hints(backend.config_schema)
    fields = []
    for item in dataclasses.fields(backend.config_schema):
        if not item.init:
            continue
        kind, nullable, choices = _kind(hints[item.name])
        default = item.default_factory() if item.default_factory is not dataclasses.MISSING else item.default
        required = default is dataclasses.MISSING
        fields.append({
            "name": item.name, "type": kind, "nullable": nullable, "choices": choices, "required": required,
            "default": None if required else default.as_posix() if isinstance(default, PurePath) else default,
            "permitted": permitted is None or item.name in permitted,
        })
    return {"backend": backend.name, "format": backend.output_format, "schema": backend.config_schema.__name__,
            "limitations": list(backend.limitations), "fields": fields}
