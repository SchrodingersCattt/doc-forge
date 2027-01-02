from __future__ import annotations

import json

import pytest
from docx import Document
from PIL import Image

from docforge.captions import SCHEMA, load_captions, resolve_captions
from docforge.cli import main
from docforge.markdown import parse_markdown

TABLE = "| a | b |\n|---|---|\n| 1 | 2 |\n"


def _figure(**extra):
    return {"id": "fig-a", "kind": "figure", "lead": "Response of *system* $x^2$.",
            "panels": [{"label": "a", "text": "Raw<sup>2</sup> \\citep{key1}."},
                       {"label": "b", "text": "See [site](https://example.org)."}], **extra}


def _write(tmp_path, source, captions):
    Image.new("RGB", (20, 20), "white").save(tmp_path / "p.png")
    md = tmp_path / "main.md"
    md.write_text(source, encoding="utf-8")
    sidecar = tmp_path / "captions.json"
    sidecar.write_text(json.dumps({"schema": SCHEMA, "captions": captions}), encoding="utf-8")
    return md, sidecar


SOURCE = (
    "See {{ref:fig-a.b}} and {{ref:tab}}; literal `{{ref:nope}}`.\n\n"
    "![first](p.png)\n\nFigure 7. Legacy caption.\n\n"
    "![Alt description](p.png)\n\n{{caption:fig-a}}\n\n"
    "Table 1. Authored.\n\n" + TABLE + "\n{{caption:tab}}\n\n" + TABLE
)
TAB = {"id": "tab", "kind": "table", "lead": "Values."}


def test_resolves_numbers_refs_rich_text_and_manifest(tmp_path):
    md, sidecar = _write(tmp_path, SOURCE, [_figure(), TAB])
    assert main(["captions", str(md), "--captions", str(sidecar), "--numbering-prefix", "S"]) == 0
    text = (tmp_path / "main.resolved.md").read_text(encoding="utf-8")
    assert "See Figure S2b and Table S1; literal `{{ref:nope}}`." in text
    assert ("Figure S2. Response of *system* $x^2$. (a) Raw<sup>2</sup> \\citep{key1}. "
            "(b) See [site](https://example.org).") in text
    assert "![Alt description](p.png)" in text and "Table: Values." in text
    record = json.loads((tmp_path / "main.captions-manifest.json").read_text(encoding="utf-8"))
    assert record["captions_file"]["sha256"].startswith("sha256:")
    assert record["captions"][0]["panel_check"] == "unverified"
    assert [b.kind for b in parse_markdown(tmp_path / "main.resolved.md")].count("table_caption") == 2
    out = tmp_path / "out.docx"
    assert main(["md2docx", str(tmp_path / "main.resolved.md"), "-o", str(out), "--numbering-prefix", "S"]) == 0
    visible = "\n".join(p.text for p in Document(str(out)).paragraphs)
    assert "Figure S2. Response" in visible and "Table S1. Values." in visible
    assert "Alt description" not in visible
    with pytest.raises(FileExistsError):
        resolve_captions([md], sidecar)


def test_panel_labels_are_checked_against_figure_manifest(tmp_path):
    md, sidecar = _write(tmp_path, "![x](p.png)\n\n{{caption:fig-a}}\n", [_figure()])
    spec = tmp_path / "fig.json"
    panels = [{"id": name, "kind": "asset", "path": "p.png"} for name in ("a", "b")]
    payload = {"schema": "docforge.figure.v1", "id": "fig-a", "width_mm": 80, "height_mm": 40, "panels": panels}
    spec.write_text(json.dumps(payload), encoding="utf-8")
    assert resolve_captions([md], sidecar, figures=[spec])["captions"][0]["panel_check"] == "verified"
    spec.write_text(json.dumps({**payload, "panels": panels[:1]}), encoding="utf-8")
    with pytest.raises(ValueError, match="Panel mismatch"):
        resolve_captions([md], sidecar, figures=[spec], force=True)


