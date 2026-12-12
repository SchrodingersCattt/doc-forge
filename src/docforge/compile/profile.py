"""Compile settings stored under ``PipelineSpec.policy["compile"]``.

::

    {"compile": {
      "permitted_overrides": ["line_numbers", "title"],
      "backends": {"markdown-docx": {"template": "templates/base.docx", "metadata": "manuscript/metadata.md"}},
      "targets":  {"si": {"markdown-docx": {"numbering_prefix": "S"}}},
      "profiles": {
        "draft":      {"backends": {"markdown-docx": {"line_numbers": "on"}}},
        "submission": {"backends": {"markdown-docx": {"line_numbers": "off"}},
                       "targets":  {"si": {"markdown-docx": {"native_toc": true}}}}
      }}}

``backends`` holds option values by backend name and feeds the ``project``
layer.  ``targets`` holds them by target id and backend name and feeds the
``target`` layer.  The values directly under ``compile`` apply to every
request; a selected profile is merged over them key by key.

A profile selects option values.  It cannot declare a document, a source or
an output: targets are the ``documents`` of the pipeline spec and nothing
else.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .source import PlanningError


_SETTINGS_KEYS = ("permitted_overrides", "backends", "targets", "profiles")
_PROFILE_KEYS = ("backends", "targets")
_TARGET_DECLARATIONS = frozenset({"documents", "source", "sources", "inputs", "outputs", "depends_on", "stages"})


def _unknown_keys(where: str, value: Mapping[str, Any], allowed: tuple[str, ...]) -> None:
    unknown = sorted(str(key) for key in value if key not in allowed)
    if not unknown:
        return
    declared = [key for key in unknown if key in _TARGET_DECLARATIONS]
    if declared:
        raise PlanningError(
            f"{where} must not declare {', '.join(declared)}: targets, their sources and their outputs are the "
            "'documents' of the pipeline spec; a profile only selects option values"
        )
    raise PlanningError(f"{where} has unknown key(s): {', '.join(unknown)} (allowed: {', '.join(allowed)})")


def _option_values(where: str, value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise PlanningError(f"{where} must be a mapping from option name to value, got {type(value).__name__}")
    return dict(value)


def _backend_values(where: str, value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, Mapping):
        raise PlanningError(f"{where} must be a mapping from backend name to option values, got {type(value).__name__}")
    for name in value:
        if name in _TARGET_DECLARATIONS:
            raise PlanningError(
                f"{where} must not declare {name}: targets, their sources and their outputs are the 'documents' "
                "of the pipeline spec; a profile only selects option values"
            )
    return {str(name): _option_values(f"{where}.{name}", item) for name, item in value.items()}


def _target_values(where: str, value: Any, documents: frozenset[str]) -> dict[str, dict[str, dict[str, Any]]]:
    if not isinstance(value, Mapping):
        raise PlanningError(f"{where} must be a mapping from target id to backend values, got {type(value).__name__}")
    unknown = sorted(str(name) for name in value if name not in documents)
    if unknown:
        raise PlanningError(
            f"{where} names {', '.join(unknown)}, which is not a document of the pipeline spec "
            f"(documents: {', '.join(sorted(documents)) or 'none'})"
        )
    return {str(name): _backend_values(f"{where}.{name}", item) for name, item in value.items()}


@dataclass(frozen=True)
class CompileProfile:
    """Option values of one named profile, or the values common to all requests."""

    backends: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    targets: Mapping[str, Mapping[str, Mapping[str, Any]]] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, where: str, value: Any, documents: frozenset[str], allowed: tuple[str, ...]) -> "CompileProfile":
        if not isinstance(value, Mapping):
            raise PlanningError(f"{where} must be a mapping, got {type(value).__name__}")
        _unknown_keys(where, value, allowed)
        return cls(
            backends=_backend_values(f"{where}.backends", value.get("backends", {})),
            targets=_target_values(f"{where}.targets", value.get("targets", {}), documents),
        )

    def declared(self) -> Iterable[tuple[str, str, Mapping[str, Any]]]:
        """Yield ``(where, backend name, values)`` for every option mapping, for validation."""

        for backend, values in self.backends.items():
            yield f"backends.{backend}", backend, values
        for target, by_backend in self.targets.items():
            for backend, values in by_backend.items():
                yield f"targets.{target}.{backend}", backend, values


@dataclass(frozen=True)
class CompileSettings:
    """The parsed ``policy["compile"]`` mapping.

    ``permitted_overrides`` is ``None`` when the key is absent, which permits
    a request to override any option.  A list, also an empty one, permits
    only the options it names.
    """

    permitted_overrides: tuple[str, ...] | None = None
    common: CompileProfile = field(default_factory=CompileProfile)
    profiles: Mapping[str, CompileProfile] = field(default_factory=dict)

    @classmethod
    def from_policy(cls, value: Any, *, documents: Iterable[str]) -> "CompileSettings":
        """Validate ``policy["compile"]``; ``None`` (no compile settings) gives the defaults."""

        if value is None:
            return cls()
        where = "policy.compile"
        if not isinstance(value, Mapping):
            raise PlanningError(f"{where} must be a mapping, got {type(value).__name__}")
        known = frozenset(documents)
        _unknown_keys(where, value, _SETTINGS_KEYS)
        permitted: tuple[str, ...] | None = None
        if "permitted_overrides" in value:
            raw = value["permitted_overrides"]
            if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)) or any(not isinstance(item, str) for item in raw):
                raise PlanningError(f"{where}.permitted_overrides must be a list of option names, got {raw!r}")
            permitted = tuple(raw)
        profiles = value.get("profiles", {})
        if not isinstance(profiles, Mapping):
            raise PlanningError(f"{where}.profiles must be a mapping from profile name to profile, got {type(profiles).__name__}")
        return cls(
            permitted_overrides=permitted,
            common=CompileProfile.from_mapping(where, value, known, _SETTINGS_KEYS),
            profiles={
                str(name): CompileProfile.from_mapping(f"{where}.profiles.{name}", item, known, _PROFILE_KEYS)
                for name, item in profiles.items()
            },
        )

    def profile(self, name: str | None) -> CompileProfile:
        """Return the named profile; ``None`` selects no profile; an unknown name is an error."""

        if name is None:
            return CompileProfile()
        if name not in self.profiles:
            raise PlanningError(
                f"unknown compile profile {name!r} (profiles: {', '.join(sorted(self.profiles)) or 'none declared'})"
            )
        return self.profiles[name]

    def layer_values(self, profile: CompileProfile, target: str, backend: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return the ``project`` and ``target`` layer values for one target and backend.

        The profile's values replace the common values key by key.
        """

        project = {**self.common.backends.get(backend, {}), **profile.backends.get(backend, {})}
        specific = {
            **self.common.targets.get(target, {}).get(backend, {}),
            **profile.targets.get(target, {}).get(backend, {}),
        }
        return project, specific


__all__ = ["CompileProfile", "CompileSettings"]
