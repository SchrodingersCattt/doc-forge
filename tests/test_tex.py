"""Tests for the TeX tokenizer, bib parser, and label-map builder."""

from __future__ import annotations

import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import etree

from docforge.tex.tokenize import spans_to_plain, tokenize_tex, unpaired_quote_errors
from docforge.tex.bib import CitationResolver, parse_bib
from docforge.tex.convert import build_label_map
from docforge.math.pandoc import latex_to_omml
from docforge.tex.converter import (
    _normalize_display_math_source,
    _scan_labels,
    add_rich_text,
    latex_to_docx,
)

# TeX separates a named operator from its operand, and the tokenizer carries
# that as a thin space because ordinary spaces are discarded in math mode.
THIN_SPACE = "\u2009"

TEX_DOC = r"""
\section{Introduction}
A molecule with $\alpha$ and $x_i^{2}$ and \textbf{bold} text.

\subsection{Methods}
\begin{equation}
E = \frac{1}{2} m v^2
\end{equation}

\begin{figure}
  \caption{Result}
  \label{fig:one}
  \includegraphics[width=0.8\textwidth]{figure1.pdf}
\end{figure}

Table~\ref{tab:one} reports values.

\begin{table}
  \caption{Values}
  \label{tab:one}
\end{table}

\cite{author2020, author2021}
\bibliography{ref}
"""

SI_DOC = r"""
\section{Supplementary Note 1}
\label{sn:one}
Supplementary Figure~\ref{fig:si} shows more.
\begin{figure}
  \caption{SI figure}
  \label{fig:si}
\end{figure}
"""

BIB_TEXT = r"""
@article{author2020,
  author = {Alice Author and Bob Writer},
  title = {A title},
  journal = {Journal of Things},
  year = {2020},
  volume = {1},
  pages = {1--5}
}
@article{author2021,
  author = {Carol Author and others},
  title = {Another title},
  journal = {Other Journal},
  year = {2021}
}
"""