@pytest.mark.parametrize("source, message", [
    ("![x](p.png)\n\n{{caption:missing}}\n", "unresolved caption id"),
    ("![x](p.png)\n\n{{caption:fig-a}}\n\nFigure 1. Other.\n", "competing caption"),
    ("Text.\n\n{{caption:fig-a}}\n", "must follow its image"),
    ("![x](p.png)\n\n{{caption:fig-a}}\n\n![x](p.png)\n\n{{caption:fig-a}}\n", "already placed"),
    ("![x](p.png)\n\n{{caption:fig-a}}\n\n{{ref:fig-a.z}}\n", "Unresolved panel"),
    ("{{ref:other}}\n", "Unresolved caption reference"),
    ("Table: Other.\n\n{{caption:tab}}\n\n" + TABLE, "competing caption"),
])
def test_rejects_ambiguous_or_unresolved_input(tmp_path, source, message):
    md, sidecar = _write(tmp_path, source, [_figure(), TAB])
    with pytest.raises(ValueError, match=message):
        resolve_captions([md], sidecar)
    assert not (tmp_path / "main.resolved.md").exists()


def test_rejects_duplicate_panels_and_unresolved_build(tmp_path):
    duplicate = _figure(panels=[{"label": "a", "text": "x"}, {"label": "a", "text": "y"}])
    md, sidecar = _write(tmp_path, "![x](p.png)\n\n{{caption:fig-a}}\n", [duplicate])
    with pytest.raises(ValueError, match="duplicate panel"):
        load_captions(sidecar)
    with pytest.raises(ValueError, match="unresolved"):
        parse_markdown(md)


def _template_file(path):
    from docx.enum.style import WD_STYLE_TYPE

    document = Document()
    for name in ("BB_Author_Name", "BD_Abstract", "TA_Main_Text", "TF_References_Section"):
        document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    document.add_paragraph("[TITLE] [placeholder text]").style = document.styles["BB_Author_Name"]
    document.add_paragraph("[SECTION] [placeholder text]")
    document.save(path)


def _text(path):
    return "\n".join(p.text for p in Document(str(path)).paragraphs)


def test_builds_read_sidecar_directly_and_record_it(tmp_path):
    md, sidecar = _write(tmp_path, "## Results\n\nSee {{ref:fig-a}}.\n\n![x](p.png)\n\n{{caption:fig-a}}\n",
                         [_figure(panels=[], metadata={"method": "not printed"})])
    plain = tmp_path / "plain.docx"
    assert main(["md2docx", str(md), "-o", str(plain), "--captions", str(sidecar)]) == 0
    assert "Figure 1. Response" in _text(plain)
    record = json.loads((tmp_path / "plain.captions-manifest.json").read_text(encoding="utf-8"))
    assert record["captions"][0]["sidecar_pointer"] == "/captions/0"
    assert record["captions"][0]["metadata"] == {"method": "not printed"} and "not printed" not in _text(plain)

    (tmp_path / "meta.md").write_text("# A title\n", encoding="utf-8")
    _template_file(tmp_path / "t.docx")
    out = tmp_path / "templated.docx"
    assert main(["md2docx", str(md), "-o", str(out), "--captions", str(sidecar), "--template",
                 str(tmp_path / "t.docx"), "--metadata", str(tmp_path / "meta.md"),
                 "--sidecar-dir", str(tmp_path / "side"), "--title", "A title"]) == 0
    assert "See Figure 1." in _text(out) and "Figure 1. Response" in _text(out)
    manifest = json.loads(next((tmp_path / "side").glob("*.json")).read_text(encoding="utf-8"))
    digest = manifest["inputs"]["captions"]["sha256"]
    assert digest in manifest["structured_captions"]["captions_file"]["sha256"]
    assert manifest["structured_captions"]["captions"][0]["number"] == "Figure 1"


def test_caption_text_changes_semantic_hash_and_nodes(tmp_path):
    import docforge
    from docforge.captions import expand_captions

    md, sidecar = _write(tmp_path, "![x](p.png)\n\n{{caption:fig-a}}\n", [_figure(panels=[])])
    hashes = []
    for lead in ("First.", "Second."):
        _write(tmp_path, md.read_text(encoding="utf-8"), [_figure(panels=[], lead=lead)])
        texts, _ = expand_captions([md], sidecar)
        (tmp_path / "r.md").write_text(texts[0], encoding="utf-8")
        hashes.append(docforge.read(tmp_path / "r.md").document.semantic_hash())
    assert hashes[0] != hashes[1]


