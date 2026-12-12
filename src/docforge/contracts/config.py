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


_SEQUENCE = collections.abc.Sequence
_MAPPINGS = (dict, collections.abc.Mapping, collections.abc.MutableMapping)
_CONTAINERS = (tuple, list, set, frozenset, _SEQUENCE, *_MAPPINGS)


def _is_plain_class(hint: Any) -> bool:
    # On Python 3.10 ``isinstance(tuple[str, ...], type)`` is true, so a
    # parameterized generic has to be excluded by its origin first.
    return typing.get_origin(hint) is None and isinstance(hint, type)


def _is_union(hint: Any) -> bool:
    return typing.get_origin(hint) in (typing.Union, types.UnionType)


def _container(hint: Any) -> Any:
    """Return the container class of a handled container annotation, bare or parameterized, else ``None``."""

    origin = typing.get_origin(hint)
    base = hint if origin is None else origin
    return base if any(base is item for item in _CONTAINERS) else None


def _type_name(hint: Any) -> str:
    return hint.__name__ if _is_plain_class(hint) else str(hint).replace("typing.", "")


def _check_annotation(hint: Any) -> None:
    """Raise ``TypeError`` unless values for *hint* can be fully checked by ``_coerce``.

    An annotation that could only be half-checked (the container but not its
    elements, or an abstract type a plain string would satisfy) is refused,
    so no value is ever accepted on the strength of a check that did not run.
    """

    if hint is Any or hint is object:
        return
    arguments = typing.get_args(hint)
    if _is_union(hint):
        if str in arguments and any(_is_plain_class(member) and issubclass(member, PurePath) for member in arguments):
            raise TypeError(f"ambiguous path/string annotation {hint!r}; declare path options with a path type")
        for member in arguments:
            _check_annotation(member)
        return
    if typing.get_origin(hint) is typing.Literal:
        return
    base = _container(hint)
    if base is tuple:
        for member in arguments:
            if member is not Ellipsis:
                _check_annotation(member)
        return
    if base in _MAPPINGS:
        if arguments:
            if arguments[0] is not str:
                raise TypeError(f"unsupported config annotation: {hint!r} (mapping keys must be str)")
            _check_annotation(arguments[1])
        return
    if base is not None:
        for member in arguments:
            _check_annotation(member)
        return
    if typing.is_typeddict(hint) or (getattr(hint, "_is_protocol", False) and not getattr(hint, "_is_runtime_protocol", False)):
        raise TypeError(f"unsupported config annotation without a runtime instance check: {hint!r}")
    if _is_plain_class(hint) and hint.__module__ != "collections.abc":
        return
    raise TypeError(f"unsupported config annotation: {hint!r}")


def _coerce(value: Any, hint: Any, *, strict: bool) -> Any:
    """Return *value* fitted to *hint*, or raise ``_Mismatch``.

    *hint* has passed ``_check_annotation``.  With ``strict`` no conversion
    happens.  Otherwise exactly three conversions are made, each exact and
    common in JSON, YAML and command-line input: ``str`` to a path type,
    ``list`` to ``tuple``, and ``int`` to ``float`` when the integer has an
    exact float value.  Container elements are checked against the element
    annotation.  A string is never accepted where a container is expected.
    """

    if hint is Any or hint is object:
        return value
    arguments = typing.get_args(hint)
    if _is_union(hint):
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
    if typing.get_origin(hint) is typing.Literal:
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
            try:
                converted = float(value)
            except OverflowError:
                raise _Mismatch("the integer is too large for a float") from None
            if converted != value:
                raise _Mismatch("the integer has no exact float value")
            return converted
        raise _Mismatch
    if _is_plain_class(hint) and issubclass(hint, PurePath):
        if isinstance(value, hint):
            return value
        if isinstance(value, str) and value and not strict:
            return hint(value)
        raise _Mismatch
    base = _container(hint)
    if base is tuple:
        if not isinstance(value, tuple) and not (isinstance(value, list) and not strict):
            raise _Mismatch
        if not arguments:
            return tuple(value)
        if len(arguments) == 2 and arguments[1] is Ellipsis:
            return tuple(_coerce(item, arguments[0], strict=strict) for item in value)
        if len(arguments) != len(value):
            raise _Mismatch
        return tuple(_coerce(item, item_hint, strict=strict) for item, item_hint in zip(value, arguments))
    if base in _MAPPINGS:
        if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
            raise _Mismatch
        item_hint = arguments[1] if arguments else Any
        return {key: _coerce(item, item_hint, strict=strict) for key, item in value.items()}
    if base is not None:
        # list, set, frozenset and Sequence keep the container type they were given.
        accepted = (list, tuple) if base is _SEQUENCE else base
        if not isinstance(value, accepted):
            raise _Mismatch
        item_hint = arguments[0] if arguments else Any
        items = [_coerce(item, item_hint, strict=strict) for item in value]
        rebuild = next(kind for kind in (list, tuple, frozenset, set) if isinstance(value, kind))
        return rebuild(items)
    if isinstance(value, hint):
        return value
    raise _Mismatch


