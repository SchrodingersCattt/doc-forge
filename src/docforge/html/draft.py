"""Turn a directory of manuscript sources into an offline review publication."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from ..provenance.capture import capture_files
from ..provenance.graph import EvidenceGraph
from ..provenance.lineage import Lineage
from .workbench import compile_workbench


class ReviewGraph(EvidenceGraph):
    """Source, occurrence and panel hooks shared by manuscript providers."""

    def __init__(self, directory: Path):
        super().__init__()
        self.directory = directory
        self.structures = {}

    def attach_structure(
        self, key: str, path: Path, *, frame=0, input_format=None, type_map=None
    ):
        """Attach actual evidence only. Keep the path private."""
        from .structures import StructureAsset, digest_file, structure_format

        path = Path(path)
        fmt = structure_format(path, input_format)
        if not fmt:
            return False
        node = self.nodes[key]
        digest = digest_file(path)
        if node.get("verification", {}).get("sha256", digest) != digest:
            raise ValueError("Structure digest does not match its evidence node")
        asset = StructureAsset(
            path, digest, dict(frame=frame, input_format=fmt, type_map=type_map)
        )
        self.structures.setdefault(asset.name, asset)
        node["structure"] = dict(
            asset=asset.name, format=fmt, sha256=digest, frame=frame
        )
        return True

    def add(self, k, title, status="recorded", summary="", kind="entity", **extra):
        self.nodes[k] = dict(
            title=title, status=status, summary=summary, kind=kind, **extra
        )
        return k

    def file(self, name):
        if name not in self.nodes:
            digest = hashlib.sha256((self.directory / name).read_bytes()).hexdigest()
            self.add(name, name, "verified", verification=dict(sha256=digest))
        return name

    def panel(self, panel):
        self.add(
            panel["ref"],
            panel["title"],
            stage="Figure panel",
            flow=panel.get("flow", []),
        )
        self.link(panel["resource"], panel["ref"], "used")

    def occurrence(self, selector, text, entry):
        key = self.add(
            "occ:" + selector,
            text,
            entry.get("status", "source only"),
            entry.get("summary", ""),
            "occurrence",
            verification=dict(selector=selector),
        )
        for source in entry.get("sources", []):
            self.link(source, key, "used")
            for field in ("flow", "links"):
                if self.nodes[source].get(field) and field not in self.nodes[key]:
                    self.nodes[key][field] = self.nodes[source][field]
        return key


@dataclass
class Publication:
    documents: dict[str, list[str]]
    metadata: str
    bibliography: str
    binder: Any
    evidence: EvidenceGraph
    figures: dict[str, list[dict]]
    dependencies: set[Path] = field(default_factory=set)

    def render(self, work: Path, *, deferred=False) -> dict:
        with capture_files(work, Path(__file__)) as receipt:
            manifest = compile_workbench(
                work,
                work / "preview",
                documents=self.documents,
                metadata=self.metadata,
                bibliography=self.bibliography,
                binder=self.binder,
                evidence=self.evidence,
                figures=self.figures,
                compact=True,
                defer_structures=deferred,
            )
        (work / "compile.receipt.json").write_text(
            json.dumps(receipt, indent=2), encoding="utf8"
        )
        return manifest


def read_config(path: Path | None) -> dict:
    if path is None:
        return {}
    if path.suffix == ".json":
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
    else:
        try:
            import yaml
        except ImportError as exc:
            raise ValueError(
                "Install docforge[pipeline] for YAML or use a JSON specification"
            ) from exc
        obj = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    if not isinstance(obj, dict):
        raise ValueError("Expected a mapping in the preview configuration")
    return obj


def prepare(
    draft: Path, work: Path, config: dict, provider: str | None = None
) -> Publication:
    if not draft.is_dir():
        raise ValueError(f"Draft directory not found: {draft}")
    work.mkdir(parents=True, exist_ok=True)
    if provider:
        matches = list(entry_points(group="docforge.preview", name=provider))
        if len(matches) != 1:
            raise ValueError(f"Expected one installed preview provider: {provider}")
        return matches[0].load()(draft, work, config)
    if not config:
        candidates = [
            entry.load() for entry in entry_points(group="docforge.preview.auto")
        ]
        found = [candidate for candidate in candidates if candidate.matches(draft)]
        if len(found) > 1:
            raise ValueError(
                "Multiple installed providers match this draft. Select --provider."
            )
        if found:
            return found[0](draft, work, config)
    return discover(draft, work, config)


def discover(draft: Path, work: Path, config: dict) -> Publication:
    """Use conventional filenames, with explicit overrides for other layouts."""
    draft = draft.resolve()
    inputs = set()

    def local(name):
        path = (draft / name).resolve(strict=True)
        if not path.is_relative_to(draft) or not path.is_file():
            raise ValueError(f"Source outside draft directory: {name}")
        inputs.add(path)
        return path

    spec = config.get("manuscript", {})
    sources = spec.get("main")
    si = spec.get("si")
    md = sorted(p.name for p in draft.glob("*.md"))
    if si is None:
        si = [
            n
            for n in md
            if re.fullmatch(
                r"(?:\d+\.)?(?:si|supporting-information|supplement)\.md", n, re.I
            )
        ]
    if sources is None:
        sources = [
            n
            for n in md
            if n not in si
            and re.match(r"^\d+[.-]", n)
            and not re.search(r"metadata|captions|references|\.toc\.", n, re.I)
        ]
        if not sources:
            sources = next(
                ([n] for n in ("main.md", "article.md", "manuscript.md") if n in md), []
            )
        if not sources:
            singles = [
                n for n in md if n not in si and "metadata" not in n and n != "meta.md"
            ]
            if len(singles) == 1:
                sources = singles
    if not sources or not isinstance(sources, list) or not isinstance(si, list):
        raise ValueError(
            "Specify manuscript.main and optional manuscript.si as lists of Markdown paths"
        )
    graph = ReviewGraph(work)
    lineage = Lineage(graph)
    figures = {}
    docs = {}

    def stage(path):
        name = "inputs/" + path.relative_to(draft).as_posix()
        target = work / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        return name

    def image(match, parent, doc):
        alt = match[1].split("|")[0]
        path = local(parent / unquote(match[2].strip("<> ")))
        name = stage(path)
        number = re.fullmatch(r"Figure (S?\d+)", alt)
        if number:
            key = number[1]
            if key in figures:
                raise ValueError(f"Duplicate figure number: {key}")
            panel = dict(
                id="a",
                title=path.stem,
                source=name,
                kind="image",
                image=name,
                selector="#image",
            )
            mapping = config.get("figures", {}).get(key, {})
            if not isinstance(mapping, dict):
                raise ValueError("Each figure entry must be a mapping")

            table = (
                local(mapping["csv"]) if "csv" in mapping else path.with_suffix(".csv")
            )
            if table.is_file():
                table = local(table)
                with table.open(encoding="utf-8-sig", newline="") as f:
                    header = next(csv.reader(f), [])
                if mapping and (
                    len(header) < 2
                    or (len(header) != 2 and not ("x" in mapping and "y" in mapping))
                ):
                    raise ValueError("Declare x and y columns for this table")
                if len(header) == 2 or ("x" in mapping and "y" in mapping):
                    x, y = mapping.get("x", header[0]), mapping.get("y", header[1])
                    origin = stage(table)
                    digest = hashlib.sha256(table.read_bytes()).hexdigest()
                    try:
                        points = lineage.series(work, origin, x, y, digest)
                    except ValueError:
                        if mapping:
                            raise
                    else:
                        panel = dict(
                            id="a",
                            title=mapping.get("title", path.stem),
                            kind="line",
                            renderer="echarts",
                            xLabel=x,
                            yLabel=y,
                            source=origin,
                            selector="#rows",
                            series=[dict(name=y, points=points)],
                        )
            figures[key] = [panel]
        return f"![{alt}]({name})"

    from .structures import structure_format, digest_file

    referenced = set()
    graph.source_links = {}
    labels = {}
    for doc, names in (("main", sources), ("si", si)):
        if not names:
            continue
        docs[doc] = []
        for i, name in enumerate(names):
            src = local(name)
            content = src.read_text(encoding="utf-8-sig")

            def attachment(m):
                dest = unquote(m[2])
                if ":" in dest or dest.startswith(("/", "#")):
                    return m[0]
                path = (src.parent / dest).resolve()
                if (
                    path.is_relative_to(draft)
                    and path.is_file()
                    and structure_format(path, include_ase=False)
                ):
                    rel = path.relative_to(draft).as_posix()
                    referenced.add(rel)
                    token = "DfSite" + hashlib.sha256((rel + m[0]).encode()).hexdigest()
                    graph.source_links[token] = "structure:" + rel
                    labels[token] = m[1]
                    return token
                return m[0]

            content = re.sub(r"(?<!!)\[([^\]\n]+)\]\(([^)\n]+)\)", attachment, content)
            if not i and doc == "main":
                heading = re.search(r"^#\s+(.+)$", content, re.M)
                title = spec.get("title") or (heading[1] if heading else draft.name)
                if (
                    heading
                    and heading[1] == title
                    and not spec.get("metadata")
                    and not any("meta" in n for n in md)
                ):
                    content = content[: heading.start()] + content[heading.end() :]
            content = re.sub(
                r"!\[([^\]\n]*)\]\(([^)\n]+)\)",
                lambda m: image(m, src.parent, doc),
                content,
            )
            target = f"{doc}-{i:03}.md"
            (work / target).write_text(content, encoding="utf8")
            docs[doc].append(target)
    for field, target, candidates, default in [
        (
            "metadata",
            "metadata.md",
            ["00.metadata.md", "metadata.md", "meta.md"],
            "# TITLE\n\n" + title + "\n",
        ),
        (
            "bibliography",
            "refs.json",
            ["07.references.json", "references.json", "refs.json"],
            "{}\n",
        ),
    ]:
        source = spec.get(field) or next(
            (n for n in candidates if (draft / n).is_file()), None
        )
        (work / target).write_text(
            local(source).read_text(encoding="utf-8-sig") if source else default,
            encoding="utf8",
        )

    records = list(config.get("evidence", {}).get("structures", []))
    explicit = {r["path"] for r in records}
    # Only publish structure attachments that were explicitly referenced by the draft.
    # Never scan arbitrary project folders for extra data.
    for name in sorted(referenced):
        if name in explicit:
            continue
        path = local(name)
        if structure_format(path):
            records.append({"path": name})
    for record in records:
        path = local(record["path"])
        key = graph.add(
            "structure:" + record["path"],
            record.get("title", path.name),
            "source only",
            verification={"sha256": digest_file(path)},
        )
        if graph.attach_structure(
            key,
            path,
            frame=record.get("frame", 0),
            type_map=record.get("type_map"),
            input_format=record.get("format"),
        ):
            graph.nodes[key]["status"] = "verified"
        else:
            graph.nodes[key]["summary"] = (
                "Optional structure provider or format unavailable."
            )
        if "figure" in record:
            figure = str(record["figure"])
            if figure not in figures:
                raise ValueError("Unknown figure " + figure)
            graph.link(key, "figure:" + figure, "used")

    class Binder:
        TOKEN = re.compile(r"DfSite[0-9a-f]{64}")

        def value(self, doc, paragraph, text, offset):
            if text in labels:
                return {"entity": graph.source_links[text], "display": labels[text]}

        def cell(self, n, row, col, text):
            return {
                "summary": f"Manuscript table {n}, row {row}, column {col}. No external record declared."
            }

    return Publication(
        docs, "metadata.md", "refs.json", Binder(), graph, figures, inputs
    )
