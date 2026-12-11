"""Layered configuration with one fixed precedence.

A backend describes its options as a frozen dataclass.  The dataclass fields
are the allowed keys and its field defaults are the backend defaults.  Values
from a project profile, a target profile and explicit overrides are merged in
that order, and the merged result is constructed as the dataclass so the
backend's own ``__post_init__`` validation runs on the final values.

The resolver knows nothing about any particular backend.  It does not read
files and it does not parse command lines; callers pass mappings.
"""

from __future__ import annotations

import collections.abc
import dataclasses
import enum
import types
import typing
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Iterable, Mapping

from .digest import Digest, canonical_json, digest_json
from .paths import ABSOLUTE_PATH_PLACEHOLDER, is_absolute_path


# Lowest to highest precedence.  A later layer replaces a key's whole value;
# nested mappings are not merged.
CONFIG_LAYERS = ("backend-default", "project", "target", "override")


@dataclass(frozen=True)
class ConfigLayer:
    """The values one layer supplies.

    ``name`` is one of ``CONFIG_LAYERS``.  A key that is absent is not set by
    this layer; a key whose value is ``None`` is set to ``None``.  ``source``
    is an optional short description used in error messages, such as the
    profile name the values came from.
    """

    name: str
    values: Mapping[str, Any] = field(default_factory=dict)
    source: str = ""

    def __post_init__(self) -> None:
        if self.name not in CONFIG_LAYERS:
            raise ValueError(f"unknown config layer: {self.name!r} (known: {', '.join(CONFIG_LAYERS)})")
        if not isinstance(self.values, Mapping):
            raise ValueError(f"config layer {self.name!r} values must be a mapping, got {type(self.values).__name__}")
        for key in self.values:
            if not isinstance(key, str):
                raise ValueError(f"config layer {self.name!r} has a non-string key: {key!r}")
        object.__setattr__(self, "values", dict(self.values))

    def describe(self) -> str:
        """The layer name, with its source when one was given, for error messages."""

        return f"layer {self.name!r} ({self.source})" if self.source else f"layer {self.name!r}"


class _Mismatch(Exception):
    """A value does not fit an annotation; the caller turns this into a ``ValueError``."""


def _is_plain_class(hint: Any) -> bool:
    # On Python 3.10 ``isinstance(tuple[str, ...], type)`` is true, so a
    # parameterized generic has to be excluded by its origin first.
    return typing.get_origin(hint) is None and isinstance(hint, type)


def _type_name(hint: Any) -> str:
    return hint.__name__ if _is_plain_class(hint) else str(hint).replace("typing.", "")


