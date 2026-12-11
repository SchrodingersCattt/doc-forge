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
from docforge.docxmd.common import SCHEMA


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


# Input/output isolation: every path below stays inside the bundle, yet the
# export must still refuse before it creates, writes or deletes anything.

WINDOWS_ONLY = pytest.mark.skipif(os.name != "nt", reason="case-only spellings name one file on Windows")


def _two_documents(tmp_path: Path) -> tuple[Path, Path]:
    source = _source(tmp_path)
    bundle = tmp_path / "bundle"
    export_docx(source, bundle, ExportOptions("other"))
    export_docx(source, bundle, ExportOptions("main"))
    return source, bundle


def _hard_link(target: Path, link: Path) -> None:
    try:
        os.link(target, link)
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("this filesystem cannot create a hard link")


@pytest.mark.parametrize("name", ["source.docx", pytest.param("SOURCE.DOCX", marks=WINDOWS_ONLY)])
def test_split_output_that_is_the_source_is_rejected(tmp_path, name):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    source = bundle / "source.docx"
    _source(tmp_path).replace(source)
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError, match=r"split\[0\] file .*same file as an input"):
        export_docx(source, bundle, ExportOptions("main", split=[{"file": name, "start": None}]))
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "split_file, bibliography, match",
    [
        ("bundle.json", "references.json", r"split\[0\] file 'bundle.json' and bundle manifest"),
        ("_docx/main.docx", "references.json", r"split\[0\] file '_docx/main.docx' and template"),
        ("references.json", "references.json", r"split\[0\] file 'references.json' and bibliography"),
        ("main.md", "bundle.json", r"bibliography 'bundle.json' and bundle manifest"),
        ("main.md", "_docx/main.docx", r"bibliography '_docx/main.docx' and template"),
        ("main.md", "main.md", r"split\[0\] file 'main.md' and bibliography"),
        ("other.md", "references.json", r"would overwrite document 'other' part 'other.md'"),
        ("_docx/other.docx", "references.json", r"would overwrite document 'other' template"),
        ("media/other/notes.md", "references.json", r"would overwrite document 'other' media folder"),
        ("main.md", "other.md", r"bibliography 'other.md' would overwrite document 'other' part"),
        ("media/main/notes.md", "references.json", r"inside .*clears and refills"),
        ("main.md", "media/main/refs.json", r"bibliography .* inside .*clears and refills"),
        pytest.param("BUNDLE.JSON", "references.json", r"and bundle manifest", marks=WINDOWS_ONLY),
    ],
)
def test_output_over_bundle_files_is_rejected(tmp_path, split_file, bibliography, match):
    source, bundle = _two_documents(tmp_path)
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError, match=match):
        export_docx(source, bundle, ExportOptions("main", split=[{"file": split_file, "start": None}], bibliography=bibliography))
    assert _snapshot(tmp_path) == before
    json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))


def test_documents_may_share_one_bibliography(tmp_path):
    source, bundle = _two_documents(tmp_path)
    payload = json.loads((bundle / "references.json").read_text(encoding="utf-8"))
    styles = {style for key, value in payload.items() if not key.startswith("_") for style in value["rendered"]}
    assert styles == {"other", "main"}


@pytest.mark.parametrize("second", ["body.md", "./body.md", pytest.param("Body.md", marks=WINDOWS_ONLY)])
def test_duplicate_split_outputs_are_rejected(tmp_path, second):
    source, bundle = _two_documents(tmp_path)
    before = _snapshot(tmp_path)
    split = [{"file": "body.md", "start": None}, {"file": second, "start": "^References"}]
    with pytest.raises(ValueError, match=r"split\[0\] file 'body.md' and split\[1\] file"):
        export_docx(source, bundle, ExportOptions("main", split=split))
    assert _snapshot(tmp_path) == before


def test_source_inside_the_cleared_media_folder_is_rejected(tmp_path):
    source, bundle = _two_documents(tmp_path)
    inside = bundle / "media" / "main" / "source.docx"
    inside.write_bytes(source.read_bytes())
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError, match="source DOCX .* inside .*clears before reading it"):
        export_docx(inside, bundle, ExportOptions("main"))
    assert _snapshot(tmp_path) == before


def test_output_hard_linked_to_the_source_is_rejected(tmp_path):
    source = _source(tmp_path)
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _hard_link(source, bundle / "main.md")
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError, match=r"split\[0\] file 'main.md' .*same file as an input"):
        export_docx(source, bundle, ExportOptions("main"))
    assert _snapshot(tmp_path) == before


def test_outputs_hard_linked_to_each_other_are_rejected(tmp_path):
    source, bundle = _two_documents(tmp_path)
    (bundle / "main.md").unlink()
    _hard_link(bundle / "references.json", bundle / "main.md")
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError, match=r"split\[0\] file 'main.md' and bibliography"):
        export_docx(source, bundle, ExportOptions("main"))
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("name", ["main.md", "references.json", "bundle.json", "_docx/main.docx"])
def test_hard_linked_output_is_replaced_not_written_through(tmp_path, name):
    source = _source(tmp_path)
    bundle = tmp_path / "bundle"
    (bundle / "_docx").mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    sentinel = {
        "references.json": b"{}\n",
        "bundle.json": json.dumps({"schema": SCHEMA, "documents": []}).encode(),
    }.get(name, b"outside sentinel\n")
    outside.write_bytes(sentinel)
    _hard_link(outside, bundle / name)
    export_docx(source, bundle, ExportOptions("main"))
    assert outside.read_bytes() == sentinel
    assert not os.path.samefile(outside, bundle / name)
    assert build_docx(bundle, "main", tmp_path / "out.docx").is_file()
    assert not [path.name for path in bundle.rglob(".*")], "staging files left behind"


def test_unreadable_manifest_is_rejected_before_writing(tmp_path):
    source = _source(tmp_path)
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "bundle.json").write_text("{", encoding="utf-8")
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError, match="bundle manifest .* is not valid JSON"):
        export_docx(source, bundle, ExportOptions("main"))
    assert _snapshot(tmp_path) == before


def test_split_part_parent_folder_is_created(tmp_path):
    split = [{"file": "00.body.md", "start": None}, {"file": "refs/01.refs.md", "start": "^References"}]
    report = export_docx(_source(tmp_path), tmp_path / "bundle", ExportOptions("main", split=split))
    assert report["parts"] == ["00.body.md", "refs/01.refs.md"]
    assert (tmp_path / "bundle" / "refs" / "01.refs.md").is_file()
