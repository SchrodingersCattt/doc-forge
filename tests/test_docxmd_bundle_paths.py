"""Bundle-relative paths read by ``md-build`` stay inside the bundle."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
from pathlib import Path

import pytest
from docx import Document
from PIL import Image

from docforge.docxmd import ExportOptions, build_docx, export_docx
from docforge.markdown.source_edit import apply_markdown_delta
from docforge.output import validate_output_path
from docforge.roundtrip import PathCollisionError


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 6), (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def _bundle(tmp_path: Path) -> Path:
    source = tmp_path / "source.docx"
    doc = Document()
    doc.add_paragraph("Body text, as reported.")
    doc.add_picture(io.BytesIO(_png()))
    doc.add_heading("References", level=1)
    doc.add_paragraph("[1]\tSmith, J. A study. J. Chem. 2020, 1, 1.")
    doc.save(source)
    bundle = tmp_path / "bundle"
    export_docx(source, bundle, ExportOptions("main"))
    return bundle


def _manifest(bundle: Path) -> dict:
    return json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))


def _image_ref(bundle: Path) -> str:
    text = (bundle / "main.md").read_text(encoding="utf-8")
    match = re.search(r"\]\((media/main/[^)]+)\)", text)
    assert match, "sample bundle has no image"
    return match.group(1)


def _outside_copies(bundle: Path, outside: Path) -> dict[str, str]:
    """Copy each bundle input outside the bundle; return field -> file name."""

    outside.mkdir(exist_ok=True)
    document = _manifest(bundle)["documents"][0]
    assert document["bibliography"], "sample bundle has no bibliography"
    files = {
        "template": document["template"],
        "parts": document["parts"][0],
        "bibliography": document["bibliography"]["path"],
        "image": _image_ref(bundle),
    }
    names = {}
    for field, relative in files.items():
        name = Path(relative).name
        shutil.copyfile(bundle / relative, outside / name)
        names[field] = name
    return names


def _point(bundle: Path, field: str, value: str) -> str:
    """Point ``field`` at ``value``; return the entry name used in errors."""

    if field == "image":
        path = bundle / "main.md"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace(_image_ref(bundle), value.replace("\\", "/")), encoding="utf-8")
        return "image target"
    manifest = _manifest(bundle)
    document = manifest["documents"][0]
    if field == "template":
        document["template"] = value
        entry = "bundle.json template"
    elif field == "parts":
        document["parts"][0] = value
        entry = "bundle.json parts[0]"
    else:
        document["bibliography"]["path"] = value
        entry = "bundle.json bibliography.path"
    (bundle / "bundle.json").write_text(json.dumps(manifest), encoding="utf-8")
    return entry


def _link_dir(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError, AttributeError):
        pass
    if os.name == "nt":
        try:
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            return
        except (ImportError, AttributeError, OSError):
            pass
    pytest.skip("this platform cannot create a directory symlink or junction")


FIELDS = ("template", "parts", "bibliography", "image")


def test_sample_bundle_builds(tmp_path):
    bundle = _bundle(tmp_path)
    out = build_docx(bundle, "main", tmp_path / "out.docx")
    assert out.is_file()


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("style", ["dotdot", "absolute", "link"])
def test_bundle_path_escape_is_rejected(tmp_path, field, style):
    bundle = _bundle(tmp_path)
    outside = tmp_path / "outside"
    names = _outside_copies(bundle, outside)
    if style == "dotdot":
        value = f"../outside/{names[field]}"
    elif style == "absolute":
        value = str((outside / names[field]).resolve())
    else:
        _link_dir(bundle / "linked", outside)
        value = f"linked/{names[field]}"
    entry = _point(bundle, field, value)
    output = tmp_path / "out.docx"
    with pytest.raises(ValueError, match=re.escape(entry)):
        build_docx(bundle, "main", output)
    assert not output.exists()


@pytest.mark.parametrize("value", ["C:/outside/x.docx", "C:x.docx", "\\\\server\\share\\x.docx", "/abs/x.docx"])
def test_drive_and_rooted_template_paths_are_rejected(tmp_path, value):
    bundle = _bundle(tmp_path)
    _point(bundle, "template", value)
    with pytest.raises(ValueError, match="must be relative to the bundle directory"):
        build_docx(bundle, "main", tmp_path / "out.docx")


def test_linked_bundle_manifest_outside_is_rejected(tmp_path):
    bundle = _bundle(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    manifest = bundle / "bundle.json"
    shutil.copyfile(manifest, outside / "bundle.json")
    manifest.unlink()
    try:
        os.symlink(outside / "bundle.json", manifest)
    except (OSError, NotImplementedError, AttributeError):
        # No file symlinks here: a junction named bundle.json still points
        # the manifest read outside the bundle.
        _link_dir(manifest, outside)
    output = tmp_path / "out.docx"
    with pytest.raises(ValueError, match="bundle manifest 'bundle.json' escapes the bundle directory"):
        build_docx(bundle, "main", output)
    assert not output.exists()


def test_in_bundle_dotdot_still_resolves(tmp_path):
    bundle = _bundle(tmp_path)
    template = _manifest(bundle)["documents"][0]["template"]
    _point(bundle, "template", f"media/../{template}")
    assert build_docx(bundle, "main", tmp_path / "out.docx").is_file()


def test_url_image_target_keeps_previous_failure(tmp_path):
    # URL and data: targets were never fetched; they still fail as a file read.
    bundle = _bundle(tmp_path)
    _point(bundle, "image", "https://example.org/a.png")
    with pytest.raises(OSError):
        build_docx(bundle, "main", tmp_path / "out.docx")


def test_build_output_may_not_overwrite_the_template(tmp_path):
    bundle = _bundle(tmp_path)
    template = bundle / _manifest(bundle)["documents"][0]["template"]
    before = template.read_bytes()
    with pytest.raises(ValueError, match="same file as an input"):
        build_docx(bundle, "main", template, overwrite=True)
    assert template.read_bytes() == before


def test_apply_delta_rejects_output_equal_to_source(tmp_path):
    source = tmp_path / "source.docx"
    Document().save(source)
    before = source.read_bytes()
    md = tmp_path / "a.md"
    md.write_text("x\n", encoding="utf-8")
    with pytest.raises(PathCollisionError):
        apply_markdown_delta(source, md, md, source, overwrite=True)
    alias = tmp_path / "sub" / ".." / "source.docx"
    with pytest.raises(PathCollisionError):
        apply_markdown_delta(source, md, md, alias, overwrite=True)
    assert source.read_bytes() == before


def test_apply_delta_rejects_output_hard_linked_to_source(tmp_path):
    source = tmp_path / "source.docx"
    Document().save(source)
    before = source.read_bytes()
    alias = tmp_path / "alias.docx"
    try:
        os.link(source, alias)
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("this filesystem cannot create hard links")
    md = tmp_path / "a.md"
    md.write_text("x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="same file as an input"):
        apply_markdown_delta(source, md, md, alias, overwrite=True)
    assert source.read_bytes() == before


def test_validate_output_path_always_checks_the_parent(tmp_path):
    validate_output_path(None)
    validate_output_path(tmp_path / "new" / "deeper" / "out.docx")
    validate_output_path(tmp_path, label="split output directory")
    blocker = tmp_path / "file.txt"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="is not a directory"):
        validate_output_path(blocker / "out.docx")
    with pytest.raises(ValueError, match="is not a directory"):
        validate_output_path(blocker / "a" / "out.docx", label="report")


def test_validate_output_path_sources_are_opt_in(tmp_path):
    source = tmp_path / "in.docx"
    source.write_bytes(b"x")
    validate_output_path(source)
    validate_output_path(tmp_path / "out.docx", sources=(source, None))
    with pytest.raises(ValueError, match="same file as an input"):
        validate_output_path(tmp_path / "." / "in.docx", sources=(source,))
