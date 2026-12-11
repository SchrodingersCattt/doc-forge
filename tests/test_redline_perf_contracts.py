"""Losslessness contracts for redline alignment performance work."""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

import pytest
from docx import Document
from lxml import etree

from docforge.docxdiff import create_tracked_docx, redline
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


def _block(
    text: str,
    *,
    bookmark: str | None = None,
    style: str = "",
    kind: str = "p",
    drawing: bool = False,
) -> Block:
    tag = "p" if kind == "p" else "tbl"
    element = etree.Element(f"{{{W}}}{tag}", nsmap={"w": W})
    if bookmark:
        marker = etree.SubElement(element, f"{{{W}}}bookmarkStart")
        marker.set(f"{{{W}}}name", bookmark)
    run = etree.SubElement(element, f"{{{W}}}r")
    etree.SubElement(run, f"{{{W}}}t").text = text
    return Block(element, kind, text, style if kind == "p" else "", drawing)


def _full_matrix(base: list[Block], current: list[Block]) -> list[tuple[str, int | None, int | None]]:
    ratios = _RatioTable(None)
    ratios.fill(_band_ratio_pairs(base, current, max(len(base), len(current), 1)), workers=1)
    return _align_scored(base, current, ratios)


def _spy_align_dp(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int, int | None, bool]]:
    calls: list[tuple[int, int, int | None, bool]] = []
    original = redline._align_dp

    def spy(base, current, ratios, **kwargs):
        result = original(base, current, ratios, **kwargs)
        calls.append((len(base), len(current), kwargs.get("width"), result[1]))
        return result

    monkeypatch.setattr(redline, "_align_dp", spy)
    return calls


def _narrow_band(monkeypatch: pytest.MonkeyPatch, minimum: int = 1, margin: int = 0) -> None:
    monkeypatch.setattr(redline, "_BAND_MIN_WIDTH", minimum)
    monkeypatch.setattr(redline, "_BAND_MARGIN", margin)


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


def test_affix_strip_skips_one_sided_stable_label() -> None:
    # Same text with the bookmark on one side scores 6.0, but the bookmark
    # pairs with a rewritten entry for 7.0, so the full matrix shifts.
    wording = "Smith J. A study of things. 2020."
    base = [_block(wording, bookmark="ref_smith")]
    current = [
        _block(wording),
        _block("Smith J. Revised title entirely. 2021.", bookmark="ref_smith"),
    ]
    assert _common_affix_lengths(base, current) == (0, 0)
    expected = [("insert", None, 0), ("match", 0, 1)]
    assert _full_matrix(base, current) == expected
    assert _align(base, current, workers=1) == expected


def test_affix_strip_skips_reference_content() -> None:
    # Bibliography prose scores at most 4.5 on the reference path, while the
    # same words in a body paragraph take the generic 6.0 path.
    wording = "A1. Smith J. A study of things. 2020."
    base = [_block(wording, style="Bibliography")]
    current = [_block(wording, style="Bibliography"), _block(wording, style="Body")]
    assert _common_affix_lengths(base, current) == (0, 0)
    expected = [("insert", None, 0), ("match", 0, 1)]
    assert _full_matrix(base, current) == expected
    assert _align(base, current, workers=1) == expected


def test_affix_strip_skips_duplicate_text() -> None:
    # A tie with an identical duplicate resolves towards the later match in
    # the full matrix, so a duplicated key is never forced at either end.
    wording = "Same paragraph text in both drafts."
    base = [_block(wording)]
    current = [_block(wording), _block(wording)]
    assert _common_affix_lengths(base, current) == (0, 0)
    assert _align(base, current, workers=1) == _full_matrix(base, current)
    base = [_block(wording), _block("Middle base."), _block("Tail text.")]
    current = [_block(wording), _block("Middle current."), _block(wording), _block("Tail text.")]
    assert _common_affix_lengths(base, current) == (0, 1)
    assert _align(base, current, workers=1) == _full_matrix(base, current)
    # A labelled duplicate cannot be stripped itself, but it still ties.
    base = [_block("Opening line."), _block(wording, style="Body")]
    current = [
        _block("Opening line."),
        _block(wording, style="Bibliography", bookmark="ref_a"),
        _block(wording, style="Body"),
    ]
    assert _common_affix_lengths(base, current) == (1, 0)
    assert _align(base, current, workers=1) == _full_matrix(base, current)