def _coerce(value: Any, hint: Any, *, strict: bool) -> Any:
    """Return *value* fitted to *hint*, or raise ``_Mismatch``.

    With ``strict`` no conversion happens.  Otherwise exactly three
    conversions are made, each lossless and common in JSON, YAML and
    command-line input: ``str`` to a path type, ``list`` to ``tuple``, and
    ``int`` to ``float``.
    """

    if hint is Any or hint is object:
        return value
    origin = typing.get_origin(hint)
    arguments = typing.get_args(hint)
    if origin is typing.Union or origin is types.UnionType:
        if value is None:
            if type(None) in arguments:
                return None
            raise _Mismatch
        members = [item for item in arguments if item is not type(None)]
        # An exact fit wins over a conversion, so "str | Path" keeps a string.
        for attempt_strict in ((True,) if strict else (True, False)):
            for member in members:
                try:
                    return _coerce(value, member, strict=attempt_strict)
                except _Mismatch:
                    continue
        raise _Mismatch
    if origin is typing.Literal:
        if any(type(value) is type(item) and value == item for item in arguments):
            return value
        raise _Mismatch
    if hint is bool:
        if isinstance(value, bool):
            return value
        raise _Mismatch
    if hint is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        raise _Mismatch
    if hint is float:
        if isinstance(value, float):
            return value
        if isinstance(value, int) and not isinstance(value, bool) and not strict:
            return float(value)
        raise _Mismatch
    if _is_plain_class(hint) and issubclass(hint, PurePath):
        if isinstance(value, hint):
            return value
        if isinstance(value, str) and value and not strict:
            return hint(value)
        raise _Mismatch
    if hint is tuple or origin is tuple:
        if not isinstance(value, tuple) and not (isinstance(value, list) and not strict):
            raise _Mismatch
        if not arguments:
            return tuple(value)
        if len(arguments) == 2 and arguments[1] is Ellipsis:
            return tuple(_coerce(item, arguments[0], strict=strict) for item in value)
        if len(arguments) != len(value):
            raise _Mismatch
        return tuple(_coerce(item, item_hint, strict=strict) for item, item_hint in zip(value, arguments))
    if hint is list or origin is list:
        if not isinstance(value, list):
            raise _Mismatch
        return [_coerce(item, arguments[0], strict=strict) for item in value] if arguments else list(value)
    if hint is dict or origin in (dict, collections.abc.Mapping, collections.abc.MutableMapping):
        if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
            raise _Mismatch
        if len(arguments) == 2:
            return {key: _coerce(item, arguments[1], strict=strict) for key, item in value.items()}
        return dict(value)
    target = hint if origin is None else origin
    if _is_plain_class(target):
        if isinstance(value, target):
            return value
        raise _Mismatch
    raise TypeError(f"unsupported config annotation: {hint!r}")


def _render(value: Any, *, key: str) -> Any:
    """Return a JSON-safe, portable rendering of a resolved value for the manifest."""

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, enum.Enum):
        return _render(value.value, key=key)
    if isinstance(value, str):
        return ABSOLUTE_PATH_PLACEHOLDER if is_absolute_path(value) else value
    if isinstance(value, PurePath):
        text = value.as_posix().replace("\\", "/")
        return ABSOLUTE_PATH_PLACEHOLDER if value.is_absolute() or is_absolute_path(text) else text
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {item.name: _render(getattr(value, item.name), key=key) for item in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        if any(not isinstance(name, str) for name in value):
            raise ValueError(f"config key {key!r} holds a mapping with a non-string key and cannot be recorded")
        return {name: _render(item, key=key) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_render(item, key=key) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_render(item, key=key) for item in value), key=canonical_json)
    raise ValueError(f"config key {key!r} holds a {type(value).__name__}, which cannot be recorded in a manifest")


@dataclass(frozen=True)
class ResolvedConfig:
    """The outcome of ``resolve_config``.

    ``value`` is the constructed schema instance.  ``origins`` maps every
    schema key to the name of the layer that supplied its value; a key no
    layer mentioned has origin ``backend-default`` because the schema's field
    default is the backend default.
    """

    value: Any
    origins: Mapping[str, str]

    def to_manifest(self) -> dict[str, Any]:
        """Return ``{"values": ..., "origins": ..., "digest": ...}`` for a build manifest.

        Values are JSON data: tuples become lists and relative paths become
        POSIX text.  An absolute path is replaced by ``<absolute-path>`` so a
        manifest never records a workstation layout; two configurations that
        differ only in an absolute path therefore record the same value and
        digest.  ``digest`` covers the rendered values, not the origins.
        """

        values = {name: _render(getattr(self.value, name), key=name) for name in self.origins}
        return {"values": values, "origins": dict(self.origins), "digest": digest_json(values)}

    @property
    def digest(self) -> Digest:
        """Digest of the rendered values; equal to ``to_manifest()["digest"]``."""

        return self.to_manifest()["digest"]


