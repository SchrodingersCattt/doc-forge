from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from docforge.compile import BuildRequest, compile_targets, plan_build, run_plan
from docforge.contracts import digest_bytes, digest_json
from docforge.docxmd.verify import _soffice
from docforge.workspace import pdf_engine


def _spec(root: Path) -> dict:
    (root / "paper.md").write_text("# Synthetic report\n\nRenderer identity.\n", encoding="utf-8")
    return {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "paper", "source": {"format": "markdown", "inputs": ["paper.md"]},
                       "outputs": ["docx", "html", "pdf"]}],
        "policy": {"scientific": {}, "compile": {"backends": {"scientific-pdf": {"engine": "auto"}}}},
    }


def test_pdf_records_resolved_auto_engine_in_snapshot_and_provenance(tmp_path):
    if not _soffice():
        pytest.skip("this native-render check requires LibreOffice")
    fitz = pytest.importorskip("pymupdf")
    result = compile_targets(tmp_path, _spec(tmp_path), BuildRequest(formats=("docx", "pdf"), strict=True))
    assert result.success, result.pipeline.report
    manifest = json.loads(result.manifest.read_bytes())
    identity = manifest["toolchain"]["pdf_renderers"]["paper"]
    assert identity == pdf_engine.resolve_pdf_renderer("libreoffice").to_dict()
    assert identity["engine"] == "libreoffice" and identity["version"]
    assert identity["binary_digest"].startswith("sha256:") and "executable" not in identity
    pin = result.plan.snapshot.get("toolchain", "scientific")
    assert pin.digest == digest_json(manifest["toolchain"])
    recorded = manifest["stages"]["compile.paper.pdf"]["provenance"]["compile"]["backend_provenance"]
    assert recorded["renderer"] == identity
    with fitz.open(result.manifest.parent / "paper.pdf") as doc:
        assert "Renderer identity." in doc[0].get_text()


def test_change_of_planned_renderer_fails_before_invocation(tmp_path, monkeypatch):
    renderer = pdf_engine.PdfRenderer("libreoffice", "1.0", digest_bytes(b"renderer-a"), Path("office"))
    monkeypatch.setattr(pdf_engine, "resolve_pdf_renderer", lambda requested: renderer)
    plan = plan_build(_spec(tmp_path), BuildRequest(formats=("docx", "pdf"), strict=True), workspace=tmp_path)
    renderer = replace(renderer, version="2.0")
    called = []
    monkeypatch.setattr("docforge.workspace.backends._libreoffice_pdf", lambda *args: called.append(True))
    result = run_plan(plan, tmp_path)
    assert not result.success and not called
    assert any("PDF renderer changed after planning" in item.message for item in result.pipeline.diagnostics)
    assert not (tmp_path / "dist").exists()


def test_html_only_preview_never_queries_the_pdf_engine(tmp_path, monkeypatch):
    def unexpected(requested):
        pytest.fail("HTML preview queried a native PDF engine")

    monkeypatch.setattr(pdf_engine, "resolve_pdf_renderer", unexpected)
    plan = plan_build(_spec(tmp_path), BuildRequest(formats=("html",), publish=False), workspace=tmp_path)
    assert "pdf_renderers" not in plan.scientific.toolchain