def test_affix_strip_keeps_unique_plain_pairs() -> None:
    base = [_block(f"Unique paragraph {index} stays.") for index in range(6)]
    current = list(base)
    current[3] = _block("Unique paragraph 3 was rewritten.")
    assert _common_affix_lengths(base, current) == (3, 2)
    assert _align(base, current, workers=1) == _full_matrix(base, current)


def _shifted_corpus() -> tuple[list[Block], list[Block]]:
    base = [
        _paragraph_block(f"Block {index}: baseline measurement window records intensity {index}")
        for index in range(40)
    ]
    current = [_paragraph_block("Inserted block before 0: additional replicate")]
    for index in range(40):
        if index == 3:
            continue
        if index % 7 == 0:
            current.append(
                _paragraph_block(f"Block {index}: revised measurement window records intensity {index}")
            )
        else:
            current.append(base[index])
        if index == 20:
            current.extend(_paragraph_block(f"Inserted note {extra} after block 20") for extra in range(4))
    return base, current


def _path_deviation(edits: list[tuple[str, int | None, int | None]], width: int) -> bool:
    """Whether a banded traceback visits a cell on the band edge."""
    i = j = 0
    touched = False
    for action, _left, _right in edits:
        if action in {"match", "delete"}:
            i += 1
        if action in {"match", "insert"}:
            j += 1
        if i and j and abs(i - j) >= width:
            touched = True
    return touched


def test_narrow_band_matches_full_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    base, current = _shifted_corpus()
    expected = _full_matrix(base, current)
    _narrow_band(monkeypatch, minimum=3, margin=2)
    calls = _spy_align_dp(monkeypatch)
    assert _align(base, current, workers=1) == expected
    assert calls, "the middle must go through the banded DP"
    rows, columns, width, _widen = calls[0]
    assert width is not None and width < max(rows, columns)


def test_band_edge_touch_widens_until_full_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    # Paragraphs never pair with tables, so everything aligns as gaps. The
    # banded traceback hugs the band edge, so ``_align`` widens up to the
    # full matrix.
    base = [_block(f"Alpha {index} kept wording here.") for index in range(9)]
    current = [_block(f"Table {index} other cells.", kind="tbl") for index in range(9)]
    expected = _full_matrix(base, current)
    _narrow_band(monkeypatch, minimum=1, margin=0)
    original = redline._align_dp
    seen: list[tuple[int | None, bool, bool]] = []

    def spy(b, c, ratios, **kwargs):
        result = original(b, c, ratios, **kwargs)
        width = kwargs.get("width")
        touched = width is not None and _path_deviation(result[0], width)
        seen.append((width, touched, result[1]))
        return result

    monkeypatch.setattr(redline, "_align_dp", spy)
    assert _align(base, current, workers=1) == expected
    widths = [width for width, _touched, _widen in seen]
    assert widths == sorted(widths) and len(widths) >= 3
    assert widths[0] == 1 and widths[-1] == 9
    assert seen[0][1] and seen[0][2], "first banded pass touches the edge and asks to widen"


def test_band_escape_bound_widens_without_edge_touch(monkeypatch: pytest.MonkeyPatch) -> None:
    # A fuzzy-moved run sits further from the diagonal than the band, and
    # weak diagonal matches keep the banded path away from the band edge.
    # Only the excursion bound can tell that a better path exists outside.
    sentences = [
        "copper lattice expands under heat",
        "the signal fades after ten cycles",
        "phase boundary shifts with doping",
        "energy model fits measured spectra",
        "sample purity limits the yield",
        "density rises near the transition",
    ]
    removed = [_block(sentence.split()[0] + " xq zv") for sentence in sentences]
    moved = [_block(sentence) for sentence in sentences]
    moved_edit = [_block(sentence + "s") for sentence in sentences]
    added = [_block(sentence.split()[-1] + " wq") for sentence in sentences]
    base = removed + moved
    current = moved_edit + added
    expected = _full_matrix(base, current)
    _narrow_band(monkeypatch, minimum=2, margin=0)
    original = redline._align_dp
    seen: list[tuple[int | None, bool, bool, list]] = []

    def spy(b, c, ratios, **kwargs):
        result = original(b, c, ratios, **kwargs)
        width = kwargs.get("width")
        touched = width is not None and _path_deviation(result[0], width)
        seen.append((width, touched, result[1], result[0]))
        return result

    monkeypatch.setattr(redline, "_align_dp", spy)
    assert _align(base, current, workers=1) == expected
    first_width, first_touched, first_widen, first_edits = seen[0]
    assert first_width == 2
    assert not first_touched
    assert first_widen
    assert redline._pair_in_place_rewrites(base, current, first_edits) != expected
    assert len(seen) >= 2


