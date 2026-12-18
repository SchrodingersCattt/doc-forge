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
        self.add(panel["ref"], panel["title"])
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

    def render(self, work: Path) -> dict:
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
            table = (
                local(mapping["csv"]) if "csv" in mapping else path.with_suffix(".csv")
            )
            if table.is_file():
                table = local(table)
                with table.open(encoding="utf-8-sig", newline="") as f:
                    header = next(csv.reader(f), [])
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

    for doc, names in (("main", sources), ("si", si)):
        if not names:
            continue
        docs[doc] = []
        for i, name in enumerate(names):
            src = local(name)
            content = src.read_text(encoding="utf-8-sig")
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

    class Binder:
        TOKEN = re.compile(r"(?!)")

        def cell(self, n, row, col, text):
            return {
                "summary": f"Manuscript table {n}, row {row}, column {col}. No external record declared."
            }

    return Publication(
        docs, "metadata.md", "refs.json", Binder(), graph, figures, inputs
    )
