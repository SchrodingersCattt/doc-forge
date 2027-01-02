"""Receipt-backed queries independent of document compilation."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from ..contracts import ResourceRef, Receipt
from ..data import (
    Impact,
    Lineage,
    Trace,
    UsageRecord,
    UsageSet,
    import_artifact,
    read_registry,
    read_usage,
    recorded_run,
)
from ..data.operations import OperationDescription, describe_script
from .graph import EvidenceGraph


@dataclass(frozen=True)
class ProvenanceStore:
    """Local snapshot. Reopen after recording additional runs."""

    lineage: Lineage
    usage: tuple[UsageSet | UsageRecord, ...] = ()

    @classmethod
    def open(
        cls,
        root: str | Path,
        *,
        usage: Iterable[str | Path | UsageSet | UsageRecord] = (),
    ) -> ProvenanceStore:
        records = tuple(
            read_usage(root, item) if isinstance(item, (str, Path)) else item
            for item in usage
        )
        return cls(Lineage(root, read_registry(root)), records)

    def trace(self, ref: ResourceRef | str) -> EvidenceGraph:
        return EvidenceGraph.from_trace(self.lineage.trace(ref))

    def impact(self, ref: ResourceRef | str) -> EvidenceGraph:
        impact = self.lineage.impact(ref, self.usage)
        graph = EvidenceGraph(str(impact.ref))
        for name in [impact.ref, *("data:" + row.id for row in impact.derived)]:
            graph.add_hop(self.lineage.trace(name).hops[0])
        for row in impact.consumers:
            graph.nodes[row.consumer] = {
                "kind": "occurrence",
                "title": row.consumer,
                "outdated": row.outdated,
            }
            graph.link(
                "data:" + row.artifact,
                row.consumer,
                "used",
                use=row.use,
                outdated=row.outdated,
            )
        return graph


__all__ = [
    "EvidenceGraph",
    "OperationDescription",
    "describe_script",
    "ProvenanceStore",
    "Receipt",
    "ResourceRef",
    "Lineage",
    "Trace",
    "Impact",
    "UsageRecord",
    "UsageSet",
    "recorded_run",
    "import_artifact",
]
