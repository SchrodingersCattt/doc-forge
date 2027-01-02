"""Ordered Markdown inputs for one scientific target."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from PIL import Image
from docx import Document

from docforge.cli import main
from docforge.compile import BuildRequest, PlanningError, compile_targets, load_spec, plan_build
from docforge.contracts import digest_bytes
from docforge.data import DataRegistry, candidate_lock, recorded_run, write_lock, write_registry
from docforge.workspace.markdown_sources import join_markdown_sources


def _lock(root: Path) -> None:
    registry = DataRegistry()
    write_registry(root, registry)
    write_lock(root, candidate_lock(root, registry))


def _spec(root: Path, documents: list[dict], scientific: dict | None = None) -> None:
    payload = {
        "schema": "docforge.pipeline.v1",
        "documents": documents,
        "policy": {"scientific": scientific or {}, "compile": {"backends": {}}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(payload), encoding="utf-8")


def _png(path: Path, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (6, 4), color).save(path)


def test_ordered_fragments_keep_directory_images_and_source_lines(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _png(root / "left" / "plot.png", (255, 0, 0))
    _png(root / "right" / "plot.png", (0, 0, 255))
    with recorded_run(root, id="measure") as run:
        run.write_json("metric", "metric.json", {"value": 1.5, "unit": "m"})
    write_lock(root, candidate_lock(root, DataRegistry()))
    # recorded_run already wrote the registry; reload the lock from that registry.
    from docforge.data import read_registry

    write_lock(root, candidate_lock(root, read_registry(root)))
    (root / "left" / "a.md").write_text("# One\n\n![Left plot](plot.png)\n", encoding="utf-8")
    (root / "right" / "b.md").write_text(
        "# Two\n\nThe reading is {{df reading data:metric#/value decimals=1}}.\n\n![Right plot](plot.png)\n",
        encoding="utf-8",
    )
    _spec(root, [{
        "id": "main",
        "source": {"format": "markdown", "inputs": ["left/a.md", "right/b.md"]},
        "outputs": ["html"],
    }], {"targets": {"main": {"public_evidence": ["data:metric#/value"]}}})
    result = compile_targets(root, load_spec(root), BuildRequest(strict=True))
    assert result.success, result.pipeline.report
    page = (result.manifest.parent / "main.html").read_text(encoding="utf-8")
    from lxml import html

    document = html.fromstring(page)
    images = document.xpath("//img/@src")
    assert len(images) == 2
    colors = []
    for src in images:
        payload = src.split(",", 1)[1]
        import base64
        from io import BytesIO
        colors.append(Image.open(BytesIO(base64.b64decode(payload))).getpixel((0, 0))[:3])
    assert colors == [(255, 0, 0), (0, 0, 255)]
    metadata = json.loads(document.get_element_by_id("df-metadata").text)
    occurrence = metadata["occurrences"]["occurrence:main/reading"]
    assert occurrence["source"] == "right/b.md"
    assert occurrence["line"] == 3
    assert occurrence["source_file_revision"] == digest_bytes((root / "right" / "b.md").read_bytes())
    identity = result.plan.scientific.targets["main"].source_identity
    assert [item[0] for item in identity] == ["left/a.md", "right/b.md"]


def test_reordering_or_resplitting_changes_input_identity(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _lock(root)
    (root / "left").mkdir()
    (root / "right").mkdir()
    (root / "left" / "a.md").write_text("Same.\n\n", encoding="utf-8")
    (root / "right" / "b.md").write_text("Same.\n\n", encoding="utf-8")
    documents = [{
        "id": "main", "source": {"format": "markdown", "inputs": ["left/a.md", "right/b.md"]}, "outputs": ["html"],
    }]
    _spec(root, documents)
    forward = plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)
    documents[0]["source"]["inputs"] = ["right/b.md", "left/a.md"]
    _spec(root, documents)
    backward = plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)
    assert forward.snapshot.digest != backward.snapshot.digest
    assert forward.scientific.targets["main"].revision != backward.scientific.targets["main"].revision

    single = tmp_path / "single"
    single.mkdir()
    _lock(single)
    joined = "Same.\n\n\n\nSame.\n\n"
    (single / "body.md").write_text(joined, encoding="utf-8")
    _spec(single, [{"id": "main", "source": {"format": "markdown", "inputs": ["body.md"]}, "outputs": ["html"]}])
    whole = plan_build(load_spec(single), BuildRequest(formats=("html",)), workspace=single)
    assert whole.scientific.targets["main"].source_identity == ()
    assert whole.scientific.targets["main"].revision != forward.scientific.targets["main"].revision


def test_missing_escape_and_duplicate_anchors_are_errors(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _lock(root)
    (root / "left").mkdir()
    (root / "right").mkdir()
    (root / "left" / "a.md").write_text("\\label{sec:dup}\n", encoding="utf-8")
    (root / "right" / "b.md").write_text("\\label{sec:dup}\n", encoding="utf-8")
    _spec(root, [{
        "id": "main", "source": {"format": "markdown", "inputs": ["left/a.md", "right/b.md"]}, "outputs": ["html"],
    }])
    with pytest.raises(ValueError, match="anchor 'sec:dup'"):
        plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)

    _spec(root, [{
        "id": "main", "source": {"format": "markdown", "inputs": ["missing.md"]}, "outputs": ["html"],
    }])
    with pytest.raises(PlanningError, match="does not exist"):
        plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)

    _spec(root, [{
        "id": "main", "source": {"format": "markdown", "inputs": ["../outside.md"]}, "outputs": ["html"],
    }])
    with pytest.raises(PlanningError, match="workspace"):
        plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)


def test_image_paths_with_spaces_follow_the_parser(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _lock(root)
    _png(root / "left" / "figure 1.png", (10, 20, 30))
    _png(root / "right" / "figure 1.png", (200, 10, 10))
    (root / "left" / "a.md").write_text("# One\n\n![Left](figure 1.png)\n", encoding="utf-8")
    (root / "right" / "b.md").write_text("# Two\n\n![Right](figure 1.png)\n", encoding="utf-8")
    _spec(root, [{
        "id": "main",
        "source": {"format": "markdown", "inputs": ["left/a.md", "right/b.md"]},
        "outputs": ["html"],
    }])
    result = compile_targets(root, load_spec(root), BuildRequest(strict=True))
    assert result.success, result.pipeline.report
    from lxml import html
    import base64

    page = html.fromstring((result.manifest.parent / "main.html").read_bytes())
    colors = []
    for src in page.xpath("//img/@src"):
        colors.append(Image.open(BytesIO(base64.b64decode(src.split(",", 1)[1]))).getpixel((0, 0))[:3])
    assert colors == [(10, 20, 30), (200, 10, 10)]


def test_multiline_comment_keeps_the_second_image_on_its_own_file(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _lock(root)
    _png(root / "left" / "plot.png", (10, 20, 30))
    _png(root / "right" / "plot.png", (200, 10, 10))
    (root / "left" / "a.md").write_text("# One\n\n![Left](plot.png)\n", encoding="utf-8")
    (root / "right" / "b.md").write_text(
        "<!-- internal note\nsecond line -->\n![Right](plot.png)\n",
        encoding="utf-8",
    )
    _spec(root, [{
        "id": "main",
        "source": {"format": "markdown", "inputs": ["left/a.md", "right/b.md"]},
        "outputs": ["html"],
    }])
    result = compile_targets(root, load_spec(root), BuildRequest(strict=True))
    assert result.success, result.pipeline.report
    from lxml import html
    import base64

    page = html.fromstring((result.manifest.parent / "main.html").read_bytes())
    colors = []
    for src in page.xpath("//img/@src"):
        colors.append(Image.open(BytesIO(base64.b64decode(src.split(",", 1)[1]))).getpixel((0, 0))[:3])
    assert colors == [(10, 20, 30), (200, 10, 10)]


def test_join_uses_the_given_snapshot_and_parser_image_tokens(tmp_path: Path) -> None:
    snapshot = tmp_path / "snapshot"
    live = tmp_path / "live"
    for root, left, right in (
        (
            snapshot,
            "# One\n\n```\n![Skipped](not a figure.png)\n```\n",
            "# Two\n\n![Right](figure 1.png)\n",
        ),
        (live, "# Replaced after the snapshot\n", "# Also replaced\n"),
    ):
        root.mkdir()
        (root / "left").mkdir()
        (root / "right").mkdir()
        (root / "left" / "a.md").write_text(left, encoding="utf-8")
        (root / "right" / "b.md").write_text(right, encoding="utf-8")
        _png(root / "right" / "figure 1.png", (1, 2, 3))
    joined = join_markdown_sources(snapshot, "main", ("left/a.md", "right/b.md"))
    assert "Replaced after the snapshot" not in joined.text
    assert "```\n![Skipped](not a figure.png)\n```" in joined.text
    assert "![Right](../right/figure 1.png)" in joined.text
    assert "![Right](../right/figure)" not in joined.text


def test_ordered_markdown_docx_keeps_body_figures_and_citation_order(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _lock(root)
    _png(root / "left" / "plot.png", (10, 20, 30))
    _png(root / "right" / "plot.png", (200, 10, 10))
    (root / "left" / "a.md").write_text("# One\n\nSee \\cite{alpha}.\n\n![Left](plot.png)\n", encoding="utf-8")
    (root / "right" / "b.md").write_text("# Two\n\nSee \\cite{beta}.\n\n![Right](plot.png)\n", encoding="utf-8")
    _spec(root, [{
        "id": "main",
        "source": {"format": "markdown", "inputs": ["left/a.md", "right/b.md"]},
        "outputs": ["docx"],
    }])
    result = compile_targets(root, load_spec(root), BuildRequest(strict=True))
    assert result.success, result.pipeline.report
    docx = result.manifest.parent / "main.docx"
    paragraphs = [paragraph.text.strip() for paragraph in Document(docx).paragraphs if paragraph.text.strip()]
    assert paragraphs.count("One") == 1 and paragraphs.count("Two") == 1
    assert paragraphs.index("One") < paragraphs.index("Two")
    body = "\n".join(paragraphs)
    assert body.count("alpha") == 1 and body.count("beta") == 1
    assert body.index("alpha") < body.index("beta")
    media = [name for name in ZipFile(docx).namelist() if name.startswith("word/media/")]
    assert len(media) == 2


def test_python_and_cli_plans_match_for_ordered_markdown(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _lock(root)
    (root / "left").mkdir()
    (root / "right").mkdir()
    (root / "left" / "a.md").write_text("# One\n", encoding="utf-8")
    (root / "right" / "b.md").write_text("# Two\n", encoding="utf-8")
    _spec(root, [{
        "id": "main", "source": {"format": "markdown", "inputs": ["left/a.md", "right/b.md"]}, "outputs": ["html"],
    }])
    python = plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)
    assert main(["compile", "--workspace", str(root), "--plan"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["snapshot"]["digest"] == python.snapshot.digest

def test_crlf_image_span_keeps_original_byte_pin(tmp_path: Path) -> None:
    from docforge.workspace.markdown_sources import join_markdown_sources
    _png(tmp_path / "two" / "plot.png", (1, 2, 3))
    (tmp_path / "one.md").write_bytes(b"# Heading\r\n")
    raw = b"An introduction.\r\n\r\n![Reading](plot.png)\r\n"
    (tmp_path / "two" / "two.md").write_bytes(raw)
    joined = join_markdown_sources(tmp_path, "doc", ("one.md", "two/two.md"))
    assert "![Reading](two/plot.png)" in joined.text
    assert joined.identity[-1][1] == digest_bytes(raw)


@pytest.mark.parametrize("newline", [b"\r\n", b"\r", b"\n"])
def test_image_offsets_match_parser_newlines(tmp_path: Path, newline: bytes) -> None:
    (tmp_path / "part").mkdir()
    (tmp_path / "start.md").write_bytes(b"Introduction")
    raw = newline.join([b"Paragraph", b"", b"![Figure](image.png)"])
    (tmp_path / "part/body.md").write_bytes(raw)
    _png(tmp_path / "part/image.png", (1, 2, 3))
    joined = join_markdown_sources(tmp_path, "main", ("start.md", "part/body.md"))
    assert "Paragraph\n\n![Figure](part/image.png)" in joined.text
    assert b"\r" not in joined.text.encode()
