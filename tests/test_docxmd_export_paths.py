"""``md-export`` writes and deletes only inside the bundle directory."""

from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path

import pytest
from docx import Document
from PIL import Image

from docforge.docxmd import ExportOptions, build_docx, export_docx


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 6), (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "source.docx"
    doc = Document()
    doc.add_paragraph("Body text, as reported.")
    doc.add_picture(io.BytesIO(_png()))
    doc.add_heading("References", level=1)
    doc.add_paragraph("[1]\tSmith, J. A study. J. Chem. 2020, 1, 1.")
    doc.save(source)
    return source


def _sentinel(tmp_path: Path) -> Path:
    sentinel = tmp_path / "sentinel"
    sentinel.mkdir()
    (sentinel / "keep.txt").write_text("keep", encoding="utf-8")
    return sentinel


def _snapshot(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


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


BAD_IDS = [
    "", ".", "..", "../..", "../../sentinel", "..\\..\\sentinel", "a/b", "a\\b",
    "C:x", "a:b", ".main", "main.", "-main", "main id", "NUL", "con.v2", "ABS", "ABS_POSIX",
]


@pytest.mark.parametrize("doc_id", BAD_IDS)
def test_unsafe_doc_id_is_rejected_before_anything_is_deleted(tmp_path, doc_id):
    source = _source(tmp_path)
    sentinel = _sentinel(tmp_path)
    bundle = tmp_path / "bundle"
    export_docx(source, bundle, ExportOptions("main"))
    before = _snapshot(bundle)
    value = {"ABS": str(sentinel), "ABS_POSIX": sentinel.as_posix()}.get(doc_id, doc_id)
    with pytest.raises(ValueError, match="document id"):
        export_docx(source, bundle, ExportOptions(value))
    assert (sentinel / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert _snapshot(bundle) == before


def test_unsafe_doc_id_creates_no_bundle(tmp_path):
    bundle = tmp_path / "bundle"
    with pytest.raises(ValueError, match="document id"):
        export_docx(_source(tmp_path), bundle, ExportOptions("../x"))
    assert not bundle.exists()


@pytest.mark.parametrize("doc_id", ["main", "si", "SI_2", "v1.2-final", "补充"])
def test_plain_doc_ids_export_and_build(tmp_path, doc_id):
    bundle = tmp_path / "bundle"
    report = export_docx(_source(tmp_path), bundle, ExportOptions(doc_id))
    assert report["parts"] == [f"{doc_id}.md"]
    assert (bundle / f"{doc_id}.md").is_file()
    assert (bundle / "_docx" / f"{doc_id}.docx").is_file()
    assert any((bundle / "media" / doc_id).iterdir())
    entry = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))["documents"][0]
    assert entry["id"] == doc_id
    assert entry["template"] == f"_docx/{doc_id}.docx"
    assert entry["bibliography"] == {"path": "references.json", "style": doc_id}
    assert build_docx(bundle, doc_id, tmp_path / "out.docx").is_file()


def test_reexport_still_clears_its_own_media(tmp_path):
    source = _source(tmp_path)
    bundle = tmp_path / "bundle"
    export_docx(source, bundle, ExportOptions("main"))
    stale = bundle / "media" / "main" / "stale.png"
    stale.write_bytes(b"x")
    export_docx(source, bundle, ExportOptions("main"))
    assert not stale.exists()
    assert any((bundle / "media" / "main").iterdir())


def _escape(tmp_path: Path, bundle: Path, style: str, name: str) -> str:
    outside = tmp_path / "outside"
    outside.mkdir(exist_ok=True)
    if style == "dotdot":
        return f"../outside/{name}"
    if style == "absolute":
        return str(outside / name)
    if style == "drive":
        return f"C:{name}"
    bundle.mkdir(exist_ok=True)
    _link_dir(bundle / "linked", outside)
    return f"linked/{name}"


@pytest.mark.parametrize("style", ["dotdot", "absolute", "drive", "link"])
def test_bibliography_escape_is_rejected(tmp_path, style):
    bundle = tmp_path / "bundle"
    value = _escape(tmp_path, bundle, style, "refs.json")
    with pytest.raises(ValueError, match="bibliography"):
        export_docx(_source(tmp_path), bundle, ExportOptions("main", bibliography=value))
    assert list((tmp_path / "outside").iterdir()) == []
    assert not (bundle / "bundle.json").exists()


@pytest.mark.parametrize("style", ["dotdot", "absolute", "drive", "link"])
def test_split_part_file_escape_is_rejected(tmp_path, style):
    bundle = tmp_path / "bundle"
    value = _escape(tmp_path, bundle, style, "part.md")
    split = [{"file": "00.body.md", "start": None}, {"file": value, "start": "^References"}]
    with pytest.raises(ValueError, match=r"split\[1\] file"):
        export_docx(_source(tmp_path), bundle, ExportOptions("main", split=split))
    assert list((tmp_path / "outside").iterdir()) == []
    assert not (bundle / "bundle.json").exists()


def test_split_part_file_must_be_a_string(tmp_path):
    with pytest.raises(ValueError, match=r"split\[0\] file"):
        export_docx(_source(tmp_path), tmp_path / "bundle", ExportOptions("main", split=[{"start": None}]))


def test_linked_media_folder_is_not_cleared(tmp_path):
    outside = tmp_path / "outside"
    (outside / "main").mkdir(parents=True)
    (outside / "main" / "keep.txt").write_text("keep", encoding="utf-8")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _link_dir(bundle / "media", outside)
    with pytest.raises(ValueError, match="symlink or junction"):
        export_docx(_source(tmp_path), bundle, ExportOptions("main"))
    assert (outside / "main" / "keep.txt").read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("name", ["_docx", "bundle.json"])
def test_linked_template_folder_or_manifest_outside_is_rejected(tmp_path, name):
    outside = tmp_path / "outside"
    outside.mkdir()
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _link_dir(bundle / name, outside)
    with pytest.raises(ValueError, match="escapes the bundle directory"):
        export_docx(_source(tmp_path), bundle, ExportOptions("main"))
    assert list(outside.iterdir()) == []


def test_media_part_name_must_stay_in_the_media_folder(tmp_path):
    # A crafted package part name is data, not a path to follow.
    source = _source(tmp_path)
    crafted = tmp_path / "crafted.docx"
    renamed = False
    with zipfile.ZipFile(source) as zin, zipfile.ZipFile(crafted, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            name = info.filename
            if name.startswith("word/media/"):
                name, renamed = "word/media/..", True
            if name == "word/_rels/document.xml.rels":
                data = data.replace(b'Target="media/', b'Target="media/.." x="')
            zout.writestr(name, data)
    assert renamed, "sample has no picture"
    with pytest.raises(ValueError, match="media part name"):
        export_docx(crafted, tmp_path / "bundle", ExportOptions("main"))