def test_companion_references_and_reordered_or_dropped_figures(tmp_path):
    from docforge.captions import expand_captions

    one, two = _figure(panels=[]), _figure(id="fig-b", panels=[{"label": "a", "text": "x"}])
    body = ("# Graphical abstract\n\n![x](p.png)\n\n{{caption:fig-a}}\n\n"
            "# Results\n\n![x](p.png)\n\n{{caption:fig-b}}\n")
    md, sidecar = _write(tmp_path, body, [one, two, _figure(id="dropped", panels=[])])
    assert [c["number"] for c in expand_captions([md], sidecar)[1]["captions"]] == ["Figure 1", "Figure 2"]
    moved = expand_captions([md], sidecar, end_matter_placement="end")[1]
    assert [c["number"] for c in moved["captions"]] == ["Figure 2", "Figure 1"]
    assert moved["unused"] == ["dropped"]
    si = tmp_path / "si.md"
    si.write_text("As in {{ref:fig-b.a}}.\n", encoding="utf-8")
    texts, record = expand_captions([si], sidecar, numbering_prefix="S", companions=[md])
    assert texts[0] == "As in Figure 2a.\n" and record["external_refs"] == {"fig-b": "Figure 2"}
    main_doc = tmp_path / "main2.md"
    main_doc.write_text("See {{ref:fig-a}}.\n", encoding="utf-8")
    assert expand_captions([main_doc], sidecar, companions=[md], companion_prefix="S")[0][0] == "See Figure S1.\n"
    si.write_text("{{ref:dropped}}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unresolved caption reference"):
        expand_captions([si], sidecar, companions=[md])


def test_contract_build_reads_and_records_sidecar(tmp_path):
    from docx.enum.style import WD_STYLE_TYPE

    from docforge.markdown import build_docx_contract

    template = Document()
    for name in ("BBAuthorName", "FACorrespondingAuthorFootnote", "BDAbstractTitle", "BDAbstract",
                 "TA_Main_Text", "Heading 1", "Heading 2", "Heading 3", "Caption",
                 "TFReferencesSection", "EndNote Bibliography"):
        if name not in [style.name for style in template.styles]:
            template.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    template.add_paragraph("Title", style="BBAuthorName")
    template.add_paragraph("Body", style="TA_Main_Text")
    template.save(tmp_path / "t.docx")
    md, sidecar = _write(tmp_path, "![x](p.png)\n\n{{caption:fig-a}}\n", [_figure(panels=[])])
    (tmp_path / "meta.md").write_text("# TITLE\n\nA title\n", encoding="utf-8")
    out = tmp_path / "out.docx"
    build_docx_contract([md], template_path=tmp_path / "t.docx", metadata_path=tmp_path / "meta.md",
                        output=out, render=False, captions_path=sidecar)
    assert "Figure 1. Response" in _text(out)
    manifest = json.loads(out.with_suffix(".manifest.json").read_text(encoding="utf-8"))
    assert manifest["structured_captions"]["captions_file"]["sha256"]
    assert manifest["inputs"]["captions"]["sha256"]


