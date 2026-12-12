"""``docforge html``: render, check and exit codes."""

from __future__ import annotations

import shutil
from pathlib import Path

from lxml import html as lxml_html

from docforge.cli import main

FIXTURES = Path(__file__).parent / "fixtures" / "html"


def test_render_then_check(tmp_path: Path, capsys) -> None:
    source = tmp_path / "small.md"
    shutil.copyfile(FIXTURES / "small.md", source)
    output = tmp_path / "site" / "small.html"
    assert main(["html", str(source), "-o", str(output), "--document-id", "main"]) == 0
    out, err = capsys.readouterr()
    assert out.startswith("wrote ") and "html.unsafe_url" in err
    root = lxml_html.parse(str(output)).getroot()
    assert root.get_element_by_id("df-document").get("data-df-document") == "main"
    assert (tmp_path / "site" / "small.sha256").is_file()
    # The page records no machine path: not the source directory, not the output directory.
    text = output.read_text(encoding="utf-8")
    assert str(tmp_path) not in text and tmp_path.as_posix() not in text

    assert main(["html", "--check", str(output)]) == 0
    assert capsys.readouterr().out.startswith("pass: small.html")

    assert main(["html", str(source), "-o", str(output)]) == 2  # exists without --force
    assert main(["html", str(source), "-o", str(output), "--force"]) == 0


def test_tex_source_and_default_document_id(tmp_path: Path) -> None:
    output = tmp_path / "small.html"
    assert main(["html", str(FIXTURES / "small.tex"), "-o", str(output)]) == 0
    root = lxml_html.parse(str(output)).getroot()
    assert root.get_element_by_id("df-document").get("data-df-document") == "small"


def test_failed_check_exits_1(tmp_path: Path, capsys) -> None:
    output = tmp_path / "page.html"
    assert main(["html", str(FIXTURES / "small.tex"), "-o", str(output)]) == 0
    output.write_text(output.read_text(encoding="utf-8").replace("<main>", '<main><p onclick="x()">x</p>', 1), encoding="utf-8")
    capsys.readouterr()
    assert main(["html", "--check", str(output)]) == 1
    out, err = capsys.readouterr()
    assert out.startswith("fail: page.html") and "html.contract.active_content" in err


def test_reader_error_refuses_the_page(tmp_path: Path, capsys) -> None:
    source = tmp_path / "doc.md"
    source.write_text("# T\n\n![missing image](fig/missing.png)\n", encoding="utf-8")
    output = tmp_path / "doc.html"
    assert main(["html", str(source), "-o", str(output)]) == 1
    assert "resource.missing" in capsys.readouterr().err
    assert not output.exists() and not (tmp_path / "doc.sha256").exists()


def test_usage_errors_exit_2(tmp_path: Path, capsys) -> None:
    assert main(["html", str(FIXTURES / "small.md")]) == 2  # no -o
    assert main(["html", "--check", str(FIXTURES / "small.md"), "-o", str(tmp_path / "x.html")]) == 2
    assert main(["html", "--check", str(tmp_path / "missing.html")]) == 2
    assert main(["html", str(FIXTURES / "small.md"), "-o", str(tmp_path / "x.txt")]) == 2
    assert main(["html", str(FIXTURES / "small.md"), "-o", str(tmp_path / "x.html"), "--document-id", "Bad Id"]) == 2
    assert not list(tmp_path.iterdir())
