"""Tests for the docforge markdown block parser and OMML math builders."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from lxml import etree

from docforge.markdown.blocks import Block
from docforge.markdown.launcher import normalize_typography, parse_markdown, render_blocks_to_doc


class BlockTests(unittest.TestCase):
    def test_block_as_dict(self) -> None:
        block = Block("table", rows=(("a", "b"), ("1", "2")))
        payload = block.as_dict()
        self.assertEqual(payload["kind"], "table")
        self.assertEqual(payload["rows"], [["a", "b"], ["1", "2"]])

    def test_block_defaults(self) -> None:
        block = Block("heading", "Title", level=1)
        self.assertEqual(block.rows, ())
        self.assertEqual(block.path, "")

    def test_bang_comments_are_ignored_and_image_options_are_parsed(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "source.md"
            path.write_text(
                "! internal Chinese blueprint\n\nVisible paragraph.\n\n"
                "![Figure 1|span=page|orientation=portrait](figure.png)\n\n"
                "Figure 1. Caption.\n",
                encoding="utf-8",
            )
            blocks = parse_markdown(path)
            self.assertEqual([block.kind for block in blocks], ["paragraph", "image", "paragraph"])
            self.assertEqual(
                blocks[1].options,
                (("span", "page"), ("orientation", "portrait")),
            )
            kept = parse_markdown(path, strip_comments=False)
            self.assertIn("[TODO: internal Chinese blueprint]", [block.text for block in kept])


class OmmlTests(unittest.TestCase):
    def test_math_commands_table(self) -> None:
        from docforge.markdown.omml import MATH_COMMANDS

        self.assertIn(r"\alpha", MATH_COMMANDS)
        self.assertEqual(MATH_COMMANDS[r"\AA"], "Å")

    def test_parse_math_omml_runs(self) -> None:
        from docforge.markdown.omml import parse_math_omml

        elements = parse_math_omml(r"E = m c^2")
        # Whitespace, letters/digits/operators split into runs; the exponent
        # becomes an m:sSup element.
        names = [element.tag.rsplit("}", 1)[-1] for element in elements]
        self.assertTrue(all(name in ("r", "sSup", "sSub", "sSubSup") for name in names))
        self.assertIn("sSup", names)

        texts = "".join(
            node.text or ""
            for element in elements
            for node in element.iter()
            if node.tag.endswith("t") and node.text
        )
        self.assertEqual(texts.replace(" ", ""), "E=mc2")

    def test_parse_math_frac(self) -> None:
        from docforge.markdown.omml import parse_math_omml

        elements = parse_math_omml(r"\frac{1}{2}")
        self.assertEqual(elements[0].tag.rsplit("}", 1)[-1], "f")

    def test_parse_display_pmatrix(self) -> None:
        from docforge.markdown.omml import parse_math_omml

        elements = parse_math_omml(
            r"M=\begin{pmatrix}3&0&0\\0&2&2\\0&-2&2\end{pmatrix}"
        )
        names = [node.tag.rsplit("}", 1)[-1] for element in elements for node in element.iter()]
        self.assertIn("d", names)
        self.assertIn("m", names)
        self.assertEqual(names.count("mr"), 3)
        self.assertEqual(names.count("e"), 10)
        self.assertNotIn("mPr", names)
        self.assertNotIn("count", names)

    def test_inline_math_uses_ordinary_runs_and_true_scripts(self) -> None:
        document = render_blocks_to_doc(
            [Block("paragraph", r"The clock is $t_{\mathrm{chem}}$ and $ClO_4^-$. ")]
        )
        paragraph = document.paragraphs[0]
        self.assertNotIn("oMath", paragraph._p.xml)
        self.assertTrue(any(run.text == "t" and run.italic for run in paragraph.runs))
        self.assertTrue(any(run.text == "chem" and run.font.subscript for run in paragraph.runs))
        self.assertTrue(any(run.text == "4" and run.font.subscript for run in paragraph.runs))
        self.assertTrue(any(run.text == "–" and run.font.superscript for run in paragraph.runs))

    def test_inline_chemical_delimiters_use_formatted_runs(self) -> None:
        document = render_blocks_to_doc(
            [Block("paragraph", r"The unit is $[\mathrm{K}(\mathrm{ClO}_4)_3]$.")]
        )
        paragraph = document.paragraphs[0]
        self.assertNotIn("oMath", paragraph._p.xml)
        self.assertEqual(paragraph.text, "The unit is [K(ClO4)3].")
        placed = [
            (char, "subscript" if run.font.subscript else "superscript" if run.font.superscript else "baseline")
            for run in paragraph.runs
            for char in run.text
        ]
        self.assertIn(("4", "subscript"), placed)
        self.assertIn(("3", "subscript"), placed)
        for char in "()[]":
            self.assertIn((char, "baseline"), placed)
            self.assertNotIn((char, "subscript"), placed)

    def test_inline_chemical_delimiter_keeps_following_space(self) -> None:
        document = render_blocks_to_doc(
            [Block("paragraph", r"loss of $[\mathrm{K}(\mathrm{ClO}_4)_6]$ coordination")]
        )
        xml = document.paragraphs[0]._p.xml
        self.assertNotIn("oMath", xml)
        self.assertIn('xml:space="preserve"> coordination', xml)

    def test_inline_math_preserves_reaction_arrows(self) -> None:
        document = render_blocks_to_doc(
            [Block("paragraph", r"$A \rightarrow B$ and $C \longrightarrow D$.")]
        )
        text = document.paragraphs[0].text
        self.assertEqual(text, "A → B and C ⟶ D.")

    def test_inline_math_greek_symbols_and_unbraced_macro_subscript(self) -> None:
        document = render_blocks_to_doc(
            [Block("paragraph", r"$\mathbf v_\kappa$, $\Pi_{i,\eta\kappa}$, "
                r"$\boldsymbol\Xi$, $\boldsymbol\Theta_\tau$, and $\otimes$.")]
        )
        paragraph = document.paragraphs[0]
        self.assertEqual(paragraph.text, "vκ, Πi,ηκ, Ξ, Θτ, and ⊗.")
        self.assertTrue(any(run.text == "κ" and run.font.subscript for run in paragraph.runs))
        self.assertTrue(any(run.text == "Ξ" and run.bold for run in paragraph.runs))
        self.assertTrue(any(run.text == "τ" and run.font.subscript for run in paragraph.runs))

    def test_inline_bold_vector_bar_and_max_operator(self) -> None:
        document = render_blocks_to_doc(
            [Block("paragraph", r"mean $\bar{\mathbf f}_i$ and $\max_i\mathrm{dev}_i$.")]
        )
        paragraph = document.paragraphs[0]
        self.assertEqual(paragraph.text, "mean f\u0305i and maxidevi.")
        self.assertTrue(any("f\u0305" in run.text and run.bold for run in paragraph.runs))
        self.assertTrue(any(run.text == "i" and run.font.subscript for run in paragraph.runs))

    def test_inline_math_preserves_functions_accents_and_primes_in_word_xml(self) -> None:
        from io import BytesIO
        from zipfile import ZipFile

        from lxml import etree

        document = render_blocks_to_doc([
            Block("paragraph", r"Angles use $\theta_i=\arccos|\hat{\mathbf{n}}_i\cdot\hat{\mathbf{n}}_0|$."),
            Block("paragraph", r"Other terms include $a\ln(2)$, $\sin(x)$, and $c^{\prime *}$."),
        ])
        artifact = BytesIO()
        document.save(artifact)
        with ZipFile(artifact) as bundle:
            root = etree.fromstring(bundle.read("word/document.xml"))
        w = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        runs = root.xpath("//w:r", namespaces=w)

        def run_text(run):
            return "".join(run.xpath("w:t/text()", namespaces=w)).strip()

        for function in ("arccos", "ln", "sin"):
            (operator,) = [run for run in runs if function in run_text(run)]
            self.assertIn(
                operator.xpath("w:rPr/w:i/@w:val", namespaces=w),
                ([], ["0"], ["false"]),
            )
        vectors = [run for run in runs if run_text(run) == "n\u0302"]
        self.assertEqual(len(vectors), 2)
        self.assertTrue(all(run.xpath("w:rPr/w:b", namespaces=w) for run in vectors))
        self.assertIn(
            "\u2032",
            "".join(
                run_text(run)
                for run in runs
                if run.xpath("w:rPr/w:vertAlign/@w:val", namespaces=w) == ["superscript"]
            ),
        )

    def test_inline_math_spaces_binary_operators(self) -> None:
        document = render_blocks_to_doc(
            [Block("paragraph", r"$\tau=t-t_{\mathrm{chem}}$ and $E=-mR$.")]
        )
        text = document.paragraphs[0].text
        self.assertEqual(text, "τ = t – tchem and E = –mR.")

        spaced = render_blocks_to_doc(
            [Block("paragraph", r"$\tau = t - t_{\mathrm{chem}}$.")]
        )
        self.assertEqual(spaced.paragraphs[0].text, "τ = t – tchem.")

        uncertainty = render_blocks_to_doc(
            [Block("paragraph", r"$61.3 \pm 1.1\%$ and $t_{\mathrm{chem}} = 0$.")]
        )
        self.assertEqual(uncertainty.paragraphs[0].text, "61.3 ± 1.1% and tchem = 0.")
        self.assertNotIn("  ", uncertainty.paragraphs[0].text)

        split_math = render_blocks_to_doc(
            [Block("paragraph", r"61.3 $\pm$ 1.1% and mean $\pm$ S.E.")]
        )
        self.assertEqual(split_math.paragraphs[0].text, "61.3 ± 1.1% and mean ± S.E.")
        self.assertNotIn("  ", split_math.paragraphs[0].text)

    def test_standalone_font_override_preserves_inline_formatting(self) -> None:
        document = render_blocks_to_doc(
            [Block("paragraph", "C<sub>36</sub>Fe *d* **bold**")],
            font_family="Times New Roman",
            east_asia_font="Times New Roman",
        )
        runs = [run for paragraph in document.paragraphs for run in paragraph.runs]
        self.assertTrue(all(run.font.name == "Times New Roman" for run in runs))
        self.assertTrue(any(run.bold and run.text == "bold" for run in runs))
        self.assertTrue(any(run.italic and run.text == "d" for run in runs))
        self.assertTrue(any(run.font.subscript and run.text == "36" for run in runs))

    def test_inline_code_keeps_consolas_in_rendered_blocks(self) -> None:
        document = render_blocks_to_doc(
            [
                Block("paragraph", "Use `loss.type` in prose."),
                Block("bullet", "Select `ener` here."),
                Block("heading", "Setting `loss.type`", level=2),
                Block("table", rows=(("Key", "Value"), ("`loss.type`", "`ener`"))),
            ],
            font_family="Arial",
            east_asia_font="SimHei",
        )
        for paragraph in document.paragraphs:
            for run in paragraph.runs:
                if run.text in {"loss.type", "ener"}:
                    self.assertEqual(run.font.name, "Consolas")
        for cell in document.tables[0].rows[1].cells:
            self.assertEqual(next(run for run in cell.paragraphs[0].runs if run.text).font.name, "Consolas")
        self.assertEqual(document.paragraphs[0].runs[0].font.name, "Arial")

    def test_nested_scripts_inside_bold_or_italic_markup_are_preserved(self) -> None:
        document = render_blocks_to_doc(
            [Block("paragraph", "**(C<sub>6</sub>H<sub>8</sub>N)SnCl<sub>3</sub>**")]
        )
        runs = document.paragraphs[0].runs
        assert any(run.text == "6" and run.font.subscript and run.bold for run in runs)
        assert any(run.text == "3" and run.font.subscript and run.bold for run in runs)

    def test_display_equations_are_omml_and_numbered(self) -> None:
        document = render_blocks_to_doc(
            [Block("equation", r"E = mc^2"), Block("equation", r"a = b")]
        )
        xml = document._element.xml
        self.assertEqual(xml.count("<m:oMathPara>"), 2)
        self.assertEqual(len(document.tables), 2)
        self.assertEqual([table.cell(0, 2).text for table in document.tables], ["(1)", "(2)"])
        for table in document.tables:
            self.assertIn("oMathPara", table.cell(0, 1)._tc.xml)
            self.assertNotIn("w:tab", table._tbl.xml)

    def test_display_equation_source_preserves_authored_lines(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "source.md"
            path.write_text(
                "$$\n\\begin{aligned}\na &= b,\\\\\nc &= d.\n\\end{aligned}\n$$\n",
                encoding="utf-8",
            )
            blocks = parse_markdown(path)
        self.assertEqual(
            blocks[0].text,
            "\\begin{aligned}\na &= b,\\\\\nc &= d.\n\\end{aligned}",
        )

    def test_unclosed_and_empty_display_equations_fail(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "source.md"
            path.write_text("$$\na=b\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"Unclosed display equation.*:1"):
                parse_markdown(path)
            path.write_text("$$\n\n$$\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"Empty display equation.*:1"):
                parse_markdown(path)

    def test_pandoc_math_backend_emits_native_omml_structures(self) -> None:
        document = render_blocks_to_doc(
            [
                Block(
                    "equation",
                    r"""\begin{aligned}
