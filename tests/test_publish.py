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


def _alias(kind: str, target: Path, link: Path) -> None:
    try:
        if kind == "symlink":
            os.symlink(target, link)
        else:
            os.link(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"{kind} not available here: {exc}")


def test_publish_refuses_staged_file_that_is_the_destination(tmp_path: Path) -> None:
    dest = tmp_path / "out.docx"
    dest.write_bytes(b"KEEP")
    (tmp_path / "sub").mkdir()
    for staged in (dest, tmp_path / "sub" / ".." / "out.docx"):
        with pytest.raises(ValueError, match="same file"):
            publish_file(staged, dest, overwrite=True)
        assert dest.read_bytes() == b"KEEP"
        with pytest.raises(ValueError, match="also a publish destination"):
            publish_files([(staged, dest)], overwrite=True)
        assert dest.read_bytes() == b"KEEP"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["out.docx", "sub"]


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_publish_refuses_staged_file_that_aliases_the_destination(tmp_path: Path, kind: str) -> None:
    dest = tmp_path / "out.docx"
    dest.write_bytes(b"KEEP")
    alias = tmp_path / "alias.docx"
    _alias(kind, dest, alias)
    with pytest.raises(ValueError, match="same file"):
        publish_file(alias, dest, overwrite=True)
    assert dest.read_bytes() == b"KEEP"
    assert alias.read_bytes() == b"KEEP"
    with pytest.raises(ValueError, match="also a publish destination"):
        publish_files([(alias, dest)], overwrite=True)
    assert dest.read_bytes() == b"KEEP"
    assert alias.read_bytes() == b"KEEP"


def test_publish_refuses_case_only_alias_on_case_insensitive_filesystem(tmp_path: Path) -> None:
    dest = tmp_path / "out.docx"
    dest.write_bytes(b"KEEP")
    alias = tmp_path / "OUT.DOCX"
    if not alias.exists():
        pytest.skip("case-sensitive filesystem")
    with pytest.raises(ValueError, match="same file"):
        publish_file(alias, dest, overwrite=True)
    with pytest.raises(ValueError, match="also a publish destination"):
        publish_files([(alias, dest)], overwrite=True)
    assert dest.read_bytes() == b"KEEP"


def test_publish_files_refuses_staged_file_that_is_another_destination(tmp_path: Path) -> None:
    first, second = tmp_path / "a.docx", tmp_path / "a.manifest.json"
    first.write_bytes(b"OLD-A")
    second.write_bytes(b"OLD-B")
    staged = tmp_path / "staged-b.json"
    staged.write_bytes(b"NEW-B")
    with pytest.raises(ValueError, match="also a publish destination"):
        publish_files([(second, first), (staged, second)], overwrite=True)
    assert first.read_bytes() == b"OLD-A"
    assert second.read_bytes() == b"OLD-B"
    assert staged.read_bytes() == b"NEW-B"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["a.docx", "a.manifest.json", "staged-b.json"]


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_publish_files_refuses_destinations_that_alias_each_other(tmp_path: Path, kind: str) -> None:
    first = tmp_path / "a.docx"
    first.write_bytes(b"OLD")
    alias = tmp_path / "b.docx"
    _alias(kind, first, alias)
    staged_a, staged_b = tmp_path / "new-a", tmp_path / "new-b"
    staged_a.write_bytes(b"NEW-A")
    staged_b.write_bytes(b"NEW-B")
    with pytest.raises(ValueError, match="destinations must be distinct"):
        publish_files([(staged_a, first), (staged_b, alias)], overwrite=True)
    assert first.read_bytes() == b"OLD"
    assert alias.read_bytes() == b"OLD"
    assert staged_a.read_bytes() == b"NEW-A"
    assert staged_b.read_bytes() == b"NEW-B"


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


_PROFILE = {
    "schema": "docforge.style.v1",
    "roles": {"body": {"word_style": "Normal", "font": {"size_pt": 13}}},
}


def _audit_returns(monkeypatch, status: str) -> ValidationReport:
    from docforge.adapters.protocol import finding

    severity = "error" if status == "fail" else "warning"
    report = ValidationReport(status, (finding(severity, "docx.relationships", "relationship target is missing"),))
    # api.audit, the restyle engine, and the patch engine all resolve this
    # name at call time, so one patch covers every DOCX publication path.
    monkeypatch.setattr("docforge.adapters.docx.audit_docx", lambda _path: report)
    return report


def test_cli_convert_failed_audit_publishes_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    source = tmp_path / "source.md"
    source.write_text("Body.\n", encoding="utf-8")
    output = tmp_path / "out.docx"
    assert cli_main(["convert", str(source), str(output)]) == 0
    previous = output.read_bytes()
    capsys.readouterr()

    _audit_returns(monkeypatch, "fail")
    assert cli_main(["convert", str(source), str(output), "--force"]) == 1
    err = capsys.readouterr().err
    assert "nothing was published" in err
    assert "docx.relationships" in err
    assert output.read_bytes() == previous
    fresh = tmp_path / "fresh" / "out.docx"
    assert cli_main(["convert", str(source), str(fresh)]) == 1
    assert list(fresh.parent.iterdir()) == []
    assert _leftovers(tmp_path) == []