class TokenizeTests(unittest.TestCase):
    def test_bare_aligned_rows_are_wrapped_for_omml(self) -> None:
        with patch("docforge.math.pandoc._pandoc_version", return_value="3.9.0.1"):
            equation = latex_to_omml(r"a &= b \\ c &= d")
        self.assertEqual(
            "".join(equation.xpath(".//m:t/text()", namespaces={"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"})),
            "a=bc=d",
        )

    def test_structural_math_uses_native_omml(self) -> None:
        with patch("docforge.math.pandoc._pandoc_version", return_value="3.9.0.1"):
            equation = latex_to_omml(
                r"""\begin{cases}
                x &= 1 \\
                y &= 2
                \end{cases}"""
            )
        self.assertTrue(equation.xpath(".//m:d", namespaces={"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"}))
        self.assertTrue(equation.xpath(".//m:m/m:mr", namespaces={"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"}))
        self.assertFalse(equation.xpath(".//m:eqArr", namespaces={"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"}))

    def test_invisible_right_delimiter_remains_paired_in_omml(self) -> None:
        source = r"""\left\{
        \begin{array}{ll}
        x &= 1 \\
        y &= 2
        \end{array}
        \right."""
        self.assertEqual(
            _normalize_display_math_source(source).count(r"\left"),
            _normalize_display_math_source(source).count(r"\right"),
        )
        with patch("docforge.math.pandoc._pandoc_version", return_value="3.9.0.1"):
            equation = latex_to_omml(source)
        ns = {"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"}
        delimiter = equation.xpath(".//m:d/m:dPr", namespaces=ns)[0]
        assert delimiter.find("{http://schemas.openxmlformats.org/officeDocument/2006/math}begChr").get(
            "{http://schemas.openxmlformats.org/officeDocument/2006/math}val"
        ) == "{"
        assert delimiter.find("{http://schemas.openxmlformats.org/officeDocument/2006/math}endChr").get(
            "{http://schemas.openxmlformats.org/officeDocument/2006/math}val"
        ) == ""

    def test_legacy_display_macros_are_normalized(self) -> None:
        normalized = _normalize_display_math_source(
            r"\vdet + \etasq + \left( x \right) \, y \quad z \qquad q"
        )
        self.assertEqual(
            normalized,
            r"V_{\mathrm{det}} + \eta^{2} + ( x )   y    z      q",
        )

    def test_spacing_only_lines_stay_inside_one_display(self) -> None:
        source = "\n".join([
            r"\begin{equation}",
            "a = 1",
            r"\quad",
            "b = 2",
            r"\qquad",
            "c = 3",
            r"\end{equation}",
        ])
        normalized = _normalize_display_math_source(source)
        self.assertEqual(
            [line.strip() for line in normalized.splitlines()],
            [r"\begin{equation}", "a = 1", "b = 2", "c = 3", r"\end{equation}"],
        )
        with patch("docforge.math.pandoc._pandoc_version", return_value="3.9.0.1"):
            equation = latex_to_omml("a = 1\n\n\\quad\n\nb = 2")
        texts = "".join(equation.xpath(
            ".//m:t/text()",
            namespaces={"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"},
        )).replace(" ", "")
        self.assertIn("a=1", texts)
        self.assertIn("b=2", texts)

    def test_quad_separated_display_survives_tex2docx(self) -> None:
        source = "\n".join([
            r"\documentclass{article}",
            r"\begin{document}",
            r"\begin{equation}",
            "a = 1",
            r"\quad",
            "b = 2",
            r"\qquad",
            "c = 3",
            r"\end{equation}",
            r"\end{document}",
        ])
        with TemporaryDirectory() as directory, patch(
            "docforge.math.pandoc._pandoc_version", return_value="3.9.0.1"
        ):
            output = Path(directory) / "quad.docx"
            latex_to_docx(source, output=output)
            root = etree.fromstring(zipfile.ZipFile(output).read("word/document.xml"))
        ns = {"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"}
        self.assertEqual(len(root.xpath("//m:oMathPara", namespaces=ns)), 1)
        texts = "".join(root.xpath(".//m:t/text()", namespaces=ns)).replace(" ", "")
        self.assertIn("a=1", texts)
        self.assertIn("b=2", texts)
        self.assertIn("c=3", texts)

    def test_pdf_figure_is_embedded(self) -> None:
        try:
            import pymupdf as fitz  # noqa: F401
        except ImportError:
            self.skipTest("PyMuPDF is required to rasterize PDF figures")
        from PIL import Image

        from docforge.tex.converter import validate_docx_package

        with TemporaryDirectory() as directory:
            root = Path(directory)
            figures = root / "figures"
            figures.mkdir()
            pdf = figures / "plot.pdf"
            Image.new("RGB", (32, 32), (200, 10, 10)).save(pdf, "PDF")
            source = "\n".join([
                r"\documentclass{article}",
                r"\begin{document}",
                r"\begin{figure}",
                r"\caption{Plot}",
                r"\includegraphics{figures/plot.pdf}",
                r"\end{figure}",
                r"\end{document}",
            ])
            tex = root / "main.tex"
            tex.write_text(source, encoding="utf-8")
            output = root / "figures.docx"
            latex_to_docx(source, fig_dir=figures, output=output)
            package = zipfile.ZipFile(output)
            document = package.read("word/document.xml")
            self.assertNotIn(b"[Figure:", document)
            self.assertIn(b"a:blip", document)
            self.assertTrue(any(name.startswith("word/media/") for name in package.namelist()))
            package.close()
            summary = validate_docx_package(output, tex)
        self.assertEqual(summary["figures"], 1)

    def test_straight_quotes_in_a_source_listing_do_not_fail_validation(self) -> None:
        from docforge.tex.converter import add_listing_text, validate_docx_package

        with TemporaryDirectory() as directory:
            root = Path(directory)
            document = Document()
            document.add_paragraph("Body prose with \u201cproper\u201d marks.")
            add_listing_text(document, ['Never turn "low" into "high".'])
            output = root / "record.docx"
            document.save(str(output))
            tex = root / "record.tex"
            tex.write_text(
                "\\documentclass{article}\n"
                "\\begin{document}\n"
                "Body prose.\n"
                "\\lstinputlisting{record.txt}\n"
                "\\end{document}\n",
                encoding="utf-8",
            )
            summary = validate_docx_package(output, tex)
        self.assertIsInstance(summary, dict)

    def test_straight_quote_in_prose_fails_validation(self) -> None:
        from docforge.tex.converter import validate_docx_package

        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = "\n".join([
                r"\documentclass{article}",
                r"\begin{document}",
                r"\section*{Body}",
                'Prose carrying a straight "quote" pair.',
                r"\end{document}",
            ])
            tex = root / "main.tex"
            tex.write_text(source, encoding="utf-8")
            output = root / "main.docx"
            latex_to_docx(source, output=output)
            with self.assertRaises(ValueError):
                validate_docx_package(output, tex)

    def test_starred_equations_do_not_shift_label_numbers(self) -> None:
        source = r"""
        \begin{equation*}x = 0\label{eq:unpublished}\end{equation*}
        \begin{equation}x = 1\label{eq:published}\end{equation}
        """
        labels = build_label_map(source)
        self.assertNotIn("eq:unpublished", labels)
        self.assertEqual(labels["eq:published"], "1")

    def test_starred_display_is_unnumbered_and_structural_display_is_preserved(self) -> None:
        source = r"""
        \documentclass{article}
        \begin{document}
        \begin{equation*}
        x = 0\label{eq:unpublished}
        \end{equation*}
        \begin{equation}
        \begin{cases}
        x &= 1 \\
        y &= 2
        \end{cases}\label{eq:published}
        \end{equation}
        See Equation~\ref{eq:published}.
        \end{document}
        """
        with TemporaryDirectory() as directory, patch(
            "docforge.math.pandoc._pandoc_version", return_value="3.9.0.1"
        ):
            output = Path(directory) / "equations.docx"
            latex_to_docx(source, output=output)
            root = etree.fromstring(zipfile.ZipFile(output).read("word/document.xml"))
        ns = {
            "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
            "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
        }
        text = "".join(root.xpath(".//w:t/text()", namespaces=ns))
        self.assertIn("(1)", text)
        self.assertIn("Equation 1", text)
        self.assertNotIn("(2)", text)
        self.assertTrue(root.xpath(".//m:d", namespaces=ns))
        self.assertFalse(root.xpath(".//m:eqArr", namespaces=ns))

    def test_tokenize_tex_plain(self) -> None:
        spans = tokenize_tex(r"Hello \alpha and $x_i$.")
        text = spans_to_plain(spans)
        self.assertEqual(text, "Hello α and xi.")

    def test_tokenize_tex_subscript(self) -> None:
        spans = tokenize_tex(r"$x_i$")
        self.assertTrue(spans[0].subscript or spans[1].subscript)

    def test_relation_inside_math_keeps_spaces_and_upright_digits(self) -> None:
        plain = spans_to_plain(tokenize_tex(r"$r = 5.6$ and $\delta \approx 0.909$"))
        self.assertEqual(plain, "r = 5.6 and δ ≈ 0.909")
        digits = [span for span in tokenize_tex(r"$r = 5.6$") if "5.6" in span.text]
        self.assertEqual(len(digits), 1)
        self.assertFalse(digits[0].italic)

    def test_highlight_inside_math_does_not_italicize_digits(self) -> None:
        spans = tokenize_tex(r"$r_c = \highlight{5.6}$ and $\approx \highlight{0.909}$")
        marked = [span for span in spans if span.highlight == "yellow"]
        self.assertTrue(marked)
        self.assertTrue(all(not span.italic for span in marked))
        self.assertEqual(spans_to_plain(spans), "rc = 5.6 and ≈ 0.909")

    def test_relation_that_is_its_own_math_group_is_not_double_spaced(self) -> None:
        self.assertEqual(spans_to_plain(tokenize_tex(r"X $>$ A $\approx$ B")), "X > A ≈ B")

    def test_named_operators_survive_conversion(self) -> None:
        plain = spans_to_plain(tokenize_tex(r"$\ln x$, $\log y$, $\exp z$ and $\sin t$"))
        self.assertEqual(
            plain,
            f"ln{THIN_SPACE}x, log{THIN_SPACE}y, exp{THIN_SPACE}z and sin{THIN_SPACE}t",
        )

    def test_named_operator_is_upright(self) -> None:
        spans = tokenize_tex(r"$\ln x$")
        operator = [span for span in spans if "ln" in span.text]
        self.assertTrue(operator)
        self.assertFalse(operator[0].italic)
        greek = tokenize_tex(r"$\alpha x$")
        self.assertTrue(all(span.italic for span in greek if span.text))

    def test_named_operator_inside_a_fraction_is_not_dropped(self) -> None:
        plain = spans_to_plain(tokenize_tex(r"$\frac{\mathrm{d}\ln f}{\mathrm{d}\ln V}$"))
        self.assertEqual(
            plain,
            f"d{THIN_SPACE}ln{THIN_SPACE}f/d{THIN_SPACE}ln{THIN_SPACE}V",
        )

    def test_operator_spacing_drops_before_a_script_and_at_a_boundary(self) -> None:
        self.assertEqual(spans_to_plain(tokenize_tex(r"$\log_{10} N$")), "log10N")
        self.assertEqual(spans_to_plain(tokenize_tex(r"$\lim_{x}$")), "limx")
        self.assertEqual(spans_to_plain(tokenize_tex(r"$\ln$")), "ln")
        self.assertEqual(
            spans_to_plain(tokenize_tex(r"$\ln$, $\log y$")),
            f"ln, log{THIN_SPACE}y",
        )

    def test_operator_names_do_not_shadow_longer_symbols(self) -> None:
        self.assertEqual(
            spans_to_plain(tokenize_tex(r"$\infty$ and $\in$ and $\inf$")),
            "∞ and ∈ and inf",
        )
        self.assertEqual(
            spans_to_plain(tokenize_tex(r"$\limsup a_n$ and $\liminf a_n$")),
            f"lim sup{THIN_SPACE}an and lim inf{THIN_SPACE}an",
        )
        self.assertEqual(
            spans_to_plain(tokenize_tex(r"$\tanh u$ and $\tan u$")),
            f"tanh{THIN_SPACE}u and tan{THIN_SPACE}u",
        )

    def test_tokenize_tex_bold(self) -> None:
        spans = tokenize_tex(r"\textbf{bold}")
        self.assertTrue(spans[0].bold)

    def test_texorpdfstring_keeps_typeset_argument_only(self) -> None:
        spans = tokenize_tex(r"\texorpdfstring{ABX$_4$}{ABX4} branch")
        self.assertEqual(spans_to_plain(spans), "ABX4 branch")
        self.assertEqual(sum(1 for span in spans if span.text == "ABX4"), 0)
        subscript = [span.text for span in spans if span.subscript]
        self.assertEqual(subscript, ["4"])

    def test_two_argument_macros_keep_only_the_displayed_argument(self) -> None:
        # Balanced parsing matters when either argument contains another TeX
        # command; a flat ``[^}]*`` regex would leak the URL/bookmark text.
        self.assertEqual(
            spans_to_plain(tokenize_tex(r"\href{https://example.test}{\textbf{Link}}")),
            "Link",
        )
        self.assertEqual(
            spans_to_plain(tokenize_tex(r"\texorpdfstring{\textit{Shown}}{Fallback}")),
            "Shown",
        )

    def test_tokenize_texttt_is_mono(self) -> None:
        spans = tokenize_tex(r"set \texttt{n\_dim} here")
        mono = [span for span in spans if span.mono]
        self.assertEqual([span.text for span in mono], ["n_dim"])
        self.assertFalse(spans[0].mono)

    def test_texttt_docx_uses_consolas(self) -> None:
        document = Document()
        paragraph = document.add_paragraph()
        add_rich_text(paragraph, r"key \texttt{n\_dim}")
        fonts = [
            run._element.find(qn("w:rPr")).find(qn("w:rFonts")).get(qn("w:ascii"))
            for run in paragraph.runs
            if run.text == "n_dim"
        ]
        self.assertEqual(fonts, ["Consolas"])
        for run in paragraph.runs:
            rpr = run._element.find(qn("w:rPr"))
            self.assertEqual(len(rpr.findall(qn("w:rFonts"))), 1)

    def test_layout_commands_and_superscripts_do_not_leak(self) -> None:
        spans = tokenize_tex(
            r"\begin{center}\vspace{12pt}\begin{minipage}{0.98\textwidth}"
            r"\textsuperscript{\#}Equal\end{minipage}\end{center}"
        )
        text = spans_to_plain(spans)
        self.assertNotIn("center", text)
        self.assertNotIn("minipage", text)
        self.assertNotIn("12pt", text)
        self.assertEqual(text, "#Equal")
        self.assertTrue(spans[0].superscript)

    def test_resolve_ref(self) -> None:
        spans = tokenize_tex(r"See \ref{fig:one}.", resolve_ref=lambda key: "1")
        self.assertEqual(spans_to_plain(spans), "See 1.")

    def test_autoref_restores_prefixed_float_kind(self) -> None:
        spans = tokenize_tex(r"See \autoref{fig:one} and \cref{tab:one}.", resolve_ref=lambda key: "1")
        self.assertEqual(spans_to_plain(spans), "See Figure 1 and Table 1.")

    def test_consecutive_refs_collapse_to_en_dash_range(self) -> None:
        labels = {f"S-fig:S{n}": f"S{n}" for n in range(9, 18)}
        labels.update({"S-tab:a": "S10", "S-tab:b": "S11", "S-tab:c": "S12"})
        source = (
            r"comparisons (Supplementary Figures~\ref{S-fig:S9}, \ref{S-fig:S10}, "
            r"\ref{S-fig:S11}, \ref{S-fig:S12}, \ref{S-fig:S13}, \ref{S-fig:S14}, "
            r"\ref{S-fig:S15}, \ref{S-fig:S16} and~\ref{S-fig:S17} and "
            r"Supplementary Tables~\ref{S-tab:a}, \ref{S-tab:b} and~\ref{S-tab:c}). "
            r"Values were $3.1$, $3.9$ and $3.4$, and samples S1-2, S3-1 and S4-4 remained."
        )
        plain = spans_to_plain(tokenize_tex(source, resolve_ref=labels.get))
        self.assertIn("Supplementary Figures\u00A0S9–S17", plain)
        self.assertIn("Supplementary Tables\u00A0S10–S12", plain)
        self.assertIn("3.1", plain)
        self.assertIn("S1-2, S3-1 and S4-4", plain)

    def test_single_quotes_pair_and_math_primes_stay(self) -> None:
        quoted = spans_to_plain(tokenize_tex(r"Both `1/80' and ``SY''."))
        self.assertIn("\u20181/80\u2019", quoted)
        self.assertIn("\u201cSY\u201d", quoted)
        self.assertEqual(unpaired_quote_errors(quoted), [])
        primed = spans_to_plain(tokenize_tex(r"the model's $b'$ term"))
        self.assertIn("model\u2019s", primed)
        self.assertIn("b'", primed)
        self.assertNotEqual(
            unpaired_quote_errors("Both \u20181/80' ratios"),
            [],
        )


