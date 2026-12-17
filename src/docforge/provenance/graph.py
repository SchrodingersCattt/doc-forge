"""Local graph contract. Disclosure to another audience is a separate operation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..contracts import digest_json
from ..data import Trace, TraceHop


@dataclass
class EvidenceGraph:
    """Edges point from source to use. Node keys are opaque within this snapshot."""

    root: str = ""
    nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    edges: list[dict[str, Any]] = field(default_factory=list)

    def link(self, source: str, target: str, relation: str, **details: Any) -> None:
        self.edges.append(
            dict(details, source=source, target=target, relation=relation)
        )

    def add_hop(self, hop: TraceHop) -> None:
        key = "data:" + hop.artifact
        if hop.state == "unavailable":
            key += "@" + str(hop.version or hop.payload_digest)
        self.nodes[key] = dict(
            kind="entity",
            title=hop.artifact,
            status=hop.evidence,
            verification=hop.to_dict(),
        )
        if not hop.receipt_digest:
            return
        step = "activity:" + hop.receipt_digest
        params = hop.parameters or {}
        desc = params.get("operation_description") or {}
        if not isinstance(desc, dict):
            desc = {}
        self.nodes[step] = dict(
            kind="activity",
            title=desc.get("title") or hop.receipt_kind,
            summary=desc.get("summary", ""),
            status=hop.evidence,
            verification={
                "actor": hop.actor,
                "receipt": hop.receipt_digest,
                "parameters": params,
            },
        )
        self.link(step, key, "generated")
        for item in hop.inputs:
            if item.artifact:
                src = "data:" + item.artifact
                if item.current is not True:
                    from ..contracts import parse_ref

                    src += "@" + str(parse_ref(item.ref).version or item.digest)
            else:
                src = "input:" + digest_json(item.to_dict())
            self.nodes.setdefault(
                src,
                dict(
                    kind="entity",
                    title=item.artifact or item.role,
                    status="unknown" if item.current is not False else "unavailable",
                    verification=item.to_dict(),
                ),
            )
            self.link(src, step, "used", **item.to_dict())

    @classmethod
    def from_trace(cls, trace: Trace) -> EvidenceGraph:
        graph = cls(trace.ref)
        for hop in trace.hops:
            graph.add_hop(hop)
        return graph

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "docforge.provenance.v1",
            "root": self.root,
            "nodes": self.nodes,
            "edges": self.edges,
        }