def _render(value: Any, *, key: str, redact: bool) -> Any:
    """Return *value* as JSON data for the manifest.

    Only a path-typed value (a ``PurePath``) is treated as a path: it is
    written as POSIX text, and when ``redact`` is true an absolute one is
    replaced by the placeholder.  A ``str`` is always written verbatim,
    whatever it looks like.  Mapping keys must be strings and are written
    verbatim as well.
    """

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, enum.Enum):
        return _render(value.value, key=key, redact=redact)
    if isinstance(value, PurePath):
        text = value.as_posix().replace("\\", "/")
        return ABSOLUTE_PATH_PLACEHOLDER if redact and (value.is_absolute() or is_absolute_path(text)) else text
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {item.name: _render(getattr(value, item.name), key=key, redact=redact) for item in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        if any(not isinstance(name, str) for name in value):
            raise ValueError(f"config key {key!r} holds a mapping with a non-string key and cannot be recorded")
        return {name: _render(item, key=key, redact=redact) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_render(item, key=key, redact=redact) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_render(item, key=key, redact=redact) for item in value), key=canonical_json)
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

    def _values(self, *, redact: bool) -> dict[str, Any]:
        return {name: _render(getattr(self.value, name), key=name, redact=redact) for name in self.origins}

    @property
    def digest(self) -> Digest:
        """Digest of the resolved values, with nothing redacted.

        Two configurations that differ in any value have different digests.
        Path-typed values enter as POSIX text, so a relative path digests the
        same however its separators were spelled.  An absolute path enters as
        it is, which makes the digest specific to the machine layout.
        """

        return digest_json(self._values(redact=False))

    def to_manifest(self) -> dict[str, Any]:
        """Return ``{"values", "origins", "digest", "redacted"}`` for a build manifest.

        ``values`` is JSON data: tuples become lists, path-typed values become
        POSIX text and strings are recorded verbatim.  An absolute path in a
        path-typed value is shown as ``<absolute-path>`` so the manifest does
        not record a workstation layout.  ``redacted`` lists, sorted, the keys
        where that happened; for those keys ``values`` is not what ``digest``
        was computed from.  ``digest`` is ``ResolvedConfig.digest``.
        """

        preimage = self._values(redact=False)
        values = self._values(redact=True)
        return {
            "values": values,
            "origins": dict(self.origins),
            "digest": digest_json(preimage),
            "redacted": sorted(name for name in values if values[name] != preimage[name]),
        }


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
    except (NameError, SyntaxError) as exc:
        raise TypeError(
            f"cannot resolve the annotations of config schema {schema.__name__}: {exc}; "
            "define the schema and the types it names at module level"
        ) from exc
    keys: dict[str, tuple[Any, bool]] = {}
    for item in dataclasses.fields(schema):
        if item.init:
            try:
                _check_annotation(hints[item.name])
            except TypeError as exc:
                raise TypeError(f"config key {item.name!r} of {schema.__name__}: {exc}") from None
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
    key; see ``_coerce`` for the three conversions that are applied.  A schema
    field whose annotation cannot be fully checked raises ``TypeError`` naming
    the field, whether or not a layer sets it.  Errors raised by the schema's
    ``__post_init__`` propagate unchanged.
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
            except _Mismatch as exc:
                reason = f" ({exc})" if str(exc) else ""
                raise ValueError(
                    f"config key {key!r} in {layer.describe()}: expected {_type_name(hint)}, "
                    f"got {type(value).__name__} {value!r}{reason}"
                ) from None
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