def test_bundle_build_reads_sidecar_and_records_it(tmp_path):
    from docforge.docxmd import ExportOptions, build_docx, export_docx

    source = Document()
    for text in ("Intro text.", "Figure 1. Legacy.", "PLACEHOLDER"):
        source.add_paragraph(text)
    source.save(tmp_path / "source.docx")
    bundle = tmp_path / "bundle"
    export_docx(tmp_path / "source.docx", bundle, ExportOptions("main"))
    manifest = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))
    part = bundle / manifest["documents"][0]["parts"][0]
    Image.new("RGB", (20, 20), "white").save(bundle / "p.png")
    part.write_text(part.read_text(encoding="utf-8").replace(
        "PLACEHOLDER", "![x](p.png){cx=190500 cy=190500}\n\n{{caption:fig-a}}"), encoding="utf-8")
    (bundle / "captions.json").write_text(json.dumps({"schema": SCHEMA, "captions": [
        _figure(panels=[], lead="Bundle *lead*.")]}), encoding="utf-8")
    manifest["documents"][0]["captions"] = "captions.json"
    (bundle / "bundle.json").write_text(json.dumps(manifest), encoding="utf-8")
    out = tmp_path / "built.docx"
    build_docx(bundle, "main", out)
    assert "Figure 2. Bundle lead." in _text(out)
    record = json.loads((tmp_path / "built.captions-manifest.json").read_text(encoding="utf-8"))
    assert record["captions"][0]["number"] == "Figure 2" and record["captions_file"]["sha256"]
    assert "{{caption:fig-a}}" in part.read_text(encoding="utf-8")
    manifest["documents"][0]["captions"] = "../captions.json"
    (bundle / "bundle.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="escapes"):
        build_docx(bundle, "main", tmp_path / "other.docx")


def test_delivery_profile_resolves_captions_and_companion(tmp_path):
    from docforge.markdown import deliver

    md, _ = _write(tmp_path, "See {{ref:fig-si}}.\n\n![x](p.png)\n\n{{caption:fig-a}}\n",
                   [_figure(panels=[]), _figure(id="fig-si", panels=[])])
    (tmp_path / "si.md").write_text("![x](p.png)\n\n{{caption:fig-si}}\n", encoding="utf-8")
    (tmp_path / "meta.md").write_text("# TITLE\n\nA title\n", encoding="utf-8")
    _template_file(tmp_path / "t.docx")
    shared = {"template": "t.docx", "captions": "captions.json", "metadata": "meta.md",
              "options": {"title": "A title"}}
    profile = {"delivery_dir": "delivery", "shared": shared,
               "article": {"inputs": ["main.md"], "caption_companion": "supplement"},
               "supplement": {"inputs": ["si.md"], "numbering_prefix": "S", "caption_companion": "article"}}
    (tmp_path / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
    deliver(tmp_path / "profile.json")
    texts = [_text(path) for path in (tmp_path / "delivery").rglob("*.docx")]
    assert any("See Figure S1." in text for text in texts)
    assert any("Figure S1. Response" in text for text in texts)


def test_lead_with_its_own_number_is_a_competing_source(tmp_path):
    _, sidecar = _write(tmp_path, "", [_figure(lead="**Figure 3.** Doubled.")])
    with pytest.raises(ValueError, match="its own number"):
        load_captions(sidecar)


def _plain(tmp_path, body, **figure):
    return _write(tmp_path, "![x](p.png)\n\n{{caption:f}}\n\n" + body, [_figure(id="f", panels=[], **figure)])


@pytest.mark.parametrize("body", [
    "{{ref: f}}", "{{ ref:f }}", "{{Ref:f}}", "{{ref:图1}}", "Inline {{caption:f}} here.", "{{ caption:f }}",
    "{{Caption:f}}",
])
def test_irregular_directives_are_errors_not_output(tmp_path, body):
    md, sidecar = _plain(tmp_path, body + "\n")
    with pytest.raises(ValueError, match="unresolved"):
        resolve_captions([md], sidecar)
    assert main(["md2docx", str(md), "-o", str(tmp_path / "o.docx"), "--captions", str(sidecar)]) == 2


def test_misspelled_only_directive_does_not_drop_the_caption(tmp_path):
    md, sidecar = _write(tmp_path, "![x](p.png)\n\n{{caption: f}}\n", [_figure(id="f")])
    with pytest.raises(ValueError, match="unresolved"):
        resolve_captions([md], sidecar)


@pytest.mark.parametrize("body, lead", [
    ("<!-- c --> {{ref:f}}", "L."), ("{{ref:f}} <!-- c -->", "L."), ("`<!--` then {{ref:f}}", "L."),
    ("``a` {{ref:f}}", "L."), ("{{ref:f}}", "A lone ` backtick {{ref:f}}."),
])
def test_references_beside_comments_and_backticks_resolve(tmp_path, body, lead):
    md, sidecar = _plain(tmp_path, body + "\n", lead=lead)
    resolve_captions([md], sidecar)
    text = (tmp_path / "main.resolved.md").read_text(encoding="utf-8")
    assert "{{ref" not in text and "Figure 1" in text.split("{{", 1)[0]


@pytest.mark.parametrize("lead", ["Bad <!-- open.", "Line\u2028two", "Line\u0085two", "Form\x0cfeed"])
def test_caption_text_that_would_truncate_is_rejected(tmp_path, lead):
    _, sidecar = _write(tmp_path, "", [_figure(lead=lead)])
    with pytest.raises(ValueError):
        load_captions(sidecar)


def test_duplicate_json_keys_are_rejected(tmp_path):
    sidecar = tmp_path / "c.json"
    sidecar.write_text('{"schema": "docforge.captions.v1", "captions": '
                       '[{"id": "f", "kind": "figure", "lead": "Kept?", "lead": "Wins."}]}', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate JSON key"):
        load_captions(sidecar)


@pytest.mark.parametrize("source", [
    "![x](p.png)\n\n{{caption:fig-a}}\n\n图 1. 旧图注\n",
    "![x](p.png)\n\n{{caption:fig-a}}\n\n图1 旧图注\n",
    "![x](p.png)\n\n{{caption:fig-a}}\n\n**Figure 1.** Old.\n",
    "表 1. 旧表注\n\n{{caption:tab}}\n\n" + TABLE,
    "**Table 1.** Old.\n\n{{caption:tab}}\n\n" + TABLE,
    "Supplementary Table 1. Old.\n\n{{caption:tab}}\n\n" + TABLE,
    "{{caption:tab}}\n\n" + TABLE + "\nTable 1. Below.\n",
    "{{caption:tab}}\n\n" + TABLE + "\n表 1. 下方\n",
])
def test_legacy_caption_forms_compete(tmp_path, source):
    md, sidecar = _write(tmp_path, source, [_figure(), TAB])
    with pytest.raises(ValueError, match="competing caption"):
        resolve_captions([md], sidecar)


def test_failed_write_leaves_no_partial_outputs(tmp_path, monkeypatch):
    import os

    md, sidecar = _plain(tmp_path, "Text.\n")
    real = os.replace

    def fail_on_manifest(source, destination):
        if str(destination).endswith(".json"):
            raise OSError("disk full")
        real(source, destination)

    monkeypatch.setattr(os, "replace", fail_on_manifest)
    with pytest.raises(OSError):
        resolve_captions([md], sidecar)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["captions.json", "main.md", "p.png"]


@pytest.mark.parametrize("body", ["{{ref:f}}", "{{ ref:f }}", "{{caption:f}}", "x {{caption:f}} y"])
def test_every_build_rejects_placeholders_without_a_sidecar(tmp_path, body):
    from docforge.captions import reject_leftover_in_bundle

    md, _ = _write(tmp_path, body + "\n", [])
    assert main(["md2docx", str(md), "-o", str(tmp_path / "o.docx")]) == 2
    assert not (tmp_path / "o.docx").exists()
    with pytest.raises(ValueError, match="unresolved"):
        parse_markdown(md)
    with pytest.raises(ValueError, match="unresolved"):
        reject_leftover_in_bundle("part.md", f"`{body}`")
    reject_leftover_in_bundle("part.md", "\\{\\{ref:f\\}\\} <!-- {{ref:f}} -->")


@pytest.mark.parametrize("body", [
    "Energy $E_{{ref}}$ relative to $T_{{ref}}$.",
    "The model selects {{ ref('orders') }} rows.",
    "The template prints {{ caption }} here.",
    "\\textbf{{Ref. 12}}",
])
def test_ordinary_double_braces_still_build_without_a_sidecar(tmp_path, body):
    md, _ = _write(tmp_path, body + "\n", [])
    assert main(["md2docx", str(md), "-o", str(tmp_path / "o.docx")]) == 0
    parse_markdown(md)


def test_bundle_without_captions_key_rejects_directives(tmp_path):
    from docforge.docxmd import ExportOptions, build_docx, export_docx

    source = Document()
    source.add_paragraph("PLACEHOLDER")
    source.save(tmp_path / "s.docx")
    export_docx(tmp_path / "s.docx", tmp_path / "b", ExportOptions("main"))
    manifest = json.loads((tmp_path / "b" / "bundle.json").read_text(encoding="utf-8"))
    part = tmp_path / "b" / manifest["documents"][0]["parts"][0]
    part.write_text(part.read_text(encoding="utf-8").replace("PLACEHOLDER", "{{caption:f}}"), encoding="utf-8")
    with pytest.raises(ValueError, match="unresolved"):
        build_docx(tmp_path / "b", "main", tmp_path / "o.docx")


def test_companion_end_matter_prefix_and_abstract(tmp_path):
    from docforge.captions import expand_captions

    one, two = _figure(id="a", panels=[]), _figure(id="b", panels=[])
    si, sidecar = _write(tmp_path, "See {{ref:b}}.\n", [one, two])
    other = tmp_path / "other.md"
    other.write_text("# Graphical abstract\n\n![x](p.png)\n\n{{caption:a}}\n\n# R\n\n![x](p.png)\n\n{{caption:b}}\n",
                     encoding="utf-8")

    def run(**extra):
        return expand_captions([si], sidecar, companions=[other], numbering_prefix="S", **extra)[0][0]

    assert run() == "See Figure 2.\n"
    assert run(companion_end_matter_placement="end") == "See Figure 1.\n"
    si.write_text("![x](p.png)\n\n{{caption:a}}\n", encoding="utf-8")
    other.write_text("![x](p.png)\n\n{{caption:b}}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="numbering prefix"):
        expand_captions([si], sidecar, companions=[other])
    si.write_text("# Abstract\n\n![x](p.png)\n\n# R\n\n![x](p.png)\n\n{{caption:a}}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Abstract"):
        expand_captions([si], sidecar)


@pytest.mark.parametrize("parts", [
    "Figure 1 No period\n\n@", "Figure 1 – Dash.\n\n@", "Figure 1a. Sub.\n\n@", "Fig. 1. Short.\n\n@",
    "@\n\nText.\n\nFigure 1. After.", "Figure 3. Skipped.\n\n@",
])
def test_bundle_numbering_conflicts_are_errors(tmp_path, parts):
    from docforge.captions import expand_bundle_parts

    _, sidecar = _write(tmp_path, "", [_figure(id="f", panels=[])])
    content = parts.replace("@", "![x](p.png)\n\n{{caption:f}}") + "\n"
    with pytest.raises(ValueError, match="numbering|competing"):
        expand_bundle_parts([tmp_path / "part.md"], [content], sidecar)


def test_bundle_scheme_captions_count_separately(tmp_path):
    from docforge.captions import expand_bundle_parts

    _, sidecar = _write(tmp_path, "", [_figure(id="f", panels=[])])
    content = "Scheme 1. Route.\n\n![x](p.png)\n\n{{caption:f}}\n"
    (tmp_path / "part.md").write_text(content, encoding="utf-8")
    assert expand_bundle_parts([tmp_path / "part.md"], [content], sidecar)[1]["captions"][0]["number"] == "Figure 1"


def test_existing_caption_manifest_needs_force(tmp_path):
    md, sidecar = _write(tmp_path, "![x](p.png)\n\n{{caption:f}}\n", [_figure(id="f", panels=[])])
    record = tmp_path / "o.captions-manifest.json"
    record.write_text("keep", encoding="utf-8")
    command = ["md2docx", str(md), "-o", str(tmp_path / "o.docx"), "--captions", str(sidecar)]
    assert main(command) == 2 and record.read_text(encoding="utf-8") == "keep"
    assert main([*command, "--force"]) == 0


@pytest.mark.parametrize("lead", ["Fig. 3. x", "Figure 3 x", "Figure 3a. x", "Supplementary Figure 3. x", "图 3. 内容", "图3反应"])
def test_more_own_number_spellings(tmp_path, lead):
    _, sidecar = _write(tmp_path, "", [_figure(lead=lead)])
    with pytest.raises(ValueError, match="its own number"):
        load_captions(sidecar)


def test_decimal_after_table_word_is_not_a_number(tmp_path):
    _, sidecar = _write(tmp_path, "", [_figure(lead="Table 3.5 K data")])
    assert load_captions(sidecar)


def test_parser_accepts_a_path_stand_in_without_a_name(tmp_path):
    md = tmp_path / "x.md"
    md.write_text("Text.\n", encoding="utf-8")

    class StandIn:
        parent = tmp_path

        def read_text(self, *, encoding):
            return md.read_text(encoding=encoding)

        def __str__(self):
            return str(md)

    assert parse_markdown(StandIn())[0].text == "Text."
