"""The structured request "compile these targets with this configuration".

The command line, a Python caller and a later web client all submit the same
``BuildRequest``.  It names targets and options; it never carries a command
to run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from ..contracts import canonical_json, validate_id


_FIELDS = ("targets", "profile", "formats", "overrides", "strict", "publish")


def _ids(value: Any, label: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"build request {label} must be a list of names, got {type(value).__name__} {value!r}")
    names = tuple(validate_id(item, label=f"build request {label} entry") for item in value)
    repeated = sorted({item for item in names if names.count(item) > 1})
    if repeated:
        raise ValueError(f"build request {label} lists {', '.join(repeated)} more than once")
    return names


@dataclass(frozen=True)
class BuildRequest:
    """One compile request.

    ``targets``    document ids of the pipeline spec; empty means every document.
    ``profile``    name of a profile under ``policy.compile.profiles``, or ``None``.
    ``formats``    output formats to build; ``None`` means each target's declared ``outputs``.
    ``overrides``  option values for the ``override`` layer, by option name.  A
                   value applies to every selected backend that has the option.
    ``strict``     treat every warning as a failure (see ``docs/compile.md``).
    ``publish``    replace the publication directory on success; ``False`` leaves
                   the verified build in its staging directory.
    """

    targets: tuple[str, ...] = ()
    profile: str | None = None
    formats: tuple[str, ...] | None = None
    overrides: Mapping[str, Any] = field(default_factory=dict)
    strict: bool = False
    publish: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "targets", _ids(self.targets, "targets"))
        if self.profile is not None and (not isinstance(self.profile, str) or not self.profile.strip()):
            raise ValueError(f"build request profile must be a non-empty name, got {self.profile!r}")
        if self.formats is not None:
            formats = _ids(self.formats, "formats")
            if not formats:
                raise ValueError("build request formats must not be empty; omit it to build each target's declared outputs")
            object.__setattr__(self, "formats", formats)
        if not isinstance(self.overrides, Mapping) or any(not isinstance(key, str) for key in self.overrides):
            raise ValueError("build request overrides must be a mapping from option name to value")
        overrides = dict(self.overrides)
        try:
            canonical_json(overrides)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"build request overrides must be JSON data: {exc}") from None
        object.__setattr__(self, "overrides", overrides)
        for name in ("strict", "publish"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"build request {name} must be true or false, got {getattr(self, name)!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "targets": list(self.targets),
            "profile": self.profile,
            "formats": None if self.formats is None else list(self.formats),
            "overrides": dict(self.overrides),
            "strict": self.strict,
            "publish": self.publish,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "BuildRequest":
        """Rebuild a request from ``to_dict`` data; an unknown key is refused."""

        if not isinstance(value, Mapping):
            raise ValueError(f"build request must be a mapping, got {type(value).__name__}")
        unknown = sorted(str(key) for key in value if key not in _FIELDS)
        if unknown:
            raise ValueError(f"build request has unknown field(s): {', '.join(unknown)}")
        return cls(
            targets=value.get("targets", ()),
            profile=value.get("profile"),
            formats=value.get("formats"),
            overrides=value.get("overrides", {}),
            strict=value.get("strict", False),
            publish=value.get("publish", True),
        )


__all__ = ["BuildRequest"]
