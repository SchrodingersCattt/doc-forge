"""Acceptance checks for native document bindings."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from lxml import html as tree

from docforge.api import read
from docforge.bindings import read_bound_source, review_exemption, write_binding_outputs
from docforge.cli import main
from docforge.contracts import Actor, digest_bytes
from docforge.data import DataResolver, candidate_lock, read_lock, read_registry, recorded_run, write_lock
from docforge.html import check_html_contract, render_document
from docforge.publish import VerificationError


def _record(workspace: Path, value: float = 1.237) -> None:
    with recorded_run(workspace, id="collect") as run:
        run.write_json("summary", "summary.json", {
            "mean": {"value": value, "unit": "K", "uncertainty": 0.017},
            "comment": r"<b> & \input{ignored} | 50%",
            "secret": "unshared observation",
        })
        run.write_table("measurements", "measurements.csv", [{"case": "a", "value": value}], key=["case"])


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    _record(tmp_path)
    write_lock(tmp_path, candidate_lock(tmp_path, read_registry(tmp_path)))
    return tmp_path


def _resolver(root: Path, mode: str = "pinned") -> DataResolver:
    return DataResolver(root, read_registry(root), read_lock(root), mode=mode)


@pytest.mark.parametrize(("prefix", "label", "suffix"), [
    ("", "- recorded remark", ""), ("", "1. regular note", ""), ("", "---", ""), ("", "+ note", ""),
    ("", "Table: model notes", ""), ("", "Table", ": split across the binding"), ("", "Table 2. sample", ""),
    ("", "Keywords: category", ""), ("", "Table note: retained", ""), ("", "Table widths: malformed", ""),
    ("", "# heading-like label", ""), ("", "> quote-like label", ""), ("", "[1] reference-like label", ""),
    ("", "![label](relative.png)", ""), ("", "! comment-like label", ""), ("", "| label |", ""),
    ("", "literal ` sign", ""), ("Table ", "note: retained", ""), ("Key", "words: category", ""),
    ("A result (x) (", "Figure 2", ")"),
])
def test_native_markdown_readback_preserves_literal_block_prefix(tmp_path, prefix, label, suffix):
    with recorded_run(tmp_path, id="capture") as run:
        run.write_json("category", "category.json", {"label": label})
    write_lock(tmp_path, candidate_lock(tmp_path, read_registry(tmp_path)))
    source = tmp_path / "main.md"
    source.write_text(prefix + "{{df label data:category#/label}}" + suffix + "\n", encoding="utf-8")
    result = read_bound_source(source, document_id="main", resolver=_resolver(tmp_path))
    assert result.ok, result.diagnostics
    staged = tmp_path / "resolved.md"
    write_binding_outputs(result, source=source, output=staged)
    for document in (result.document, read(staged).document):
        assert [(b.kind, b.attrs, b.plain()) for b in document.blocks] == [("paragraph", (), prefix + label + suffix)]


def test_markdown_literal_text_in_prose_and_table_cells(tmp_path):
    labels = [
        r"<b> & \input{ignored} | 50%", "A & B < C > D # E", "&ndash; &#8211; &amp;", "<!-- literal -->",
        "[link](relative.md)", "**bold** *emphasis* _under_ ~~strike~~", "$x$ and $$y$$", r"Macros \cite{key} \textbf{value}",
        "C-C (x) (Figure 2)", "  padded label  ", "  ", "尾端 ≤ 5 μm", "A | B", "ending slash \\",
    ]
    with recorded_run(tmp_path, id="capture") as run:
        run.write_json("category", "category.json", labels)
    write_lock(tmp_path, candidate_lock(tmp_path, read_registry(tmp_path)))
    source = tmp_path / "main.markdown"
    body = "\r\n\r\n".join(
        f"Before {{{{df prose-{index} data:category#/{index}}}}} after."
        for index in range(len(labels))
    )
    rows = "\r\n".join(f"|{{{{df cell-{index} data:category#/{index}}}}}| Keep |" for index in range(len(labels)))
    authoring = f"{body}\r\n\r\n| Label | Control |\r\n| :--- | --- |\r\n{rows}\r\n"
    payload = authoring.encode("utf-8-sig")
    source.write_bytes(payload)

    result = read_bound_source(source, document_id="main", resolver=_resolver(tmp_path))
    assert result.ok, result.diagnostics
    assert [occ.display for occ in result.occurrences] == labels * 2
    staged = tmp_path / "resolved.markdown"
    write_binding_outputs(result, source=source, output=staged)
    assert source.read_bytes() == payload
    assert staged.read_bytes().startswith(b"\xef\xbb\xbfBefore ")
    assert staged.read_bytes().count(b"\r\n") == payload.count(b"\r\n")

    for document in (result.document, read(staged).document):
        assert [block.kind for block in document.blocks] == ["paragraph"] * len(labels) + ["table"]
        assert [block.plain() for block in document.blocks[:-1]] == [f"Before {label} after." for label in labels]
        assert document.references == () and document.resources == ()
        assert [[cell.plain() for cell in row.children] for row in document.blocks[-1].children] == (
            [["Label", "Control"]] + [[label, "Keep"] for label in labels]
        )


def test_markdown_unrepresentable_values_fail_strict_and_redact_in_draft(tmp_path):
    with recorded_run(tmp_path, id="capture") as run:
        run.write_json("category", "category.json", {
            "other": "good value", "ticks": "use `name`", "dash": "literal — dash", "nested": "show ] this",
        })
    write_lock(tmp_path, candidate_lock(tmp_path, read_registry(tmp_path)))
    source = tmp_path / "main.md"
    source.write_text(
        "{{df other data:category#/other}}\n\n{{df tick data:category#/ticks}}\n\n"
        "{{df dash data:category#/dash}}\n\n[{{df nested data:category#/nested}}](relative.md)\n",
        encoding="utf-8",
    )
    resolver = _resolver(tmp_path)
    strict = read_bound_source(source, document_id="main", resolver=resolver, required=["nested"])
    assert not strict.ok
    assert {item.code for item in strict.diagnostics} == {"binding.markdown_literal", "binding.required"}
    assert [item["consumer"] for item in strict.usage] == ["occurrence:main/other"]
    staged = tmp_path / "resolved.md"
    staged.write_text("Existing output.\n", encoding="utf-8")
    with pytest.raises(VerificationError, match="binding result has errors"):
        write_binding_outputs(strict, source=source, output=staged, force=True)
    assert staged.read_text(encoding="utf-8") == "Existing output.\n"

    draft = read_bound_source(source, document_id="main", resolver=resolver, strict=False)
    assert draft.ok and len(draft.diagnostics) == 3
    assert set(draft.inspection["occurrences"]) == {"occurrence:main/other"}
    assert len(draft.inspection["resources"]) == 1
    assert all(value not in draft.resolved_source for value in ("use", "literal", "show"))
    write_binding_outputs(draft, source=source, output=staged, force=True)
    blocks = read(staged).document.blocks
    assert [item.plain() for item in blocks] == ["good value"] + ["unavailable"] * 3
    assert blocks[-1].inlines[0].kind == "link"


@pytest.mark.parametrize(
    ("filename", "text", "stage_math"),
    [
        ("main.md",
         "Before {{df prose data:summary#/mean decimals=2}} after.\n\n"
         "| Case | Measurement |\n| --- | --- |\n| a | {{df cell data:measurements#row[case=a]/value decimals=2}} |\n",
         "±"),
        ("main.tex",
         r"\documentclass{article}" "\n" r"\begin{document}" "\n"
         r"Before \dfbind[decimals=2]{prose}{data:summary#/mean} after." "\n\n"
         r"\begin{tabular}{ll}" "\n" r"Case & Measurement \\" "\n"
         r"a & \dfbind[decimals=2]{cell}{data:measurements#row[case=a]/value} \\" "\n"
         r"\end{tabular}" "\n" r"\end{document}" "\n",
         r"\ensuremath{\pm}"),
    ],
)
def test_native_prose_and_cells_use_stable_pinned_handles(workspace, filename, text, stage_math):
    file = workspace / filename
    file.write_bytes(text.encode())
    before = file.read_bytes()
    result = read_bound_source(file, document_id="main", resolver=_resolver(workspace), required=["prose", "cell"])
    assert result.ok, result.diagnostics
    assert result.source_revision == digest_bytes(before)
    assert file.read_bytes() == before
    assert [item.display for item in result.occurrences] == ["(1.24 ± 0.02) K", "1.24"]
    assert stage_math in result.resolved_source
    assert [item["consumer"] for item in result.usage] == ["occurrence:main/prose", "occurrence:main/cell"]
    assert all("@sha256:" in item["uses"][0] for item in result.usage)
    projected = render_document(result.document, document_id="main", inspection=result.inspection,
                                source_revision=result.source_revision)
    assert check_html_contract(projected.html).ok
    root = tree.fromstring(projected.html)
    assert root.xpath("//td//*[@data-df-occurrence='occurrence:main/cell']")
    assert root.xpath("//p//*[@data-df-occurrence='occurrence:main/prose']")
    assert "Before (1.24 ± 0.02) K after." in root.text_content()
    key = str(result.occurrences[0].ref)
    assert result.inspection["resources"][key]["value"] == {"value": "1.237", "unit": "K", "uncertainty": "0.017"}
    assert result.inspection["resources"][key]["selector"] == "#/mean"


def test_comments_code_and_math_are_literal_in_both_formats(workspace):
    tick = chr(96)
    md = "{{df duplicate data:summary#/mean}}"
    tex = r"\dfbind{duplicate}{data:summary#/mean}"
    markdown = (
        f"{tick}{md}{tick}\n\n{tick * 3}text\n{md}\n{tick * 3}\n\n"
        f"! {md}\n\n<!-- {md}\n{md} -->\n\n$ x+{md} $\n\n{{{{df real data:summary#/mean decimals=2}}}}\n"
    )
    latex = "\n".join((
        r"\begin{document}", f"% {tex}", f"\\verb|{tex}|", f"\\lstinline|{tex}|", f"\\mintinline{{text}}|{tex}|",
        r"\begin{verbatim}", tex, r"\end{verbatim}", "$" + tex + "$", "",
        r"\dfbind[decimals=2]{real}{data:summary#/mean}", r"\end{document}",
    ))
    for extension, source in (("md", markdown), ("tex", latex)):
        file = workspace / f"literal.{extension}"
        file.write_bytes(source.encode())
        result = read_bound_source(file, document_id="main", resolver=_resolver(workspace))
        assert result.ok, result.diagnostics
        assert [item.occurrence.anchor for item in result.occurrences] == ["real"]
        assert "duplicate" in result.resolved_source and "real" not in result.resolved_source


def test_duplicate_wrong_scope_required_and_attributed_exemption(workspace):
    file = workspace / "main.md"
    file.write_text(
        "{{df repeated data:summary#/mean}} and {{df repeated data:summary#/mean}}\n"
        "{{df occurrence:si/wrong data:summary#/mean}}\n",
        encoding="utf-8",
    )
    duplicate = read_bound_source(file, document_id="main", resolver=_resolver(workspace))
    assert {item.code for item in duplicate.diagnostics} >= {"binding.duplicate", "binding.occurrence"}
    assert not duplicate.ok and not duplicate.usage

    file.write_text("Published without this optional value.\n", encoding="utf-8")
    exemption = review_exemption("occurrence:main/skipped", source_revision=digest_bytes(file.read_bytes()),
                                 reviewer=Actor("human", "reviewer"), reason="Report this value in the supplement.")
    assert read_bound_source(file, document_id="main", resolver=_resolver(workspace),
                             required=["skipped"], exemptions=[exemption]).ok
    file.write_text("Changed manuscript.\n", encoding="utf-8")
    rejected = read_bound_source(file, document_id="main", resolver=_resolver(workspace),
                                 required=["skipped"], exemptions=[exemption])
    assert not rejected.ok
    assert {item.code for item in rejected.diagnostics} == {"binding.exemption_invalid", "binding.required"}


def test_stale_draft_rounding_and_historical_replay(workspace):
    file = workspace / "main.md"
    file.write_text("{{df value data:summary#/mean decimals=2}}\n", encoding="utf-8")
    old_files = {path.name: path.read_bytes() for path in workspace.glob("*.json")}
    before = read_bound_source(file, document_id="main", resolver=_resolver(workspace))
    _record(workspace, 1.238)
    strict = read_bound_source(file, document_id="main", resolver=_resolver(workspace))
    draft = read_bound_source(file, document_id="main", resolver=_resolver(workspace, "draft"), strict=False)
    assert not strict.ok and strict.occurrences[0].state == "stale"
    assert draft.ok and draft.occurrences[0].state == "stale"
    assert draft.occurrences[0].display == before.occurrences[0].display
    assert draft.occurrences[0].ref.version != before.occurrences[0].ref.version
    assert (workspace / "docforge.data.lock.json").read_bytes() == old_files["docforge.data.lock.json"]
    for name, data in old_files.items():
        (workspace / name).write_bytes(data)
    replay = read_bound_source(file, document_id="main", resolver=_resolver(workspace))
    assert replay.ok and replay.inspection == before.inspection


@pytest.mark.parametrize(("extension", "macro"), [
    ("md", "{{df public data:summary#/comment}} and {{df private data:summary#/secret}}"),
    ("tex", r"\dfbind{public}{data:summary#/comment} and \dfbind{private}{data:summary#/secret}"),
])
def test_authorization_and_plain_text_escaping(workspace, extension, macro):
    source = workspace / f"report.{extension}"
    source.write_text(macro, encoding="utf-8")
    result = read_bound_source(source, document_id="main", resolver=_resolver(workspace), strict=False,
                               authorize=lambda ref: ref.selector == "/comment")
    assert result.ok
    assert [item.code for item in result.diagnostics] == ["binding.unauthorized"]
    assert "secret" not in json.dumps(result.inspection)
    assert "unshared observation" not in result.resolved_source
    assert "<b>" not in result.resolved_source and r"\input{ignored}" not in result.resolved_source
    rendered = render_document(result.document, document_id="main", inspection=result.inspection)
    root = tree.fromstring(rendered.html)
    assert not root.xpath("//article//b")
    assert r"<b> & \input{ignored} | 50%" in root.text_content()


def test_cli_publishes_verified_source_and_usage(workspace, capsys):
    source = workspace / "main.tex"
    source.write_text(r"\dfbind[decimals=2]{value}{data:summary#/mean}", encoding="utf-8")
    output, usage = workspace / "staged.tex", workspace / "usage.json"
    args = [
        "bind", str(source), "--workspace", str(workspace), "--document-id", "main", "--required", "value",
        "--output", str(output), "--usage", str(usage), "--json",
    ]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert r"\dfbind" not in output.read_text(encoding="utf-8")
    assert output.with_suffix(".tex.sha256").read_text().split()[0] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert json.loads(usage.read_bytes())["schema"] == "docforge.usage.v1"

    result = read_bound_source(source, document_id="main", resolver=_resolver(workspace))
    with pytest.raises(ValueError, match="other than the authoring source"):
        write_binding_outputs(result, source=source, output=source, force=True)
    source.write_text("Changed.\n", encoding="utf-8")
    previous = output.read_bytes()
    with pytest.raises(VerificationError, match="source changed"):
        write_binding_outputs(result, source=source, output=output, force=True)
    assert output.read_bytes() == previous


def test_changed_explicit_version_and_corrupt_table_never_supply_a_value(workspace):
    source = workspace / "main.md"
    wrong = "sha256:" + "f" * 64
    source.write_text("{{df old data:summary@" + wrong + "#/mean decimals=2}}\n", encoding="utf-8")
    for mode in ("pinned", "draft"):
        result = read_bound_source(source, document_id="main", resolver=_resolver(workspace, mode),
                                   strict=mode == "pinned")
        assert not result.usage
        assert result.occurrences[0].state == "stale"
        assert result.diagnostics[0].code == "binding.version_mismatch"
        assert "1.24" not in result.resolved_source

    (workspace / "measurements.csv").write_bytes(b"case,value\na,1.237\na,9.0\n")
    source.write_text("{{df cell data:measurements#row[case=a]/value}}\n", encoding="utf-8")
    result = read_bound_source(source, document_id="main", resolver=_resolver(workspace))
    assert not result.ok and not result.usage
    assert result.occurrences[0].state == "unavailable"


def test_document_example_executes(tmp_path, monkeypatch):
    import re

    docs = Path(__file__).resolve().parents[1] / "docs" / "bindings.md"
    fence = chr(96) * 3
    example, = re.findall(rf"^{fence}python\n(.*?)^{fence}", docs.read_text(encoding="utf-8"), flags=re.M | re.S)
    monkeypatch.chdir(tmp_path)
    exec(compile(example, str(docs), "exec"), {"__name__": "bindings_example"})


def test_markdown_reader_refuses_an_outside_image_before_opening_it(tmp_path, monkeypatch):
    root = tmp_path / "study"
    root.mkdir()
    _record(root)
    write_lock(root, candidate_lock(root, read_registry(root)))
    outside = tmp_path / "other-image.png"
    outside.write_bytes(b"local test fixture")
    source = root / "main.md"
    source.write_text("![Image](../other-image.png)\n", encoding="utf-8")

    read_bytes = Path.read_bytes

    def track(path):
        assert path != outside, "the source reader opened an external asset"
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", track)
    with pytest.raises(ValueError, match="outside the authorized workspace"):
        read_bound_source(source, document_id="main", resolver=_resolver(root))