def _schema_keys(schema: Any) -> dict[str, tuple[Any, bool]]:
    """Map each key of *schema* to its resolved annotation and whether it has a default."""

    if not (isinstance(schema, type) and dataclasses.is_dataclass(schema)):
        raise TypeError(f"config schema must be a dataclass type, got {schema!r}")
    if not schema.__dataclass_params__.frozen:
        raise TypeError(f"config schema {schema.__name__} must be a frozen dataclass")
    try:
        # Annotations are strings under ``from __future__ import annotations``;
        # this evaluates them, including ``X | None``.
        hints = typing.get_type_hints(schema)
    except NameError as exc:
        raise TypeError(
            f"cannot resolve the annotations of config schema {schema.__name__}: {exc}; "
            "define the schema and the types it names at module level"
        ) from exc
    keys: dict[str, tuple[Any, bool]] = {}
    for item in dataclasses.fields(schema):
        if item.init:
            has_default = item.default is not dataclasses.MISSING or item.default_factory is not dataclasses.MISSING
            keys[item.name] = (hints[item.name], has_default)
    return keys


def resolve_config(
    schema: type,
    layers: Iterable[ConfigLayer],
    *,
    permitted_overrides: Iterable[str] | None = None,
) -> ResolvedConfig:
    """Merge *layers* by the fixed precedence and construct *schema* from the result.

    *layers* must be given from lowest to highest precedence, each name at
    most once; any layer may be left out.  A key that is not a field of
    *schema* raises ``ValueError`` naming the key and the layer.  When
    ``permitted_overrides`` is given, an ``override`` layer may only set
    those keys.  A value of the wrong type raises ``ValueError`` naming the
    key; see ``_coerce`` for the three conversions that are applied.  Errors
    raised by the schema's ``__post_init__`` propagate unchanged.
    """

    keys = _schema_keys(schema)
    permitted: frozenset[str] | None = None
    if permitted_overrides is not None:
        permitted = frozenset(permitted_overrides)
        stray = sorted(permitted - set(keys))
        if stray:
            raise ValueError(f"permitted override(s) {', '.join(stray)} are not keys of config schema {schema.__name__}")

    merged: dict[str, Any] = {}
    origins = {name: CONFIG_LAYERS[0] for name, (_hint, has_default) in keys.items() if has_default}
    previous = -1
    for layer in layers:
        if not isinstance(layer, ConfigLayer):
            raise TypeError(f"resolve_config expects ConfigLayer items, got {type(layer).__name__}")
        position = CONFIG_LAYERS.index(layer.name)
        if position == previous:
            raise ValueError(f"config layer {layer.name!r} is given more than once")
        if position < previous:
            raise ValueError(
                f"config layer {layer.name!r} must come before {CONFIG_LAYERS[previous]!r}; "
                f"the order is {' < '.join(CONFIG_LAYERS)}"
            )
        previous = position
        for key, value in layer.values.items():
            if key not in keys:
                raise ValueError(f"unknown config key {key!r} in {layer.describe()} for {schema.__name__}")
            if layer.name == "override" and permitted is not None and key not in permitted:
                raise ValueError(f"config key {key!r} may not be set in {layer.describe()} for {schema.__name__}")
            hint = keys[key][0]
            try:
                merged[key] = _coerce(value, hint, strict=False)
            except _Mismatch:
                raise ValueError(
                    f"config key {key!r} in {layer.describe()}: expected {_type_name(hint)}, "
                    f"got {type(value).__name__} {value!r}"
                ) from None
            except TypeError as exc:
                raise TypeError(f"config key {key!r} of {schema.__name__}: {exc}") from exc
            origins[key] = layer.name

    missing = sorted(name for name in keys if name not in origins)
    if missing:
        raise ValueError(
            f"config for {schema.__name__} is missing required key(s): {', '.join(missing)} "
            "(no layer sets them and the schema has no default)"
        )
    value = schema(**merged)
    return ResolvedConfig(value=value, origins={name: origins[name] for name in keys})


__all__ = ["CONFIG_LAYERS", "ConfigLayer", "ResolvedConfig", "resolve_config"]