def _convert_cases(tmp_path: Path):
    from docforge.api import convert, read, restyle, write

    source = tmp_path / "source.md"
    source.write_text("Body sentence.\n", encoding="utf-8")
    base = tmp_path / "base.docx"
    convert(source, base)
    document = read(source).document
    return {
        "rebuild": lambda out: convert(source, out, force=True),
        "rebuild-style": lambda out: convert(source, out, style=_PROFILE, force=True),
        "semantic": lambda out: write(document, out, force=True),
        "semantic-style": lambda out: write(document, out, style=_PROFILE, force=True),
        "exact-reuse": lambda out: convert(base, out, force=True),
        "docx-style": lambda out: convert(base, out, style=_PROFILE, force=True),
        "restyle": lambda out: restyle(base, out, profile=_PROFILE, force=True),
    }


@pytest.mark.parametrize("case", [
    "rebuild", "rebuild-style", "semantic", "semantic-style", "exact-reuse", "docx-style", "restyle",
])
def test_failed_audit_raises_and_keeps_previous_output(tmp_path: Path, monkeypatch, case: str) -> None:
    from docforge.adapters.protocol import AuditFailedError, ConversionError

    run = _convert_cases(tmp_path)[case]
    output = tmp_path / "out.docx"
    output.write_bytes(b"PREVIOUS OUTPUT")
    fresh = tmp_path / "fresh.docx"
    before = sorted(path.name for path in tmp_path.iterdir())
    failed = _audit_returns(monkeypatch, "fail")
    for target in (output, fresh):
        with pytest.raises(AuditFailedError) as caught:
            run(target)
        assert isinstance(caught.value, VerificationError)
        assert isinstance(caught.value, ConversionError)
        assert caught.value.code == "AUDIT_FAILED"
        assert caught.value.report is failed
    assert output.read_bytes() == b"PREVIOUS OUTPUT"
    assert not fresh.exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == before


@pytest.mark.parametrize("status", ["warn", "unavailable"])
def test_non_failing_audit_still_publishes(tmp_path: Path, monkeypatch, status: str) -> None:
    from docforge.api import convert

    source = tmp_path / "source.md"
    source.write_text("Body.\n", encoding="utf-8")
    _audit_returns(monkeypatch, status)
    result = convert(source, tmp_path / "out.docx")
    assert result.validation.status == status
    assert (tmp_path / "out.docx").read_bytes()[:2] == b"PK"
    assert _leftovers(tmp_path) == []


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


# -- loss policy before staging ---------------------------------------------


def _unresolved_citation_cases(tmp_path: Path):
    from docforge.api import convert, read, write

    sources = tmp_path / "src"
    sources.mkdir()
    markdown = sources / "cites.md"
    markdown.write_text("# Title\n\nText cites \\cite{k1}.\n", encoding="utf-8")
    tex = sources / "cites.tex"
    tex.write_text("\\begin{document}\n\\section*{Intro}\nText cites \\cite{Missing}.\n\\end{document}\n", encoding="utf-8")
    si = sources / "si.tex"
    si.write_text("\\begin{document}\n\\section*{SI}\nText cites \\cite{Missing}.\n\\end{document}\n", encoding="utf-8")
    document = read(markdown).document
    return {
        "md-rebuild": lambda out, **kw: convert(markdown, out, force=True, **kw),
        "md-rebuild-style": lambda out, **kw: convert(markdown, out, style=_PROFILE, force=True, **kw),
        "tex-rebuild": lambda out, **kw: convert(tex, out, force=True, **kw),
        "tex-si": lambda out, **kw: convert(tex, out, si=si, target="si", force=True, **kw),
        "semantic": lambda out, **kw: write(document, out, force=True, **kw),
        "semantic-style": lambda out, **kw: write(document, out, style=_PROFILE, force=True, **kw),
    }


_CITATION_CASES = ["md-rebuild", "md-rebuild-style", "tex-rebuild", "tex-si", "semantic", "semantic-style"]


@pytest.mark.parametrize("case", _CITATION_CASES)
def test_loss_policy_error_refuses_before_staging_and_keeps_previous_output(
    tmp_path: Path, monkeypatch, case: str,
) -> None:
    from docforge.adapters.protocol import ConversionError
    from docforge.api import convert

    run = _unresolved_citation_cases(tmp_path)[case]
    clean = tmp_path / "src" / "clean.md"
    clean.write_text("Clean body.\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    output = out_dir / "out.docx"
    convert(clean, output)
    previous = output.read_bytes()
    audited: list[Path] = []
    monkeypatch.setattr("docforge.adapters.docx.audit_docx", lambda path: audited.append(path))
    with pytest.raises(ConversionError) as caught:
        run(output, loss_policy="error")
    assert caught.value.code == "LOSS_POLICY"
    assert "citation.unresolved" in {item.code for item in caught.value.diagnostics}
    # The policy gate runs before anything is rendered, staged, or audited.
    assert audited == []
    assert output.read_bytes() == previous
    assert sorted(path.name for path in out_dir.iterdir()) == ["out.docx"]


@pytest.mark.parametrize("case", _CITATION_CASES)
def test_loss_policy_warn_publishes_audited_rebuild_with_citation_losses(tmp_path: Path, case: str) -> None:
    import warnings

    run = _unresolved_citation_cases(tmp_path)[case]
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    output = out_dir / "out.docx"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = run(output, loss_policy="warn")
    assert result.execution_mode == "REBUILD"
    assert result.validation.status != "fail"
    assert "citation.unresolved" in {item.code for item in result.loss_report.diagnostics}
    if case.endswith("-style"):
        assert any(item.code.startswith("style.") for item in result.loss_report.diagnostics)
    assert sorted(path.name for path in out_dir.iterdir()) == ["out.docx"]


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
