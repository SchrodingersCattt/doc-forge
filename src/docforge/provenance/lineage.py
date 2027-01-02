"""Build versioned evidence from capture_files receipts and numeric CSV records."""

from __future__ import annotations

import csv
import hashlib
import math
from pathlib import Path

from .graph import EvidenceGraph


class Lineage:
    """Attach observed operations and row selectors to a local evidence graph."""

    def __init__(self, graph: EvidenceGraph):
        self.graph = graph
        self.versions: dict[tuple[str, str], str] = {}

    def file(self, name: str, digest: str) -> str:
        key = self.versions.get((name, digest))
        if key is None:
            key = f"artifact:{digest}:{name}"
            self.graph.nodes[key] = dict(
                kind="entity",
                title=name,
                status="observed",
                verification={"sha256": digest},
            )
            self.versions[name, digest] = key
        return key

    def observe(self, receipt: dict, summary: str = "") -> str:
        """Keep identical content written again as a separate output occurrence."""
        if receipt["schema"] != "docforge.python-opens.v1":
            raise ValueError("Unsupported capture receipt")
        graph = self.graph
        key = f"capture:{len(graph.nodes)}"
        if key in graph.nodes:
            raise ValueError("Conflicting capture identity")
        graph.nodes[key] = dict(
            kind="activity",
            title=receipt["script"]["name"],
            status="observed",
            summary=summary,
            verification=receipt,
        )
        for name, digest in receipt["inputs"].items():
            graph.link(self.file(name, digest), key, "used")
        for name, digest in receipt["outputs"].items():
            output = f"{key}:output:{name}"
            graph.nodes[output] = dict(
                kind="entity",
                title=name,
                status="observed",
                verification={"sha256": digest},
            )
            self.versions[name, digest] = output
            graph.link(key, output, "generated")
        return key

    def series(self, root: Path, name: str, x: str, y: str, digest: str) -> list[dict]:
        """Bind each point to its actual input version and CSV record (header = 1)."""
        import io

        root = root.resolve()
        path = (root / name).resolve(strict=True)
        if not path.is_relative_to(root) or Path(name).is_absolute():
            raise ValueError("CSV outside input root")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Stale CSV: {name}")
        reader = csv.reader(
            io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True
        )
        header = next(reader, [])
        if x == y or header.count(x) != 1 or header.count(y) != 1:
            raise ValueError("Missing or ambiguous columns")
        ix, iy = header.index(x), header.index(y)
        source = self.file(name, digest)
        points = []
        for number, record in enumerate(reader, 2):
            if len(record) != len(header):
                raise ValueError(f"Invalid record {number}")
            a, b = float(record[ix]), float(record[iy])
            if not math.isfinite(a) or not math.isfinite(b):
                raise ValueError(f"Non-finite record {number}")
            points.append(
                dict(
                    x=a,
                    y=b,
                    resource=source,
                    row=number,
                    field=y,
                    selector=f"#row[{number}]/{y}",
                )
            )
        if not points:
            raise ValueError("Empty CSV")
        return points
