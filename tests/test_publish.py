"""Verify-then-publish: atomic writes, verification gates, and exit codes."""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

import pytest
from docx import Document

from docforge.cli import main as cli_main
from docforge.docxdiff.package import Package
from docforge.pipeline.models import ValidationReport
from docforge.publish import VerificationError, publish_file, publish_files, staging_path


def _leftovers(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir() if path.name.startswith("."))


# -- Package.write ---------------------------------------------------------


def test_package_write_failure_leaves_no_destination(tmp_path: Path, monkeypatch) -> None:
    package = Package({"[Content_Types].xml": b"<Types/>", "word/document.xml": b"<w:document/>"})
    output = tmp_path / "out.docx"
    original = zipfile.ZipFile.writestr
    calls = {"count": 0}

    def failing_writestr(self, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("disk full")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "writestr", failing_writestr)
    with pytest.raises(OSError, match="disk full"):
        package.write(output)
    assert not output.exists()
    assert _leftovers(tmp_path) == []


def test_package_write_failure_keeps_previous_output(tmp_path: Path, monkeypatch) -> None:
    output = tmp_path / "out.docx"
    output.write_bytes(b"PREVIOUS")
    package = Package({"word/document.xml": b"<w:document/>"})

    def failing_writestr(self, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(zipfile.ZipFile, "writestr", failing_writestr)
    with pytest.raises(OSError, match="disk full"):
        package.write(output, overwrite=True)
    assert output.read_bytes() == b"PREVIOUS"
    assert _leftovers(tmp_path) == []


def test_package_write_keeps_overwrite_semantics(tmp_path: Path) -> None:
    output = tmp_path / "nested" / "out.docx"
    package = Package({"word/document.xml": b"<w:document/>"})
    package.write(output)
    assert Package.load(output).parts == package.parts
    with pytest.raises(FileExistsError):
        package.write(output)
    package.parts["word/document.xml"] = b"<w:document>2</w:document>"
    package.write(output, overwrite=True)
    assert Package.load(output).parts["word/document.xml"] == b"<w:document>2</w:document>"
    assert _leftovers(output.parent) == []


# -- publish primitive -----------------------------------------------------


def test_publish_file_verification_failure_keeps_destination(tmp_path: Path) -> None:
    dest = tmp_path / "out.txt"
    dest.write_text("previous", encoding="utf-8")
    staged = staging_path(dest)
    staged.write_text("new", encoding="utf-8")

    def reject(path: Path) -> None:
        assert path.read_text(encoding="utf-8") == "new"
        raise RuntimeError("check failed")

    with pytest.raises(RuntimeError, match="check failed"):
        publish_file(staged, dest, verify=reject, overwrite=True)
    assert dest.read_text(encoding="utf-8") == "previous"
    assert not staged.exists()


def test_publish_file_rejects_failed_validation_report(tmp_path: Path) -> None:
    dest = tmp_path / "out.txt"
    staged = staging_path(dest)
    staged.write_text("new", encoding="utf-8")
    with pytest.raises(VerificationError):
        publish_file(staged, dest, verify=lambda _path: ValidationReport("fail"))
    assert not dest.exists()
    assert _leftovers(tmp_path) == []


def test_publish_file_without_overwrite_refuses_existing(tmp_path: Path) -> None:
    dest = tmp_path / "out.txt"
    dest.write_text("previous", encoding="utf-8")
    staged = staging_path(dest)
    staged.write_text("new", encoding="utf-8")
    with pytest.raises(FileExistsError):
        publish_file(staged, dest)
    assert dest.read_text(encoding="utf-8") == "previous"
    assert not staged.exists()


def test_publish_files_rolls_back_when_a_later_replace_fails(tmp_path: Path, monkeypatch) -> None:
    first, second = tmp_path / "a.docx", tmp_path / "a.manifest.json"
    first.write_text("old-a", encoding="utf-8")
    second.write_text("old-b", encoding="utf-8")
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "a.docx").write_text("new-a", encoding="utf-8")
    (stage / "a.manifest.json").write_text("new-b", encoding="utf-8")
    real_replace = os.replace

    def flaky_replace(src, dst, *args, **kwargs):
        if Path(dst) == second and Path(src).parent == stage:
            raise OSError("replace failed")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr("docforge.publish.os.replace", flaky_replace)
    with pytest.raises(RuntimeError, match="previous files were restored"):
        publish_files([(stage / "a.docx", first), (stage / "a.manifest.json", second)], overwrite=True)
    monkeypatch.undo()
    assert first.read_text(encoding="utf-8") == "old-a"
    assert second.read_text(encoding="utf-8") == "old-b"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["a.docx", "a.manifest.json", "stage"]


# -- template assembly -----------------------------------------------------