_VOCAB = (
    "alpha beta gamma delta lattice sample signal phase energy model "
    "Smith Doe study revised measured"
).split()


def _random_block(rng: random.Random, serial: int) -> Block:
    words = " ".join(rng.choice(_VOCAB) for _ in range(rng.randint(2, 6)))
    text = f"{words} {serial}." if rng.random() < 0.8 else f"{words}."
    style = rng.choice(["", "", "Body", "Bibliography"])
    if rng.random() < 0.2:
        text = rng.choice([f"[{rng.randint(1, 4)}] ", f"A{rng.randint(1, 4)}. "]) + text
    bookmark = f"ref_{rng.choice('abcd')}" if rng.random() < 0.2 else None
    if rng.random() < 0.08:
        return _block(text, bookmark=bookmark, kind="tbl")
    return _block(text, bookmark=bookmark, style=style, drawing=rng.random() < 0.05)


def _edited(rng: random.Random, block: Block) -> Block:
    words = block.text.split()
    words[rng.randrange(len(words))] = rng.choice(_VOCAB)
    return _block(" ".join(words), style=block.style, kind=block.kind, drawing=block.drawing)


def _relabelled(rng: random.Random, block: Block) -> Block:
    bookmark = rng.choice([None, "ref_a", "ref_b", "ref_e"])
    style = rng.choice([block.style, "Body", "Bibliography"])
    return _block(block.text, bookmark=bookmark, style=style, kind=block.kind, drawing=block.drawing)


def _random_pair(rng: random.Random) -> tuple[list[Block], list[Block]]:
    base: list[Block] = []
    for serial in range(rng.randint(3, 22)):
        if base and rng.random() < 0.15:
            base.append(rng.choice(base))
        else:
            base.append(_random_block(rng, serial))
    current: list[Block] = []
    for block in base:
        roll = rng.random()
        if roll < 0.1:
            continue
        if roll < 0.25:
            current.append(_edited(rng, block))
        elif roll < 0.35:
            current.append(_relabelled(rng, block))
        else:
            current.append(block)
        if rng.random() < 0.1:
            current.append(_random_block(rng, 100 + len(current)))
        if rng.random() < 0.05:
            current.append(block)
    if len(current) > 4 and rng.random() < 0.6:
        start = rng.randrange(len(current) - 2)
        size = rng.randint(2, min(7, len(current) - start))
        chunk = current[start : start + size]
        del current[start : start + size]
        if rng.random() < 0.5:
            chunk = [_edited(rng, block) for block in chunk]
        target = rng.choice([0, len(current), rng.randrange(len(current) + 1)])
        current[target:target] = chunk
    return base, current


@pytest.mark.parametrize("seed", range(16))
def test_random_align_matches_full_matrix(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(seed)
    cases = [_random_pair(rng) for _ in range(16)]
    for index, (base, current) in enumerate(cases):
        expected = _full_matrix(base, current)
        with monkeypatch.context() as patch:
            if index % 3:
                _narrow_band(patch, minimum=rng.randint(0, 3), margin=rng.randint(0, 2))
            assert _align(base, current, workers=1) == expected, (seed, index)


@pytest.mark.parametrize(
    "payload",
    ['{"k": "abc"}', '{"k": [1]}', '{"k": NaN}', '{"k": 2.5}', '{"k": 1e400}', "[1, 2]", "not json"],
)
def test_corrupt_ratio_cache_degrades_to_cold_start(tmp_path: Path, payload: str) -> None:
    cache = tmp_path / "ratios.json"
    cache.write_text(payload, encoding="utf-8")
    assert _RatioTable(cache)._disk_values == {}
    base = [_block(f"Entry {index} stays put in this draft.") for index in range(5)]
    current = list(base)
    current[2] = _block("Entry 2 was rewritten in this draft.")
    assert _align(base, current, cache_path=cache, workers=1) == _full_matrix(base, current)
    saved = json.loads(cache.read_text(encoding="utf-8"))
    assert saved and all(isinstance(value, float) and math.isfinite(value) for value in saved.values())