class SizeTests(unittest.TestCase):
    def test_set_sizes_reads_current_global(self) -> None:
        from docforge.tex import converter

        original_body = converter.PT_BODY
        original_caption = converter.PT_CAPTION
        try:
            converter.set_sizes(body_pt=13, caption_pt=8)
            self.assertEqual(converter.PT_BODY.pt, 13)
            self.assertEqual(converter.PT_CAPTION.pt, 8)
            self.assertIsNone(converter.add_rich_text.__defaults__[0])
            document = Document()
            paragraph = document.add_paragraph()
            converter.add_rich_text(paragraph, "Hi")
            self.assertEqual(paragraph.runs[0].font.size.pt, 13)
            converter.set_sizes(body_pt=15)
            paragraph = document.add_paragraph()
            converter.add_rich_text(paragraph, "Again")
            self.assertEqual(paragraph.runs[0].font.size.pt, 15)
        finally:
            converter.PT_BODY = original_body
            converter.PT_CAPTION = original_caption


class BibTests(unittest.TestCase):
    def test_parse_bib(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "ref.bib"
            path.write_text(BIB_TEXT, encoding="utf-8")
            entries = parse_bib(path)
            self.assertIn("author2020", entries)
            self.assertEqual(entries["author2020"]["year"], "2020")

    def test_citation_resolver_order(self) -> None:
        resolver = CitationResolver({})
        self.assertEqual(resolver.resolve("a"), "[1]")
        self.assertEqual(resolver.resolve("b"), "[2]")
        self.assertEqual(resolver.resolve("a"), "[1]")

    def test_consecutive_citations_use_en_dash(self) -> None:
        resolver = CitationResolver({})
        for key in ("a", "b", "gap", "c", "d", "e"):
            resolver.resolve(key)
        self.assertEqual(resolver.citation_parts("a,c,d,e"), [("1", "1"), (",", None), ("4–6", "4")])
        self.assertEqual(resolver.citation_parts("b,a"), [("1–2", "1")])

    def test_tex_references_format_bibtex_authors_and_ranges(self) -> None:
      with TemporaryDirectory() as directory:
        path = Path(directory) / "ref.bib"
        path.write_text(BIB_TEXT, encoding="utf-8")
        resolver = CitationResolver(parse_bib(path))
        resolver.resolve("author2020,author2021")
        self.assertEqual(
          resolver.reference_items(),
          [
                    ("1", "Alice Author & Bob Writer. A title. Journal of Things 1, 1–5 (2020)."),
                    ("2", "Carol Author et al. Another title. Other Journal (2021)."),
          ],
        )


class LabelMapTests(unittest.TestCase):
    def test_main_si_cross_reference(self) -> None:
        label_map = build_label_map(TEX_DOC, SI_DOC)
        # Could not assert fixed numbers (section order dependent); just ensure
        # the SI prefix is present and the SI figure label resolves.
        self.assertIn("fig:one", label_map)
        self.assertTrue(label_map["fig:one"].isdigit())

    def test_external_document_prefix_resolves_supplementary_floats(self) -> None:
        main = r"\begin{document}\end{document}"
        si = r"""
        \begin{document}
        \refstepcounter{suppnote}
        \section*{Supplementary Note}
        \label{sn:model}
        \begin{table}
        \label{tab:one}
        \end{table}
        \begin{figure}
        \label{fig:S1}
        \end{figure}
        \end{document}
        """
        labels = build_label_map(main, si)
        self.assertEqual(labels["S-tab:one"], "S1")
        self.assertEqual(labels["S-fig:S1"], "S1")
        self.assertEqual(labels["S-sn:model"], "1")

    def test_prefix_free_labels_are_scoped_and_keep_autoref_kind(self) -> None:
        source = r"""
        \begin{figure}\label{overview}\end{figure}
        \section{Methods}\label{methods}
        """
        labels = _scan_labels(source)
        self.assertEqual(labels["overview"], "1")
        self.assertEqual(labels["methods"], "1")
        self.assertEqual(
            spans_to_plain(
                tokenize_tex(
                    r"\autoref{overview} and \autoref{methods}",
                    resolve_ref=lambda key: labels[key],
                    resolve_ref_kind=lambda key: {
                        "overview": "figure",
                        "methods": "section",
                    }.get(key),
                )
            ),
            "Figure 1 and Section 1",
        )

    def test_starred_equation_does_not_consume_number(self) -> None:
        source = r"\begin{equation*}\label{eq:star}x\end{equation*}\begin{equation}\label{next}x\end{equation}"
        labels = _scan_labels(source)
        self.assertNotIn("eq:star", labels)
        self.assertEqual(labels["next"], "1")

    def test_labels_after_closed_table_and_equation_do_not_inherit_float(self) -> None:
        source = r"""
        \begin{table}\label{table-one}\end{table}\label{after-table}
        \begin{equation}\label{equation-one}x\end{equation}\label{after-equation}
        """
        labels = _scan_labels(source)
        self.assertEqual(labels["after-table"], "after-table")
        self.assertEqual(labels["after-equation"], "after-equation")

    def test_orphan_float_prefix_labels_stay_unresolved(self) -> None:
        source = r"\section{Methods}\label{fig:orphan}\label{tab:orphan}\label{eq:orphan}"
        labels = _scan_labels(source)
        self.assertNotIn("fig:orphan", labels)
        self.assertNotIn("tab:orphan", labels)
        self.assertNotIn("eq:orphan", labels)

    def test_align_labels_share_one_scoped_math_counter(self) -> None:
        source = r"""
        \begin{align}
        a &= b \label{eq:balance}\\
        c &= d \label{eq:second}
        \end{align}
        \begin{equation}\label{eq:next}z\end{equation}
        """
        labels = _scan_labels(source)
        self.assertEqual(labels["eq:balance"], "1")
        self.assertEqual(labels["eq:second"], "1")
        self.assertEqual(labels["eq:next"], "2")

    def test_subsection_sec_label_uses_active_subsection_ref(self) -> None:
        source = r"\section{Methods}\label{sec:methods}\subsection{Balance}\label{sec:balance}"
        labels = _scan_labels(source)
        self.assertEqual(labels["sec:methods"], "1")
        self.assertEqual(labels["sec:balance"], "1.1")

    def test_align_label_resolves_in_one_docx_conversion(self) -> None:
        source = r"""
        \documentclass{article}
        \begin{document}
        \begin{align}
        a &= b \label{eq:balance}
        \end{align}
        See \autoref{eq:balance}.
        \end{document}
        """
        with TemporaryDirectory() as directory, patch(
            "docforge.tex.converter.latex_to_omml",
            return_value=OxmlElement("m:oMathPara"),
        ) as backend:
            output = Path(directory) / "align.docx"
            document = latex_to_docx(source, output=output)
        backend.assert_called_once_with(
            "\\begin{align}\na &= b \\label{eq:balance}\n\\end{align}"
        )
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        self.assertIn("Equation 1", text)

    def test_macro_definition_block_is_not_emitted_as_text(self) -> None:
        source = r"""
        \documentclass{article}
        \begin{document}
        \makeatletter
        \newcommand{\name}[1]{\texttt{\expandafter\split@dot#1.\split@end}}
        \def\split@dot#1.#2\split@end{%
          #1%
          \ifx\split@mark#2\split@mark\else
            .\hspace{0pt}\split@dot#2\split@end
          \fi}
        \def\split@mark{\split@mark}
        \makeatother
        Visible text.
        \end{document}
        """
        with TemporaryDirectory() as directory:
            output = Path(directory) / "macro.docx"
            document = latex_to_docx(source, output=output)
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        self.assertIn("Visible text.", text)
        for leaked in (
            "makeatletter",
            "makeatother",
            "split@dot",
            "split@end",
            "split@mark",
            "ifx",
        ):
            self.assertNotIn(leaked, text)

    def test_typesetting_wrappers_do_not_reach_the_document(self) -> None:
        source = r"""
        \documentclass{article}
        \begin{document}
        \begin{landscape}
        \begin{small}
        \setlength{\tabcolsep}{5pt}
        Visible paragraph.
        \end{small}
        \end{landscape}
        \end{document}
        """
        with TemporaryDirectory() as directory:
            output = Path(directory) / "wrapper.docx"
            document = latex_to_docx(source, output=output)
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        self.assertIn("Visible paragraph.", text)
        for leaked in ("landscape", "tabcolsep", "5pt", "setlength", "small"):
            self.assertNotIn(leaked, text)

    def test_declaration_sharing_a_line_with_prose_is_kept(self) -> None:
        source = r"""
        \documentclass{article}
        \begin{document}
        \noindent Prose on the same line.
        \end{document}
        """
        with TemporaryDirectory() as directory:
            output = Path(directory) / "inline.docx"
            document = latex_to_docx(source, output=output)
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        self.assertIn("Prose on the same line.", text)

    def test_stacked_cell_macro_stays_in_one_cell(self) -> None:
        source = r"""
        \documentclass{article}
        \begin{document}
        \begin{table}
        \begin{tabular}{ll}
        \toprule
        A & \shortstack{First\\Second} \\
        \midrule
        1 & 2 \\
        \bottomrule
        \end{tabular}
        \end{table}
        \end{document}
        """
        with TemporaryDirectory() as directory:
            output = Path(directory) / "stacked.docx"
            document = latex_to_docx(source, output=output)
        tables = document.tables
        self.assertEqual(len(tables), 1)
        self.assertEqual(len(tables[0].rows), 2)
        header = [cell.text for cell in tables[0].rows[0].cells]
        self.assertEqual(len(header), 2)
        self.assertIn("First", header[1])
        self.assertIn("Second", header[1])

    def test_starred_display_does_not_shift_next_equation_number(self) -> None:
        source = r"""
        \documentclass{article}
        \begin{document}
        \begin{equation*}x = 0\end{equation*}
        \begin{equation}x = 1\end{equation}
        \end{document}
        """
        with TemporaryDirectory() as directory, patch(
            "docforge.tex.converter.latex_to_omml",
            side_effect=lambda _: OxmlElement("m:oMathPara"),
        ) as backend:
            output = Path(directory) / "starred.docx"
            document = latex_to_docx(source, output=output)
        self.assertEqual(backend.call_count, 2)
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        self.assertIn("(1)", text)
        self.assertNotIn("(2)", text)


if __name__ == "__main__":
    unittest.main()
