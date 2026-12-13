"""Apply a target's disclosure policy to its combined HTML inspection metadata."""

from __future__ import annotations

from typing import Any, Mapping

from ..contracts import is_known_kind, parse_occurrence, parse_ref
from .policy import TargetPolicy


def public_inspection(
    metadata: Mapping[str, Any], *, policy: TargetPolicy, document: str, handles: set[str],
) -> dict[str, Any]:
    """Keep explicit evidence grants and handles the target itself renders."""
    def permits(text: str) -> bool:
        return text in handles or policy.permits(parse_ref(text))

    def visible(value: Any) -> bool:
        if isinstance(value, Mapping) and "ref" in value:
            # Remove an entire evidence record so its other fields do not
            # disclose the referenced artifact's version or contents.
            return visible(value["ref"])
        if not isinstance(value, str) or ":" not in value or not is_known_kind(value.partition(":")[0]):
            return True
        try:
            return permits(value)
        except ValueError:
            return True  # Ordinary inspection text can start with a resource kind.

    def redact(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {key: redact(item) for key, item in value.items() if visible(key) and visible(item)}
        if isinstance(value, (list, tuple)):
            return [redact(item) for item in value if visible(item)]
        return value

    resources = {}
    for key, resource in metadata.get("resources", {}).items():
        if not permits(key) or not visible(resource):
            continue
        entry = dict(resource)
        kind = parse_ref(key).kind
        if kind == "claim":
            if "evidence" in entry:
                entry["evidence"] = [item for item in entry["evidence"] if policy.permits(parse_ref(item["ref"]))]
            entry["upstream_issues"] = [
                {field: value for field, value in issue.items()
                 if field != "reason" and (field != "via" or value == "evidence" or permits(f"relation:{value}"))}
                for issue in entry.get("upstream_issues", ()) if permits(f"claim:{issue['claim']}")
            ]
            if "review" in entry:
                entry["review"] = {key: value for key, value in entry["review"].items() if key in {"state", "verdict"}}
        elif kind == "relation":
            for field in ("source", "target"):
                if (claim := entry.get(field)) and not permits(f"claim:{claim}"):
                    del entry[field]
            entry.pop("note", None)
        elif kind == "figure" and "capabilities" in entry:
            report = entry["capabilities"]
            entry["capabilities"] = {
                "subject": report["subject"],
                "capabilities": [{"name": item["name"], "status": item["status"]} for item in report["capabilities"]],
            }
        cleaned = redact(entry)
        if kind == "data":
            # These are payload fields already authorized by their containing resource.
            cleaned.update((field, entry[field]) for field in ("value", "record", "keys") if field in entry)
        resources[key] = cleaned

    public = {
        "resources": resources,
        "occurrences": {
            key: {**redact(entry), **({"display": entry["display"]} if "display" in entry else {})}
            for key, entry in metadata.get("occurrences", {}).items()
            if parse_occurrence(key).document_id == document and "ref" in entry and visible(entry)
        },
        "relations": {key: redact(entry) for key, entry in metadata.get("relations", {}).items()
                      if permits(key) and visible(entry)},
    }
    if metadata.get("lineage_limited") is True:
        public["lineage_limited"] = True
    return public
