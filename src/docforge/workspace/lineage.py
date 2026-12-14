"""Project authorized data lineage into the inspection record the HTML page already carries.

The walk uses the receipt inputs already stored on each artifact. A reference
is included only when the target's publication policy permits that reference.
An unauthorized, unknown or unavailable input becomes a status object with no
identifier, path or payload. Selecting a derived value does not publish the
rest of an upstream table.
"""

from __future__ import annotations

from typing import Any, Callable

from ..contracts import ResourceRef, parse_ref
from ..data import DataError, DataResolver, ResolvedDatum
from ..data.resolver import json_safe
from ..data.operations import public_operation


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


def _withhold_receipt_metadata(record: dict[str, Any]) -> None:
    """A resource grant does not publish receipt parameters or limitations."""

    record.pop("parameters", None)
    record.pop("limitations", None)
    receipt = record.get("receipt")
    if isinstance(receipt, dict):
        receipt.pop("path", None)
        receipt.pop("parameters", None)
        receipt.pop("limitations", None)
        record["operation"] = receipt.get("kind")


def _public_record(datum: ResolvedDatum, authorize: Callable[[ResourceRef], bool] | None) -> dict[str, Any]:
    try:
        record = datum.to_inspection()
    except DataError:
        return _status("unavailable", datum.evidence)
    record.pop("path", None)
    record.pop("artifact", None)
    _withhold_receipt_metadata(record)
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


def _retire(resources: dict[str, Any], resolved: set[str], ref_text: str, gap: dict[str, str]) -> None:
    """Drop an unexpanded id so the page shows a status instead of a named node."""

    if ref_text in resolved:
        return
    resources.pop(ref_text, None)
    for entry in resources.values():
        if not isinstance(entry, dict):
            continue
        upstream = entry.get("upstream")
        if not isinstance(upstream, list) or ref_text not in upstream:
            continue
        entry["upstream"] = [item for item in upstream if item != ref_text]
        gaps = entry.setdefault("gaps", [])
        if gap not in gaps:
            gaps.append(dict(gap))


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
    *, authorize_operation: Callable[[ResourceRef], bool] | None = None,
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
            _withhold_receipt_metadata(entry)
            entry.pop("producer", None)
            _scrub(entry, authorize, resolver)
    roots: list[str] = []
    queue: list[tuple[str, int]] = []
    for key, entry in resources.items():
        try:
            ref = parse_ref(key)
        except ValueError:
            ref = None
        if ref is not None and ref.kind == "data" and authorize(ref):
            roots.append(key)
        if isinstance(entry, dict):
            for item in entry.get("upstream", ()):
                if isinstance(item, str):
                    queue.append((item, 1))
    root_ids = set(roots)
    seen: set[str] = set()
    resolved: set[str] = set()
    unknown: list[str] = []
    truncated: list[str] = []
    limited = False

    def absorb(ref_text: str, depth: int) -> None:
        try:
            ref = parse_ref(ref_text)
        except ValueError:
            unknown.append(ref_text)
            return
        if ref.kind != "data" or not authorize(ref):
            return
        if resolver.registry.find(ref.id) is None:
            unknown.append(ref_text)
            return
        try:
            datum = resolver.resolve(ref)
        except DataError as exc:
            if "unknown" in exc.code:
                unknown.append(ref_text)
                return
            state = "stale" if "stale" in exc.code or "unlocked" in exc.code else "unavailable"
            resources.setdefault(ref_text, _status(state, "unavailable"))
            resolved.add(ref_text)
            return
        record = _public_record(datum, authorize)
        if authorize_operation is not None and authorize_operation(ref):
            if (producer := public_operation(datum.receipt)) is not None:
                record["producer"] = producer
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
        resolved.add(ref_text)

    for ref_text in roots:
        if ref_text in seen:
            continue
        seen.add(ref_text)
        absorb(ref_text, 0)
    expanded = 0
    while queue:
        ref_text, depth = queue.pop(0)
        if ref_text in seen:
            continue
        if depth > MAX_DEPTH or expanded >= MAX_NODES:
            limited = True
            truncated.append(ref_text)
            seen.add(ref_text)
            continue
        seen.add(ref_text)
        expanded += 1
        absorb(ref_text, depth)
    for ref_text in unknown:
        if ref_text not in root_ids:
            _retire(resources, resolved, ref_text, _status("unknown", "unknown"))
    for ref_text in truncated:
        if ref_text not in root_ids:
            _retire(resources, resolved, ref_text, _status("unavailable", "truncated"))
    if limited:
        metadata["lineage_limited"] = True
