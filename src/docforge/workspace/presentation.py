"""Presentation target: headings become slides, text becomes bullets, and every loss is reported."""

from __future__ import annotations

import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from lxml import etree

from ..compile.backends import BackendResult, BuildContext
from ..contracts import Capability, CapabilityReport
from ..pipeline.models import ArtifactRef
from ..semantic import BlockNode, InlineNode, SemanticDocument
from ..slides import write_pptx


MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_TEXT = "{http://schemas.openxmlformats.org/drawingml/2006/main}t"

# loss name: (status, what happened to the content)
LOSSES = {
    "figure.image": ("unsupported", "images are left out; their captions are written as text"),
    "figure.caption": ("unsupported", "a figure without a caption leaves no trace on the slide"),
    "table.layout": ("degraded", "table rows are written as text lines with ' | ' between cells"),
    "math.typesetting": ("degraded", "formulas are written as their TeX source"),
    "text.formatting": ("degraded", "bold, italic and other character formatting is removed"),
    "link.target": ("unsupported", "link text is kept; the address is removed"),
    "citation.formatting": ("degraded", "citations show their source keys; no reference list is written"),
    "list.ordering": ("degraded", "ordered lists are written as plain bullets"),
    "heading.level": ("degraded", "headings below the slide level are written as bullets"),
    "slide.title": ("degraded", "text before the first heading is placed on a slide named after the title option or target"),
    "content.opaque": ("unsupported", "content the reader could not interpret is left out"),
}


@dataclass(frozen=True)
class PptxConfig:
    """``split_level``: the deepest heading level that starts a new slide (1 to 6)."""

    title: str = ""
    split_level: int = 2


def check_config(config: PptxConfig) -> None:
    if type(config.split_level) is not int or not 1 <= config.split_level <= 6:
        raise ValueError("split_level must be between 1 and 6")


@dataclass
class _Projection:
    split_level: int
    fallback: str
    slides: list[tuple[str, list[str]]] = field(default_factory=list)
    losses: dict[str, list[str]] = field(default_factory=dict)

    def lose(self, name: str, block: str) -> None:
        found = self.losses.setdefault(name, [])
        if block not in found:
            found.append(block)

    def bullet(self, text: str, block: str) -> None:
        if not text.strip():
            return
        if not self.slides:
            self.lose("slide.title", block)
            self.slides.append((self.fallback, []))
        self.slides[-1][1].append(text)

    def text(self, block: BlockNode) -> str:
        # Join before collapsing white space, so spaces between styled runs survive.
        pieces = [self._raw(block.inlines, block.id)]
        pieces.extend(self.text(child) for child in block.children)
        return " ".join(" ".join(pieces).split())

    def _raw(self, nodes: tuple[InlineNode, ...], block: str) -> str:
        parts = []
        for node in nodes:
            name = {"math": "math.typesetting", "link": "link.target", "citation": "citation.formatting",
                    "opaque": "content.opaque"}.get(node.kind)
            if name is None and node.kind not in {"text", "span", "break"}:
                name = "text.formatting"
            if name is not None:
                self.lose(name, block)
            if node.kind != "opaque":
                parts.append(self._raw(node.children, block) if node.children else node.plain())
        return "".join(parts)

    def visit(self, block: BlockNode) -> None:
        kind = block.kind
        if kind == "heading":
            title = self.text(block)
            level = int(block.attr("level", "1") or 1)
            if level <= self.split_level and title:
                self.slides.append((title, []))
            else:
                self.lose("heading.level", block.id)
                self.bullet(title, block.id)
        elif kind == "table":
            self.lose("table.layout", block.id)
            for child in block.children:
                if child.kind == "table_row":
                    self.bullet(" | ".join(self.text(cell) for cell in child.children), block.id)
                else:
                    self.visit(child)
        elif kind == "figure":
            self.lose("figure.image", block.id)
            captions = [self.text(child) for child in block.children]
            if not any(captions):
                self.lose("figure.caption", block.id)
            for caption in captions:
                self.bullet(caption, block.id)
        elif kind == "math":
            self.lose("math.typesetting", block.id)
            self.bullet(" ".join(block.plain().split()), block.id)
        elif kind == "code":
            self.lose("text.formatting", block.id)
            for line in (block.attr("code") or block.plain()).splitlines():
                self.bullet(line, block.id)
        elif kind == "opaque":
            self.lose("content.opaque", block.id)
        elif kind == "thematic_break":
            return
        else:
            if kind == "list" and block.attr("ordered") == "true":
                self.lose("list.ordering", block.id)
            if block.inlines:
                self.bullet(" ".join(self._raw(block.inlines, block.id).split()), block.id)
            for child in block.children:
                self.visit(child)


def project_slides(document: SemanticDocument, *, title: str, split_level: int = 2,
                   ) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """Return slide records for ``write_pptx`` and the block ids behind each kind of loss."""

    projection = _Projection(split_level, title)
    for block in document.blocks:
        projection.visit(block)
    if not projection.slides:
        raise ValueError("the document has no heading or text to put on a slide")
    return ([{"title": name, "bullets": bullets} for name, bullets in projection.slides], projection.losses)


def _read_back(path) -> Iterator[list[str]]:  # type: ignore[no-untyped-def]
    with zipfile.ZipFile(path) as archive:
        count = sum(name.startswith("ppt/slides/slide") for name in archive.namelist())
        for number in range(1, count + 1):
            root = etree.fromstring(archive.read(f"ppt/slides/slide{number}.xml"),
                                    parser=etree.XMLParser(resolve_entities=False, no_network=True))
            yield [node.text or "" for node in root.iter(_TEXT)]


def build_pptx(context: BuildContext) -> BackendResult:
    if context.projection is None:
        raise ValueError(f"{context.backend} requires policy.scientific")
    slides, losses = project_slides(context.projection.document, title=context.config.title or context.target,
                                    split_level=context.config.split_level)
    write_pptx(context.output, slides)
    expected = [[slide["title"], *slide["bullets"]] for slide in slides]
    if list(_read_back(context.output)) != expected:
        raise ValueError("the written slides do not hold the projected text")
    capabilities = [Capability("slides.text", "supported", "the slide text was read back from the written file")]
    capabilities += [Capability(name, LOSSES[name][0], f"{LOSSES[name][1]} ({len(blocks)} block(s))")
                     for name, blocks in sorted(losses.items())]
    return BackendResult(
        (ArtifactRef(context.artifact_id, "document", context.output_name, MEDIA_TYPE),),
        CapabilityReport(context.backend, tuple(capabilities)),
        provenance={"slides": len(slides), "losses": {name: list(blocks) for name, blocks in sorted(losses.items())}},
    )


__all__ = ["LOSSES", "PptxConfig", "build_pptx", "project_slides"]
