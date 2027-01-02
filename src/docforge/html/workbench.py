"""Compile an offline review bundle from strict scientific HTML targets.

All records and panels supplied by the application must already be authorized
for this audience. Only packaged runtimes, never provider-supplied code, run.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import io
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import unquote

from lxml import etree, html

from ..figures.interactive import validate_panel
from ..pipeline.models import confined_path
from ..provenance import EvidenceGraph
from .assets import BASE_CSS, THEME_CSS, static
from .contract import check_html_contract
from .sanitize import script_json


def _add(parent, tag, text=None, **attrs):
    node = etree.SubElement(parent, tag, attrib=attrs)
    node.text = text
    return node


def _plain(element):
    return "".join(
        t for t in element.xpath(".//text()[not(ancestor::annotation)]")
    ).strip()


def _stamp(el, key, cls):
    el.set("class", (el.get("class", "") + " " + cls).strip())
    el.set("data-evidence", key)
    if el.tag != "button":
        el.set("tabindex", "0")
        el.set("role", "button")


def _digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _stage(root, tmp, documents, metadata, bibliography):
    from ..compile import BuildRequest, compile_targets, load_spec
    from ..data import DataRegistry, candidate_lock, write_lock, write_registry

    def stage(name):
        src = confined_path(root, name, allow_missing=False)
        out = tmp / src.relative_to(root)
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, out)
        return src

    stage(metadata)
    stage(bibliography)
    spec = []
    images = {}
    for doc, paths in documents.items():
        source = {"format": "markdown", "inputs": paths}
        target = {"id": doc, "source": source, "outputs": ["html"]}
        if doc == "si":
            source["citations_from"] = "main"
            target["depends_on"] = ["main"]
        spec.append(target)
        for name in paths:
            src = stage(name)
            for img in re.findall(
                r"!\[[^\n]*?\]\(\s*<?([^)>\n]+)>?\s*\)",
                src.read_text(encoding="utf-8-sig"),
            ):
                file = stage(
                    (src.parent / unquote(img.strip())).resolve().relative_to(root)
                )
                images[_digest(file)] = file.relative_to(root).as_posix()
    registry = DataRegistry()
    write_registry(tmp, registry)
    write_lock(tmp, candidate_lock(tmp, registry))
    backend = dict(
        metadata=metadata,
        bibliography=bibliography,
        citation_inheritance="continue",
        citation_format="superscript",
    )
    policy = {"scientific": {}, "compile": {"backends": {"scientific-html": backend}}}
    (tmp / "docforge.pipeline.json").write_text(
        json.dumps(
            {"schema": "docforge.pipeline.v1", "documents": spec, "policy": policy}
        ),
        encoding="utf8",
    )
    result = compile_targets(
        tmp,
        load_spec(tmp),
        BuildRequest(targets=tuple(documents), formats=("html",), strict=True),
        output_dir=tmp / "release",
    )
    if not result.success:
        raise ValueError(result.pipeline.report)
    return result.manifest.parent, images


_XREF = re.compile(r"\b(Figures?|Tables?)\s+(S?\d+)([a-z]?)(?:[–-](S?\d+)([a-z]?))?\b")


def _annotate(el, doc, binder, evidence):
    # Only text nodes can be split. Leave equations, citation links and their
    # accessibility annotations intact, including hidden MathML source.
    paragraph = ""
    spans = []
    for part in el.xpath(".//text()[not(ancestor::annotation)]"):
        node = part.getparent()
        owner = node.getparent() if part.is_tail else node
        if not any(
            a.tag in {"a", "math", "cite", "sup", "button"}
            for a in [owner, *owner.iterancestors()]
        ):
            spans.append((part, len(paragraph)))
        paragraph += part
    for part, offset in spans:
        refs = list(_XREF.finditer(part))
        tokens = [(m.start(), m.end(), m) for m in refs]
        for m in binder.TOKEN.finditer(part):
            if not any(x.start() <= m.start() < x.end() for x in refs):
                tokens.append((m.start(), m.end(), None))
        prev = part.getparent()
        slot = "tail" if part.is_tail else "text"
        pos = 0
        for start, end, ref in sorted(tokens):
            text = part[start:end]
            if ref:
                kind = "figure" if ref[1].startswith("Fig") else "table"
                if offset + start == 0 and part[end:].startswith("."):
                    continue
                if kind == "table" and not ref[2].startswith("S"):
                    continue
                link = etree.Element("a")
                letter = ref[3]
                key = ref[2]
                path = "si" if key.startswith("S") else "main"
                target = f"panel-{key}-{letter}" if letter else f"{kind}-{key}"
                link.set("href", f"{path}.html#{target}")
            else:
                entry = binder.value(doc, paragraph, text, offset + start)
                if not entry:
                    continue
                selector = f"{doc}#{el.get('id')}:{offset + start}"
                text = entry.get("display", text)
                if entry.get("entity") and "display" in entry:
                    key = entry["entity"]
                    if key not in evidence.nodes:
                        raise ValueError("Unknown structure")
                    link = etree.Element("button")
                else:
                    key = evidence.occurrence(selector, text, entry)
                    link = etree.Element("span")
                _stamp(link, key, "wb-value")
            setattr(prev, slot, str(part[pos:start]))
            link.text = text
            if slot == "tail":
                prev.addnext(link)
            else:
                prev.insert(0, link)
            prev, slot, pos = link, "tail", end
        if pos:
            prev.tail = str(part[pos:])


def _bind(article, doc, binder, evidence):
    for p in article.xpath(".//p[not(ancestor::table)] | .//caption"):
        if (p.get("id") or "").startswith("df-b-bib-"):
            continue
        _annotate(p, doc, binder, evidence)
    for n, table in enumerate(article.xpath(".//table"), 1):
        label = "S" + str(n) if doc == "si" else str(n)
        box = html.Element("div", {"class": "wb-table", "id": "table-" + label})
        table.addprevious(box)
        box.append(table)
        caption = table.find("caption")
        key = "table:" + label
        evidence.nodes[key] = dict(
            kind="entity",
            title="Table " + label,
            summary=_plain(caption) if caption is not None else "",
            status="imported",
        )
        table_binding = getattr(binder, "table", None)
        if callable(table_binding):
            entry = table_binding(doc, n) or {}
            for field in (
                "status",
                "summary",
                "links",
                "flow",
                "stage",
                "preview",
                "verification",
            ):
                if field in entry:
                    evidence.nodes[key][field] = entry[field]
            for parent in entry.get("sources", []):
                if parent not in evidence.nodes:
                    raise ValueError(f"Unresolved input for {key}")
                evidence.link(parent, key, "used")
        if caption is None:
            caption = html.Element("caption")
            table.insert(0, caption)
        button = html.Element("button")
        button.text = "Table " + label
        button.tail, caption.text = "  " + (caption.text or ""), None
        caption.insert(0, button)
        _stamp(button, key, "wb-table-title")
        sources = set()
        for row, tr in enumerate(table.xpath(".//tr[td]"), 1):
            for col, td in enumerate(tr.xpath("./td"), 1):
                text = _plain(td)
                entry = binder.cell(n, row, col, text)
                selector = f"{key}/r{row}c{col}"
                ref = evidence.occurrence(selector, text, entry)
                if entry.get("source"):
                    sources.add(evidence.file(entry["source"]))
                handle = html.Element("span")
                handle.text, td.text = td.text, None
                handle.extend(list(td))
                td.append(handle)
                _stamp(handle, ref, "wb-cell")
        for source in sorted(sources):
            evidence.link(source, key, "used")


def _figure(fig, key, panels, evidence, source, root):
    fig.set("data-figure", key)
    img = fig.find("img")
    figref = "figure:" + key
    evidence.nodes[figref] = dict(
        kind="entity", title="Figure " + key, status="imported"
    )
    image_id = evidence.file(source)
    evidence.nodes[figref]["flow"] = evidence.nodes[image_id].get("flow", [])
    evidence.link(image_id, figref, "used")
    tabs = html.Element("div", {"class": "wb-tabs", "id": "figure-" + key})
    fig.insert(0, tabs)
    _stamp(_add(tabs, "button", "Figure " + key), figref, "wb-figure-title")
    _add(
        tabs, "button", "Explore panels", **{"data-toggle": "", "aria-pressed": "false"}
    )
    _add(tabs, "a", "Open separately ↗", href=f"figures/{key}.html")
    grid = html.Element("div", {"class": "wb-grid", "hidden": ""})
    img.addnext(grid)
    if any(p.get("renderer") == "echarts" for p in panels):
        fig.set("data-renderer", "echarts")
        if panels[0].get("publicationFirst"):
            fig.set("data-original", "true")
            columns = panels[0].get("columns", 2)
            if type(columns) is not int or columns not in (1, 2, 3):
                raise ValueError("Unsupported panel column count")
            grid.set("style", f"--cols:{columns}")
        caption = fig.find("figcaption")
        if caption is not None and _plain(caption) == "Figure " + key:
            fig.remove(caption)
    if not panels:
        raise ValueError(f"Figure {key} has no panels")
    if len(set(p["id"] for p in panels)) != len(panels):
        raise ValueError("duplicate panel identity")
    for p in panels:
        p["ref"] = figref + "/" + p["id"]
        p["resource"] = evidence.file(p["source"])
        if p.get("evidenceKey"):
            if p["evidenceKey"] not in evidence.nodes:
                raise ValueError("Unresolved panel source")
            p["resource"] = p["evidenceKey"]
        evidence.panel(p)
        for series in p.get("series", []):
            for point in series.get("points", []):
                if point.get("source"):
                    point["resource"] = evidence.file(point.pop("source"))
        if p["kind"] == "image":
            image = confined_path(root, p["image"], allow_missing=False)
            fmt = "png" if image.suffix.lower() == ".png" else "jpeg"
            if "crop" in p:
                from PIL import Image

                rect = p.pop("crop")
                with Image.open(image) as original:
                    x0, y0, x1, y1 = rect
                    if not (
                        0 <= x0 < x1 <= original.width
                        and 0 <= y0 < y1 <= original.height
                    ):
                        raise ValueError("Image crop outside source")
                    buffer = io.BytesIO()
                    original.crop(rect).save(buffer, format="PNG")
                    data, fmt = buffer.getvalue(), "png"
            else:
                data = image.read_bytes()
            p["image"] = f"data:image/{fmt};base64," + base64.b64encode(data).decode()
        if p["kind"] == "scene":
            from ..figures.atomaestro import prepare

            if any(
                key not in evidence.nodes for key in p.get("siteResources", {}).values()
            ):
                raise ValueError("Unresolved site selector")
            if "structureKey" in p:
                node = evidence.nodes[p["structureKey"]]
                asset = node["structure"]["asset"]
                if asset not in evidence.structures:
                    raise ValueError("Missing registered structure")
                p["scene"] = {"asset": asset}
            else:
                p["scene"] = prepare(root, p["scene"])
        validate_panel(p)
        if p.get("renderer") == "echarts":
            for series in p["series"]:
                for point in series.get("points", []):
                    for c in point.get("contributors", []):
                        if (
                            c.get("resource") not in evidence.nodes
                            or not c.get("selector")
                            or not c.get("label")
                        ):
                            raise ValueError("Missing contributing record")
            if p["kind"] not in {"line", "scatter", "bar", "sankey"}:
                raise ValueError("Unsupported ECharts panel")
            for series in p["series"]:
                if "samples" in series:
                    if series["resource"] not in evidence.nodes:
                        raise ValueError("Missing sample table")
                    continue
                if not series["points"] or any(
                    point.get("resource", p["resource"]) not in evidence.nodes
                    for point in series["points"]
                ):
                    raise ValueError("Point source is unresolved")


def _page(tree, out, doc, index, panels, assets, standalone=False, compact=False):
    prefix = "../" if standalone else ""
    head, body = tree.find("head"), tree.find("body")
    for tag in tree.xpath(
        "//script | //style | //meta[@http-equiv] | //footer[@class='df-page-footer']"
    ):
        tag.getparent().remove(tag)
    if standalone:
        for a in tree.xpath("//a[@href]"):
            if not a.get("href").startswith(("#", "https:", "http:")):
                a.set("href", "../" + a.get("href"))
        tree.xpath("//div[@class='wb-tabs']/a")[0].set(
            "href", prefix + doc + ".html#figure-" + out.stem
        )
        tree.xpath("//div[@class='wb-tabs']/a")[0].text = "Read in context"
    _add(head, "meta", **{"http-equiv": "Content-Security-Policy", "content": _CSP})
    if compact:
        _add(head, "style", assets["reader.css"].decode())
        from PIL import Image

        for fig in tree.xpath("//figure[@data-figure]"):
            key = fig.get("data-figure")
            img = fig.find("img")
            raw = base64.b64decode(img.get("src").split(",", 1)[1])
            asset = "plate-" + key + ".png"
            full = out.parent / prefix / "assets" / asset
            with Image.open(io.BytesIO(raw)) as picture:
                picture.save(full, format="PNG")
                picture.thumbnail((850, 680) if doc == "main" else (510, 390))
                thumb = io.BytesIO()
                picture.save(thumb, format="WEBP", quality=76)
            img.set(
                "src",
                "data:image/webp;base64," + base64.b64encode(thumb.getvalue()).decode(),
            )
            img.set("data-full", prefix + "assets/" + asset)
            img.set("loading", "lazy")
            img.set("decoding", "async")
    else:
        _add(head, "link", rel="stylesheet", href=prefix + "assets/reader.css")
    if "echarts.min.js" in assets:
        body.set("class", (body.get("class", "") + " wb-paper").strip())
    nav = html.Element("nav", {"class": "wb-bar"})
    body.insert(0, nav)
    _add(nav, "strong", "Doc-Forge")
    for name, label in [
        ("index", "Contents"),
        ("main", "Article"),
        ("si", "Supporting information"),
    ]:
        if name == "si" and not index.get("has_si", True):
            continue
        a = _add(nav, "a", label, href=prefix + name + ".html")
        if name == doc and not standalone:
            a.set("aria-current", "page")
    if compact:
        descriptors = {
            k: [
                {field: p[field] for field in ("id", "kind", "renderer") if field in p}
                for p in ps
            ]
            for k, ps in panels.items()
        }
        config = dict(
            figures=descriptors, standalone=standalone, compact=True, prefix=prefix
        )
        scripts = ["records.js", *_CORE]
    else:
        config = dict(graph=index, figures=panels, standalone=standalone)
        scripts = [n for n in assets if n.endswith(".js")]
        if not any(p["kind"] == "scene" for ps in panels.values() for p in ps):
            scripts = [n for n in scripts if n in _CORE]
        if any(p.get("renderer") == "echarts" for ps in panels.values() for p in ps):
            scripts.insert(0, "echarts.min.js")
        scripts = list(dict.fromkeys(scripts))
    _add(body, "script", script_json(config), type="application/json", id="wb-data")
    for name in scripts:
        _add(body, "script", src=prefix + "assets/" + name)
    _save(tree, out, scripts)


_CORE = ("provenance.js", "source-links.js", "figures.js", "workbench.js")
_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; base-uri 'none'; form-action 'none'; object-src 'none'"
)


def _save(tree, path, scripts):
    payload = html.tostring(tree, encoding="utf-8", doctype="<!DOCTYPE html>")
    parser = html.HTMLParser(encoding="utf-8", no_network=True, huge_tree=True)
    readback = html.document_fromstring(payload, parser=parser)
    prefix = "../" if path.parent.name == "figures" else ""
    if readback.xpath("//script[not(@type='application/json')]/@src") != [
        prefix + "assets/" + x for x in scripts
    ]:
        raise ValueError("untrusted script reference")
    if readback.xpath(
        "//script[not(@type='application/json') and (text() or not(@src))] | //iframe | //object | //base"
    ):
        raise ValueError("unexpected active content")
    if readback.xpath("//meta[@http-equiv]/@content") != [_CSP]:
        raise ValueError("incorrect runtime policy")
    path.write_bytes(payload)


def compile_workbench(
    root: Path,
    out: Path,
    *,
    documents: dict[str, list[str]],
    metadata: str,
    bibliography: str,
    binder: Any,
    evidence: EvidenceGraph,
    figures: dict[str, list[dict]],
    compact: bool = False,
    defer_structures: bool = False,
) -> dict:
    """Publish linked local pages. The application owns source selection and disclosure."""
    root = root.resolve()
    for sub in ("assets", "figures", "data"):
        (out / sub).mkdir(parents=True, exist_ok=True)
    assets = {"reader.css": (BASE_CSS + THEME_CSS + static("workbench.css")).encode()}
    structures = getattr(evidence, "structures", {})
    if structures and not compact:
        raise ValueError("Structure attachments require compact mode")
    if structures or any(
        p["kind"] == "scene" for group in figures.values() for p in group
    ):
        from ..figures.atomaestro import assets as scene_assets

        assets.update(scene_assets())
    if any(p.get("renderer") == "echarts" for ps in figures.values() for p in ps):
        for name in (
            "echarts.min.js",
            "echarts-LICENSE.txt",
            "echarts-NOTICE.txt",
            "echarts-LICENSE-d3.txt",
        ):
            assets[name] = static(name).encode()
    assets.update({name: static(name).encode() for name in _CORE})
    for name, data in assets.items():
        (out / "assets" / name).write_bytes(data)
    if not defer_structures:
        for name, asset in structures.items():
            (out / "assets" / (name + ".js")).write_bytes(asset.read_bytes())
    pages = {}
    with TemporaryDirectory() as tmp:
        release, images = _stage(root, Path(tmp), documents, metadata, bibliography)
        for doc in documents:
            path = release / (doc + ".html")
            if not check_html_contract(path).ok:
                raise ValueError("invalid base HTML")
            tree = html.document_fromstring(
                path.read_bytes(),
                parser=html.HTMLParser(
                    encoding="utf8", no_network=True, huge_tree=True
                ),
            )
            article = tree.find(".//article")
            _bind(article, doc, binder, evidence)
            groups = {}
            nav = html.Element("div", {"class": "wb-nav"})
            article.find("header").addnext(nav)
            if doc == "main":
                for key, node in evidence.nodes.items():
                    if (
                        key.startswith("structure:")
                        and "structure" in node
                        and key not in getattr(evidence, "source_links", {}).values()
                        and not any(edge["source"] == key for edge in evidence.edges)
                    ):
                        _stamp(_add(nav, "button", node["title"]), key, "wb-structure")
            for h in article.xpath("./section/h2"):
                _add(nav, "a", _plain(h), href="#" + h.get("id"))
            for fig in article.xpath(".//figure[img]"):
                img = fig.find("img")
                alt = img.get("alt", "")
                if not alt.startswith("Figure "):
                    continue
                key = alt.split()[1]
                if not re.fullmatch(r"S?\d+", key):
                    raise ValueError("invalid figure number")
                source = images[
                    hashlib.sha256(
                        base64.b64decode(img.get("src").split(",", 1)[1])
                    ).hexdigest()
                ]
                groups[key] = figures[key]
                _figure(fig, key, figures[key], evidence, source, root)
            pages[doc] = (tree, groups)
    graph = evidence.to_dict()
    graph["has_si"] = "si" in documents
    (out / "data/evidence.json").write_text(script_json(graph), encoding="utf8")
    if compact:
        (out / "assets/records.js").write_text(
            "window.DocForgeRecords=JSON.parse("
            + script_json(script_json(graph))
            + ");",
            encoding="utf8",
        )
        for key, group in figures.items():
            if not re.fullmatch(r"S?\d+", key):
                raise ValueError("Invalid panel key")
            for ordinal, panel in enumerate(group):
                name = f"panel-{key}-{ordinal}"
                export = panel
                if panel["kind"] == "image":
                    raw = base64.b64decode(panel["image"].split(",", 1)[1])
                    if panel["source"] == images.get(hashlib.sha256(raw).hexdigest()):
                        export = dict(panel, image=None)
                payload = script_json(script_json(export))
                (out / "assets" / (name + ".js")).write_text(
                    f'window.DocForgePanels["{name}"]=JSON.parse({payload});',
                    encoding="utf8",
                )
    index = html.fromstring(
        "<html><head><meta charset='utf-8'><title>Research Workbench</title></head><body></body></html>"
    )
    _add(
        index.find("head"),
        "meta",
        **{"http-equiv": "Content-Security-Policy", "content": _CSP},
    )
    _add(index.find("head"), "link", rel="stylesheet", href="assets/reader.css")
    sheet = _add(index.find("body"), "main", **{"class": "wb-sheet"})
    _add(sheet, "strong", "RESEARCH WORKBENCH  /  LOCAL REVIEW")
    _add(sheet, "h1", _plain(pages["main"][0].find(".//article/header/h1")))
    _add(
        sheet,
        "p",
        "Select a highlighted value to inspect its sources. Open a figure to explore its panels.",
    )
    for doc, (tree, groups) in pages.items():
        _add(
            sheet,
            "a",
            "Read article →" if doc == "main" else "Supporting information →",
            href=doc + ".html",
        )
        for key, group in groups.items():
            # Copy the page shell and only this figure, including its original caption.
            shell = copy.deepcopy(tree)
            article = shell.find(".//article")
            fig = article.xpath(".//figure[@data-figure=$key]", key=key)[0]
            caption = fig.getnext()
            article.clear()
            article.append(fig)
            if (
                caption is not None
                and caption.tag == "p"
                and _plain(caption).startswith("Figure ")
            ):
                article.append(caption)
            _page(
                shell,
                out / f"figures/{key}.html",
                doc,
                graph,
                {key: group},
                assets,
                True,
                compact,
            )
        _page(tree, out / f"{doc}.html", doc, graph, groups, assets, compact=compact)
    _add(sheet, "h2", "Figures")
    for key in (k for _, groups in pages.values() for k in groups):
        _add(
            sheet,
            "a",
            f"Figure {key}  ·  {figures[key][0]['title']}",
            href=f"figures/{key}.html",
        )
    _save(index, out / "index.html", [])
    manifest = {
        "schema": "docforge.workbench.v1",
        "files": {
            f.relative_to(out).as_posix(): _digest(f)
            for f in sorted(out.rglob("*"))
            if f.is_file() and f.name != "manifest.json"
        },
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf8")
    return manifest
