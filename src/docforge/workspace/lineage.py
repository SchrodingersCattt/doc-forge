"""Project authorized data lineage into the inspection record the HTML page already carries.

The walk uses the receipt inputs already stored on each artifact. A reference
is included only when the target's publication policy permits that reference.
An unauthorized, unknown or unavailable input becomes a status object with no
identifier, path or payload. Selecting a derived value does not publish the
rest of an upstream table.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from ..contracts import ResourceRef, is_absolute_path, is_known_kind, parse_ref
from ..data import DataError, DataResolver, ResolvedDatum
from ..data.resolver import json_safe


MAX_NODES = 24
MAX_DEPTH = 8
_ROW = "row["


def _status(state: str, evidence: str) -> dict[str, str]:
    return {"state": state, "evidence": evidence}


def _gap(resolver: DataResolver, ref: ResourceRef) -> dict[str, str]:
    # HTML states are current, stale, unknown and unavailable. A node the
    # policy does not grant is unavailable and carries no identifier.
    if resolver.registry.find(ref.id) is None:
        return _status("unknown", "unknown")
    return _status("unavailable", "unavailable")


def _selector_exposes_row(selector: str) -> bool:
    return selector.startswith(_ROW) and "/" not in selector


def _private_text(value: Any) -> bool:
    if isinstance(value, str):
        return is_absolute_path(value) or value.startswith("file:")
    if isinstance(value, Mapping):
        return any(_private_text(key) or _private_text(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_private_text(item) for item in value)
    return False


def _unauthorized_text(value: Any, authorize: Callable[[ResourceRef], bool]) -> bool:
    if isinstance(value, str) and ":" in value and is_known_kind(value.partition(":")[0]):
        try:
            ref = parse_ref(value)
        except ValueError:
            return False
        return not authorize(ref)
    if isinstance(value, Mapping):
        return any(_unauthorized_text(key, authorize) or _unauthorized_text(item, authorize) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_unauthorized_text(item, authorize) for item in value)
    return False


def _public_record(datum: ResolvedDatum, authorize: Callable[[ResourceRef], bool] | None) -> dict[str, Any]:
    try:
        record = datum.to_inspection()
    except DataError:
        return _status("unavailable", datum.evidence)
    record.pop("path", None)
    record.pop("artifact", None)
    receipt = record.get("receipt")
    parameters = None
    if isinstance(receipt, dict):
        receipt.pop("path", None)
        record["operation"] = receipt.get("kind")
        parameters = receipt.get("parameters")
        if parameters is not None and (
            _private_text(parameters) or (authorize is not None and _unauthorized_text(parameters, authorize))
        ):
            receipt.pop("parameters", None)
            receipt.pop("limitations", None)
            parameters = None
        elif parameters is not None:
            record["parameters"] = parameters
    upstream: list[Any] = []
    gaps: list[Any] = []
    if datum.receipt is not None:
        seen: set[str] = set()
        for binding in datum.receipt.inputs:
            try:
                ref = parse_ref(binding.ref)
            except ValueError:
                gaps.append(_status("unknown", "unknown"))
                continue
            if authorize is not None and not authorize(ref):
                gaps.append(ref)
                continue
            text = str(ref)
            if text not in seen:
                seen.add(text)
                upstream.append(text)
    record["upstream"] = upstream
    record["_gap_refs"] = gaps
    record["state"] = datum.dom_state
    record["evidence"] = datum.evidence
    if _selector_exposes_row(datum.selector):
        record.pop("value", None)
        record.pop("keys", None)
    elif isinstance(record.get("value"), (dict, list)) and datum.kind == "record" and not datum.selector:
        record.pop("value", None)
        record["payload"] = "withheld"
    if isinstance(record.get("value"), list) and len(record["value"]) > 8:
        record["value"] = record["value"][:8]
        record["payload"] = "truncated"
    return record


def _scrub(entry: dict[str, Any], authorize: Callable[[ResourceRef], bool], resolver: DataResolver) -> None:
    upstream = []
    gaps = [item for item in entry.get("gaps", []) if isinstance(item, dict)]
    for item in entry.get("upstream", ()):
        if not isinstance(item, str):
            continue
        try:
            ref = parse_ref(item)
        except ValueError:
            gaps.append(_status("unknown", "unknown"))
            continue
        if ref.kind != "data" or authorize(ref):
            upstream.append(item)
        else:
            gaps.append(_gap(resolver, ref))
    if "upstream" in entry or upstream:
        entry["upstream"] = upstream
    if gaps:
        entry["gaps"] = gaps


def expand_lineage(
    metadata: dict[str, Any], resolver: DataResolver, authorize: Callable[[ResourceRef], bool],
) -> None:
    """Add permitted upstream records and replace the rest with a status."""

    resources = metadata.setdefault("resources", {})
    if not isinstance(resources, dict):
        return
    for key, entry in list(resources.items()):
        if isinstance(entry, dict):
            resources[key] = {**entry, "upstream": list(entry.get("upstream", ()))} if "upstream" in entry else dict(entry)
    for entry in resources.values():
        if isinstance(entry, dict):
            _scrub(entry, authorize, resolver)
    queue: list[tuple[str, int]] = []
    for key, entry in resources.items():
        try:
            ref = parse_ref(key)
        except ValueError:
            ref = None
        if ref is not None and ref.kind == "data" and authorize(ref):
            queue.append((key, 0))
        if isinstance(entry, dict):
            for item in entry.get("upstream", ()):
                if isinstance(item, str):
                    queue.append((item, 1))
    seen: set[str] = set()
    limited = False
    while queue and len(seen) < MAX_NODES:
        ref_text, depth = queue.pop(0)
        if ref_text in seen or depth > MAX_DEPTH:
            if depth > MAX_DEPTH:
                limited = True
            continue
        seen.add(ref_text)
        try:
            ref = parse_ref(ref_text)
        except ValueError:
            continue
        if ref.kind != "data" or not authorize(ref):
            continue
        try:
            datum = resolver.resolve(ref)
        except DataError as exc:
            state = "stale" if "stale" in exc.code or "unlocked" in exc.code else (
                "unknown" if "unknown" in exc.code else "unavailable"
            )
            evidence = "unknown" if state == "unknown" else "unavailable"
            resources.setdefault(ref_text, _status(state, evidence))
            continue
        record = _public_record(datum, authorize)
        gaps = [_gap(resolver, ref) for ref in record.pop("_gap_refs", ())]
        if gaps:
            record["gaps"] = gaps
        for item in record.get("upstream", ()):
            if isinstance(item, str):
                queue.append((item, depth + 1))
        record = json_safe(record)
        previous = resources.get(ref_text)
        if isinstance(previous, dict):
            if _selector_exposes_row(ref.selector):
                record.pop("value", None)
            for name in ("record", "units", "label", "rows"):
                if name in previous:
                    record[name] = previous[name]
        resources[ref_text] = record
        if len(seen) >= MAX_NODES:
            limited = True
    if limited:
        metadata["lineage_limited"] = True
