from __future__ import annotations
import json

import pytest

from docforge.html.draft import ReviewGraph
from docforge.html.local import publication


def test_optional_provider_missing(tmp_path, monkeypatch):
    from docforge.html import structures

    monkeypatch.setattr(structures, "structure_format", lambda *a: None)
    graph = ReviewGraph(tmp_path)
    key = graph.add("structure:a", "Sample")
    assert not graph.attach_structure(key, tmp_path / "missing.cif")
    assert "structure" not in graph.nodes[key]


def test_attachment_rejects_mismatched_digest(tmp_path, monkeypatch):
    from docforge.html import structures

    monkeypatch.setattr(structures, "structure_format", lambda *a: "xyz")
    path = tmp_path / "sample.xyz"
    path.write_text("not the declared contents")
    graph = ReviewGraph(tmp_path)
    graph.add("item", "Sample", verification={"sha256": "0" * 64})
    with pytest.raises(ValueError, match="digest"):
        graph.attach_structure("item", path)


@pytest.mark.parametrize("deferred", [True, False])
def test_declared_asset(tmp_path, deferred, monkeypatch):
    pytest.importorskip("mat_viewer.render.structure_preview")
    monkeypatch.setenv("DOCFORGE_STRUCTURE_CACHE", str(tmp_path / "cache"))
    draft = tmp_path / "draft"
    draft.mkdir()
    (draft / "article.md").write_text("# Synthetic\n\nA coordinate test.\n")
    path = draft / "sample.xyz"
    path.write_text("2\nexample\nH 0 0 0\nH 0 0 0.74\n")
    config = {"evidence": {"structures": [{"path": "sample.xyz"}]}}
    files, deps = publication(
        draft, tmp_path / "build", config, None, deferred=deferred
    )
    assert path in deps
    assert not any(name.endswith(".xyz") for name in files)
    graph = json.loads(files["/data/evidence.json"].read_text())
    ref = graph["nodes"]["structure:sample.xyz"]["structure"]
    asset = files["/assets/" + ref["asset"] + ".js"]
    data = asset.read_bytes()
    assert b"occupancy" in data and b"sample.xyz" not in data
    assert str(tmp_path).encode() not in data
    assert "wb-structure" in files["/main.html"].read_text(encoding="utf8")
    assert len(list((tmp_path / "cache").glob("*.json"))) == 1


def test_markdown_link_and_site_identity(tmp_path):
    pytest.importorskip("mat_viewer.render.structure_preview")
    draft = tmp_path / "draft"
    draft.mkdir()
    (draft / "main.md").write_text("# Title\n\nInspect [sites](example.xyz).\n")
    (draft / "example.xyz").write_text("2\nexample\nH 0 0 0\nH 0 0 0.74\n")
    files, _ = publication(draft, tmp_path / "work", {}, None, deferred=True)
    from lxml import html

    doc = html.parse(files["/main.html"])
    assert doc.xpath(
        '//button[@data-evidence="structure:example.xyz" and text()="sites"]'
    )
    src = next(
        asset for name, asset in files.items() if name.startswith("/assets/structure-")
    )
    (draft / "example.xyz").write_text("different")
    with pytest.raises(ValueError, match="digest"):
        src.read_bytes()
