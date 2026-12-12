"""Strict readers for the JSON and YAML files the audit package consumes.

Policies, artifact maps and evidence files are repository content and are
treated as untrusted input.  A file that says something twice (a repeated
object key) or that holds a value JSON cannot express (NaN, infinity) is
refused instead of being read one of two possible ways.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"object key {key!r} appears twice")
        result[key] = value
    return result


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name} is not JSON")


def parse_json(payload: bytes, *, label: str) -> Any:
    """Parse *payload* as strict UTF-8 JSON; raise ``ValueError`` naming *label* otherwise.

    Repeated object keys, NaN and infinities are errors.  A UTF-8 byte order
    mark is accepted.
    """

    try:
        return json.loads(payload.decode("utf-8-sig"), object_pairs_hook=_unique_object, parse_constant=_refuse_constant)
    except (ValueError, RecursionError) as exc:
        # ValueError covers bad UTF-8, bad JSON, a repeated key and an over-long
        # integer literal; RecursionError is a document nested too deeply.
        raise ValueError(f"{label} is not strict UTF-8 JSON: {exc}") from exc


def _parse_yaml(payload: bytes, *, label: str) -> Any:
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            f"{label}: YAML files need the optional PyYAML dependency (the 'pipeline' extra); use a JSON file otherwise"
        ) from exc

    class UniqueKeyLoader(yaml.SafeLoader):
        """``SafeLoader`` that refuses a mapping with a repeated key."""

        def construct_mapping(self, node: Any, deep: bool = False) -> Any:
            seen: list[Any] = []
            for key_node, _value_node in node.value:
                key = self.construct_object(key_node, deep=True)
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"mapping key {key!r} appears twice", key_node.start_mark,
                    )
                seen.append(key)
            return super().construct_mapping(node, deep=deep)

    try:
        return yaml.load(payload.decode("utf-8-sig"), Loader=UniqueKeyLoader)  # noqa: S506 - a SafeLoader subclass
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ValueError(f"{label} is not valid YAML: {' '.join(str(exc).split())}") from exc


def read_structured(path: Path | str, *, label: str) -> Any:
    """Read a JSON file, or a YAML file when the suffix is ``.yaml`` / ``.yml``.

    A missing file raises ``FileNotFoundError``; a file that cannot be read
    or parsed raises ``ValueError``.  Both name *label*, never more of the
    path than the caller passed in.
    """

    path = Path(path)
    try:
        payload = path.read_bytes()
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"{label} not found: {path}") from exc
    except OSError as exc:
        raise ValueError(f"{label} cannot be read: {path} ({exc.strerror or type(exc).__name__})") from exc
    if path.suffix.casefold() in {".yaml", ".yml"}:
        return _parse_yaml(payload, label=label)
    return parse_json(payload, label=label)


__all__ = ["parse_json", "read_structured"]