def _template_inputs(directory: Path) -> tuple[Path, Path, Path]:
    template = directory / "template.docx"
    document = Document()
    document.add_paragraph("Sample body")
    document.save(template)
    metadata = directory / "metadata.md"
    metadata.write_text("# TITLE\n\nSynthetic title\n", encoding="utf-8")
    source = directory / "source.md"
    source.write_text("Body text.\n", encoding="utf-8")
    return template, metadata, source


def test_template_verification_failure_leaves_no_destination(tmp_path: Path, monkeypatch) -> None:
    from docforge.markdown import assemble_markdown_template

    template, metadata, source = _template_inputs(tmp_path)
    output = tmp_path / "out" / "output.docx"

    def reject(*_args, **_kwargs):
        raise RuntimeError("Template placeholder text remains")

    monkeypatch.setattr("docforge.markdown.template.verify_template_output", reject)
    with pytest.raises(RuntimeError, match="placeholder"):
        assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    assert not output.exists()
    assert list(output.parent.iterdir()) == []


def test_template_verification_failure_keeps_previous_output(tmp_path: Path, monkeypatch) -> None:
    from docforge.markdown import assemble_markdown_template

    template, metadata, source = _template_inputs(tmp_path)
    output = tmp_path / "out" / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    previous = output.read_bytes()
    source.write_text("Changed body text.\n", encoding="utf-8")

    def reject(*_args, **_kwargs):
        raise RuntimeError("Template section count changed")

    monkeypatch.setattr("docforge.markdown.template.verify_template_output", reject)
    with pytest.raises(RuntimeError, match="section count"):
        assemble_markdown_template(
            [source], template_path=template, output=output, metadata_path=metadata, force=True,
        )
    assert output.read_bytes() == previous
    assert sorted(path.name for path in output.parent.iterdir()) == ["output.docx"]


# -- standalone md2docx ----------------------------------------------------


def test_standalone_md2docx_verification_failure_keeps_previous_output(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source.md"
    source.write_text("# Heading\n\nBody.\n", encoding="utf-8")
    output = tmp_path / "out" / "doc.docx"
    assert cli_main(["md2docx", str(source), "-o", str(output)]) == 0
    previous = output.read_bytes()

    def reject(_path: Path) -> None:
        raise RuntimeError("Generated DOCX contains an unresolved image relationship: rId9")

    monkeypatch.setattr("docforge.adapters.legacy._verify_standalone_docx", reject)
    assert cli_main(["md2docx", str(source), "-o", str(output), "--force"]) == 2
    assert output.read_bytes() == previous
    assert sorted(path.name for path in output.parent.iterdir()) == ["doc.docx"]
    fresh = tmp_path / "fresh" / "doc.docx"
    assert cli_main(["md2docx", str(source), "-o", str(fresh)]) == 2
    assert not fresh.exists()


# -- convert exit codes and labels ------------------------------------------


def test_cli_convert_exits_nonzero_when_audit_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    from docforge.adapters.protocol import finding

    source = tmp_path / "source.md"
    source.write_text("Body.\n", encoding="utf-8")
    output = tmp_path / "out.docx"
    assert cli_main(["convert", str(source), str(output)]) == 0
    capsys.readouterr()

    failed = ValidationReport("fail", (finding("error", "docx.relationships", "relationship target is missing"),))
    monkeypatch.setattr("docforge.api.audit", lambda _path: failed)
    assert cli_main(["convert", str(source), str(output), "--force"]) == 1
    err = capsys.readouterr().err
    assert "output validation failed" in err
    assert "docx.relationships" in err

    from docforge.api import convert

    # The API keeps returning the result; the caller inspects ``ok``.
    result = convert(source, output, force=True)
    assert result.execution_mode == "REBUILD"
    assert result.validation.ok is False


def test_convert_markdown_with_style_reports_rebuild(tmp_path: Path) -> None:
    from docforge.api import convert

    source = tmp_path / "source.md"
    source.write_text("Body sentence.\n", encoding="utf-8")
    result = convert(source, tmp_path / "styled.docx", style={
        "schema": "docforge.style.v1",
        "roles": {"body": {"word_style": "Normal", "font": {"size_pt": 13}}},
    }, force=True)
    assert result.execution_mode == "REBUILD"
    assert result.validation.ok


def test_text_export_check_is_real(tmp_path: Path) -> None:
    from docforge.api import _check_text_export

    good = tmp_path / "good.md"
    good.write_text("# Title\n", encoding="utf-8")
    assert _check_text_export(good).status == "pass"
    blank = tmp_path / "blank.md"
    blank.write_text("\n", encoding="utf-8")
    assert _check_text_export(blank).status == "warn"
    broken = tmp_path / "broken.md"
    broken.write_bytes(b"\xff\xfe\x00bad")
    assert _check_text_export(broken).status == "fail"
    assert _check_text_export(tmp_path / "missing.md").status == "fail"