M_{i,\ell} &= \sqrt{\frac14+\sum_{j\in\mathcal N_i}\chi_{ij,\ell}^2},\\
\mathbf h^{(\tau)} &= \mathbf v^{(\tau)}\odot\mathrm{SiLU}\bigl(\mathbf g^{(\tau)}\bigr),\\
\Pi_{i,\eta\kappa} &= \left\lVert\mathbf Q_\eta\mathbf v_\kappa\right\rVert^2.
\end{aligned}""",
                )
            ]
        )
        xml = document._element.xml
        self.assertEqual(xml.count("<m:oMathPara>"), 1)
        # Pandoc 2.9 emits ``m:m`` while 3.9 emits an equivalent ``m:eqArr``
        # wrapper for aligned rows.
        self.assertTrue("<m:m>" in xml or "<m:eqArr>" in xml)
        self.assertIn("<m:rad>", xml)
        self.assertIn("<m:f>", xml)
        self.assertIn("<m:nary>", xml)
        self.assertIn("<m:d>", xml)
        self.assertTrue(
            '<m:sty m:val="b"' in xml or '<m:sty m:val="bi"' in xml
        )
        root = etree.fromstring(document._element.xml.encode("utf-8"))
        rendered_math = "".join(
            root.xpath(
                "//m:oMathPara//m:t/text()",
                namespaces={"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"},
            )
        )
        for leaked in ("mathcal", "mathbf", "left", "right", "lVert", "rVert"):
            self.assertNotIn(leaked, rendered_math)
        self.assertIn("(1)", xml)

    def test_math_text_may_contain_command_like_words(self) -> None:
        document = render_blocks_to_doc(
            [Block("equation", r"x_{\mathrm{left}}=\operatorname{sqrt}(y)")]
        )
        xml = document._element.xml
        self.assertIn("left", xml)
        self.assertIn("sqrt", xml)

    def test_standalone_heading_text_and_style_are_black(self) -> None:
        document = render_blocks_to_doc(
            [Block("heading", "Methods", level=1), Block("heading", "Details", level=2)]
        )
        for paragraph in document.paragraphs:
            if not paragraph.style.name.startswith("Heading"):
                continue
            assert paragraph.style.font.color.rgb is not None
            assert str(paragraph.style.font.color.rgb) == "000000"
            assert paragraph.runs
            assert all(run.font.color.rgb is not None for run in paragraph.runs)
            assert all(str(run.font.color.rgb) == "000000" for run in paragraph.runs)

    def test_math_fence_is_native_display_equation(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "source.md"
            path.write_text("``` math\nD_{zz}(r)=\\frac{n(+E_z)}{E_z^2}\n```\n", encoding="utf-8")
            blocks = parse_markdown(path)
        self.assertEqual([block.kind for block in blocks], ["equation"])
        document = render_blocks_to_doc(blocks)
        self.assertIn("oMathPara", document._element.xml)


if __name__ == "__main__":
    unittest.main()

def test_chemical_formula_and_space_group_markup(tmp_path: Path) -> None:
    document = render_blocks_to_doc(
        [Block("paragraph", r"$\mathrm{H_2dabco^{2+}}$ adopts $Pa\bar{3}$.")]
    )
    paragraph = document.paragraphs[0]
    assert any(run.text == "2" and run.font.subscript for run in paragraph.runs)
    assert any(run.text == "2+" and run.font.superscript for run in paragraph.runs)
    assert any(run.text == "3̅" and not run.italic for run in paragraph.runs)

def test_default_table_uses_three_line_rules() -> None:
    document = render_blocks_to_doc(
        [Block("table", rows=(("A", "B"), ("1", "2")))]
    )
    table = document.tables[0]
    borders = table._tbl.tblPr.find("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tblBorders")
    assert borders is not None
    top = borders.find("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}top")
    bottom = borders.find("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}bottom")
    inside_h = borders.find("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}insideH")
    inside_v = borders.find("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}insideV")
    assert top.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}sz") == "10"
    assert bottom.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}sz") == "10"
    assert inside_h.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val") == "nil"
    assert inside_v.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val") == "nil"
    header_borders = table.rows[0].cells[0]._tc.tcPr.find(
        "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tcBorders"
    )
    header_bottom = header_borders.find(
        "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}bottom"
    )
    assert header_bottom.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}sz") == "6"

def test_chemical_bond_hyphens_use_en_dash() -> None:
    value = normalize_typography("N-H, C-N, K-Cl6, A-X12, HClO4-forming, ABX4")
    assert value == "N–H, C–N, K–Cl6, A–X12, HClO4-forming, ABX4"


def test_scientific_units_and_r_squared_use_true_scripts() -> None:
    document = render_blocks_to_doc(
        [Block("paragraph", r"$R^2$; $\mathrm{cm^3\,mol^{-1}\,s^{-1}}$; $C_2(10\,\mathrm{ps})$.")]
    )
    runs = document.paragraphs[0].runs
    assert any(run.text == "R" and run.italic for run in runs)
    assert any(run.text == "2" and run.font.superscript for run in runs)
    assert any(run.text == "3" and run.font.superscript for run in runs)
    assert sum(run.font.superscript is True and run.text == "–1" for run in runs) == 2
    assert any(run.text == "C" and run.italic for run in runs)
    assert any(run.text == "2" and run.font.subscript for run in runs)


def test_arrhenius_operator_and_upright_subscript() -> None:
    document = render_blocks_to_doc(
        [Block("paragraph", r"$\mathrm{ln}(k)$, $\mathrm{ln}(A)$, and $E_{\mathrm{a}}$.")]
    )
    runs = document.paragraphs[0].runs
    assert any(run.text.startswith("ln") and run.italic is not True for run in runs)
    assert any(run.text == "a" and run.font.subscript and run.italic is not True for run in runs)
    assert any(run.text == "E" and run.italic for run in runs)


def test_explicit_table_caption_block_is_parsed() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / "source.md"
        path.write_text(
            "Table: Example values.\n\n| A | B |\n|---|---|\n| 1 | 2 |\n",
            encoding="utf-8",
        )
        blocks = parse_markdown(path)
        assert [block.kind for block in blocks] == ["table_caption", "table"]
        assert blocks[0].text == "Example values."


def test_malformed_pipe_table_fails_with_source_location(tmp_path: Path) -> None:
    path = tmp_path / "malformed.md"
    path.write_text("| A | B |\n|-|-|\n| 1 | 2 |\n", encoding="utf-8")
    with pytest.raises(ValueError) as excinfo:
        parse_markdown(path)
    assert "Malformed Markdown table" in str(excinfo.value)



class InlineColorSpanTests(unittest.TestCase):
    def test_inline_color_span_preserves_nested_math_and_emphasis(self) -> None:
        document = render_blocks_to_doc([
            Block("paragraph", '<span style="color:#C0504D">**Response:** See $x_2$.</span> Plain.')
        ])
        paragraph = document.paragraphs[0]
        self.assertEqual(paragraph.text, "Response: See x2. Plain.")
        runs = [run for run in paragraph.runs if run.text]
        colored = [run for run in runs if str(run.font.color.rgb) == "C0504D"]
        self.assertEqual("".join(run.text for run in colored), "Response: See x2.")
        self.assertTrue(any(run.bold and "Response" in run.text for run in colored))
        self.assertTrue(any(run.font.subscript and run.text == "2" for run in colored))
        self.assertTrue(any("Plain." in run.text and str(run.font.color.rgb) == "000000" for run in runs))

    def test_invalid_color_span_is_not_silently_interpreted(self) -> None:
        document = render_blocks_to_doc([
            Block("paragraph", '<span style="color:#XYZ">Text</span>')
        ])
        self.assertIn('<span style=', document.paragraphs[0].text)


def test_identical_decimal_measurements_do_not_merge_across_rows() -> None:
    from docx import Document
    from docx.oxml.ns import qn
    from docforge.markdown.launcher import add_table

    document = Document()
    rows = (
        ("Material", "Measurement", "Other"),
        ("A", "0.0 / 0.0", "1"),
        ("A", "0.0 / 0.0", "2"),
    )
    add_table(document, rows)
    raw_rows = document.tables[0]._tbl.findall(qn("w:tr"))
    first = raw_rows[1].findall(qn("w:tc"))
    second = raw_rows[2].findall(qn("w:tc"))
    assert first[0].tcPr.find(qn("w:vMerge")) is not None
    assert second[0].tcPr.find(qn("w:vMerge")) is not None
    assert first[1].tcPr.find(qn("w:vMerge")) is None
    assert second[1].tcPr.find(qn("w:vMerge")) is None
    assert "0.0 / 0.0" in "".join(node.text or "" for node in second[1].iter(qn("w:t")))


def test_inline_natural_log_survives_word_rendering() -> None:
    from docforge.tex.tokenize import tokenize_tex

    spans = tokenize_tex(r"$\ln k$")
    assert "".join(span.text for span in spans) == "ln\u2009k"
    assert next(span for span in spans if "ln" in span.text).italic is False
    assert next(span for span in spans if "k" in span.text).italic is True
    document = render_blocks_to_doc([Block("paragraph", r"Observed $\ln k$ residual.")])
    assert document.paragraphs[0].text == "Observed ln\u2009k residual."


def test_inline_calligraphic_symbols_survive_word_rendering() -> None:
    from docforge.tex.tokenize import tokenize_tex

    spans = tokenize_tex(r"$\mathcal N_i$ and $\mathcal{C}$")
    assert "".join(span.text for span in spans) == "𝒩i and 𝒞"
    assert next(span for span in spans if span.text == "i").subscript is True
    document = render_blocks_to_doc([Block("paragraph", r"Set $\mathcal N_i$ and tensor $\mathcal C$.")])
    assert "𝒩i" in document.paragraphs[0].text
    assert "𝒞" in document.paragraphs[0].text
    assert all(run.font.name == "Cambria Math" for run in document.paragraphs[0].runs
               if "𝒩" in run.text or "𝒞" in run.text)
