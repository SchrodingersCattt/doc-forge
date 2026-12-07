"""Losslessness contracts for redline alignment performance work."""

from __future__ import annotations

from pathlib import Path

from docx import Document
from lxml import etree

from docforge.docxdiff import create_tracked_docx
from docforge.docxdiff.redline import (
    Block,
    W,
    _RatioTable,
    _align,
    _align_dp,
    _align_scored,
    _band_ratio_pairs,
    _common_affix_lengths,
    _pair_ratio,
    _pair_ratios_sequential,
)


def _paragraph_block(text: str, style: str = "") -> Block:
    paragraph = etree.fromstring(
        f'<w:p xmlns:w="{W}"><w:r><w:t>{text}</w:t></w:r></w:p>'
    )
    return Block(paragraph, "p", text, style, False)


def _write_paragraphs(path: Path, lines: list[str]) -> None:
    document = Document()
    document._body.clear_content()
    for line in lines:
        document.add_paragraph(line)
    document.save(path)


def test_set_seq2_grouped_ratios_match_fresh_sequence_matcher() -> None:
    pairs = [
        ("alpha beta gamma", "alpha beta delta"),
        ("alpha beta gamma", "unrelated text here"),
        ("short", "shirt"),
        ("Block 12: baseline measurement window", "Block 12: revised measurement window"),
        ("Block 12: baseline measurement window", "Inserted block before 12: note"),
    ]
    grouped = _pair_ratios_sequential(pairs)
    fresh = [_pair_ratio(pair) for pair in pairs]
    assert grouped == fresh


def test_banded_align_matches_full_matrix_on_shifted_edits() -> None:
    base = [
        _paragraph_block(f"Block {index}: baseline measurement window records intensity {index}")
        for index in range(40)
    ]
    current = [
        _paragraph_block("Title current"),
        _paragraph_block("Inserted block before 0: additional replicate"),
    ]
    for index in range(40):
        if index % 7 == 0:
            current.append(
                _paragraph_block(
                    f"Block {index}: revised measurement window records intensity {index}"
                )
            )
        elif index == 3:
            continue
        else:
            current.append(
                _paragraph_block(
                    f"Block {index}: baseline measurement window records intensity {index}"
                )
            )
    # Full-matrix reference uses an explicit unbanded DP over the same ratios.
    width = max(32, abs(len(base) - len(current))) + 32
    ratios = _RatioTable(None)
    ratios.fill(_band_ratio_pairs(base, current, max(len(base), len(current))), workers=1)
    full, _ = _align_dp(base, current, ratios, width=None)
    banded = _align(base, current, workers=1)
    assert banded == _align_scored(base, current, ratios)
    assert banded == full


def test_create_tracked_docx_workers_agree_on_summary_and_final_text(tmp_path: Path) -> None:
    base_lines = [f"Section {index}: shared calibration prose with value {index}." for index in range(60)]
    current_lines = list(base_lines)
    current_lines[0] = "Section 0: shared calibration prose with UPDATED value 0."
    current_lines.insert(10, "Inserted note before section 10.")
    del current_lines[25]
    current_lines[40] = "Section 40: shared calibration prose with UPDATED value 40."

    base = tmp_path / "base.docx"
    current = tmp_path / "current.docx"
    _write_paragraphs(base, base_lines)
    _write_paragraphs(current, current_lines)

    first = tmp_path / "tracked_default.docx"
    second = tmp_path / "tracked_one.docx"
    summary_default = create_tracked_docx(base, current, first, author="tester", overwrite=True, workers=None)
    summary_one = create_tracked_docx(base, current, second, author="tester", overwrite=True, workers=1)
    assert summary_default == summary_one
    assert summary_default["matched"] + summary_default["changed"] + summary_default["deleted"] == 60

    left = Document(first)
    right = Document(second)
    assert [paragraph.text for paragraph in left.paragraphs] == [
        paragraph.text for paragraph in right.paragraphs
    ]


def test_ratio_cache_round_trip_unchanged(tmp_path: Path) -> None:
    base_lines = [f"Entry {index} stays put." for index in range(25)]
    current_lines = list(base_lines)
    current_lines[5] = "Entry 5 was rewritten in place."
    current_lines.append("Trailing insertion.")
    base = tmp_path / "base.docx"
    current = tmp_path / "current.docx"
    _write_paragraphs(base, base_lines)
    _write_paragraphs(current, current_lines)
    cache = tmp_path / "ratios.json"
    plain = create_tracked_docx(base, current, tmp_path / "plain.docx", workers=1)
    cold = create_tracked_docx(
        base, current, tmp_path / "cold.docx", ratio_cache=cache, workers=1
    )
    warm = create_tracked_docx(
        base, current, tmp_path / "warm.docx", ratio_cache=cache, workers=1
    )
    assert plain == cold == warm
    assert cache.is_file()


def _bookmarked_block(text: str, bookmark: str) -> Block:
    paragraph = etree.Element(f"{{{W}}}p", nsmap={"w": W})
    marker = etree.SubElement(paragraph, f"{{{W}}}bookmarkStart")
    marker.set(f"{{{W}}}name", bookmark)
    run = etree.SubElement(paragraph, f"{{{W}}}r")
    etree.SubElement(run, f"{{{W}}}t").text = text
    return Block(paragraph, "p", text, "Bibliography", False)


def test_align_rejects_affix_match_for_conflicting_bookmarks() -> None:
    wording = "Doe et al. Paper A."
    base = [_bookmarked_block(wording, "ref_alpha"), _bookmarked_block(wording, "ref_gamma")]
    current = [_bookmarked_block(wording, "ref_beta"), _bookmarked_block(wording, "ref_delta")]
    assert _common_affix_lengths(base, current) == (0, 0)
    ratios = _RatioTable(None)
    full, _touched = _align_dp(base, current, ratios, width=None)
    scored = _align_scored(base, current, ratios)
    banded = _align(base, current, workers=1)
    assert banded == scored
    assert banded == full
    assert banded == [
        ("insert", None, 0),
        ("insert", None, 1),
        ("delete", 0, None),
        ("delete", 1, None),
    ]
