"""Differential test: ``_align`` against a frozen copy of the pre-banding aligner.

``_frozen_score`` and ``_frozen_align`` reproduce the scoring function and the
full-matrix Needleman–Wunsch aligner that shipped before banded alignment
(full ratio fill, ``max`` over ``(match, delete, insert)`` with first-wins
ties). They only reuse helpers that banding did not change, so this checks the
banded aligner against historical behaviour rather than against its own
full-matrix mode.
"""

from __future__ import annotations

import random

import pytest
from lxml import etree

from docforge.docxdiff import redline
from docforge.docxdiff.redline import (
    REFERENCE_MATCH_RATIO,
    Block,
    W,
    _align,
    _float_label,
    _pair_in_place_rewrites,
    _pair_ratio,
    _ratio_cutoff,
    _reference_content,
    _semantic_text,
    _stable_block_label,
)


def _frozen_score(left: Block, right: Block, ratio_of) -> float:
    if left.kind != right.kind:
        return -10.0
    if left.drawing != right.drawing:
        return -8.0
    a, b = _semantic_text(left.text), _semantic_text(right.text)
    label_a, label_b = _float_label(a), _float_label(b)
    if label_a and label_b and label_a != label_b:
        return -8.0
    stable_a, stable_b = _stable_block_label(left), _stable_block_label(right)
    if stable_a and stable_b:
        return -8.0 if stable_a != stable_b else 7.0
    reference_a, reference_b = _reference_content(left), _reference_content(right)
    if reference_a and reference_b:
        reference_ratio = _pair_ratio((reference_a, reference_b))
        if reference_ratio >= REFERENCE_MATCH_RATIO:
            return 5.0 * reference_ratio - 1.0 + (0.5 if left.style == right.style else 0.0)
        return -8.0
    if left.kind != "p":
        if a == b:
            return 5.0
        return 2.0 if left.kind == "tbl" else -2.0
    if not a and not b:
        return 4.0 if left.drawing == right.drawing and left.drawing else 0.5
    if not a or not b:
        return -2.0
    if a == b:
        return 6.0
    ratio = ratio_of(a, b)
    cutoff = _ratio_cutoff(left, right)
    assert cutoff is not None
    return -8.0 if ratio < cutoff else 5.0 * ratio - 1.5 + (0.5 if left.style == right.style else 0.0)


def _frozen_align(base: list[Block], current: list[Block]) -> list[tuple[str, int | None, int | None]]:
    cache: dict[tuple[str, str], float] = {}

    def ratio_of(a: str, b: str) -> float:
        if (a, b) not in cache:
            cache[(a, b)] = _pair_ratio((a, b))
        return cache[(a, b)]

    n, m, gap = len(base), len(current), -1.35
    scores = [[0.0] * (m + 1) for _ in range(n + 1)]
    steps: list[list[str | None]] = [[None] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        scores[i][0], steps[i][0] = scores[i - 1][0] + gap, "delete"
    for j in range(1, m + 1):
        scores[0][j], steps[0][j] = scores[0][j - 1] + gap, "insert"
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            scores[i][j], steps[i][j] = max(
                (scores[i - 1][j - 1] + _frozen_score(base[i - 1], current[j - 1], ratio_of), "match"),
                (scores[i - 1][j] + gap, "delete"),
                (scores[i][j - 1] + gap, "insert"),
                key=lambda item: item[0],
            )
    edits: list[tuple[str, int | None, int | None]] = []
    i, j = n, m
    while i or j:
        action = steps[i][j]
        if action == "match":
            edits.append((action, i - 1, j - 1))
            i, j = i - 1, j - 1
        elif action == "delete":
            edits.append((action, i - 1, None))
            i -= 1
        else:
            edits.append(("insert", None, j - 1))
            j -= 1
    return _pair_in_place_rewrites(base, current, list(reversed(edits)))


_WORDS = (
    "lattice sample signal phase energy model spectrum density boundary doping "
    "transition purity yield cycle measured revised baseline window intensity "
    "calibration crystal thermal pressure refinement residual peak shift"
).split()


def _block(text: str, *, style: str = "", bookmark: str | None = None, kind: str = "p", drawing: bool = False) -> Block:
    element = etree.Element(f"{{{W}}}{'tbl' if kind == 'tbl' else 'p'}", nsmap={"w": W})
    if bookmark:
        etree.SubElement(element, f"{{{W}}}bookmarkStart").set(f"{{{W}}}name", bookmark)
    etree.SubElement(etree.SubElement(element, f"{{{W}}}r"), f"{{{W}}}t").text = text
    return Block(element, kind, text, style if kind == "p" else "", drawing)


def _sentence(rng: random.Random) -> str:
    # Long enough to cross the 80-character cutoff switch, short enough that
    # character-level ratios stay cheap.
    count = rng.randint(3, 8) if rng.random() < 0.5 else rng.randint(11, 16)
    return " ".join(rng.choice(_WORDS) for _ in range(count)).capitalize() + "."


def _edit(rng: random.Random, text: str) -> str:
    words = text.split(" ")
    words[rng.randrange(len(words))] = rng.choice(_WORDS)
    return " ".join(words)


def _spec(rng: random.Random, serial: int) -> dict:
    roll = rng.random()
    if roll < 0.06:
        return {"kind": "tbl", "text": _sentence(rng)}
    if roll < 0.11:
        return {"kind": "p", "text": "", "drawing": True}
    if roll < 0.14:
        return {"kind": "p", "text": f"Figure {serial}. {_sentence(rng)}"}
    if roll < 0.28:
        bookmark = rng.choice([None, f"ref_e{serial}", f"ref_{serial}"])
        return {"kind": "p", "bib": _sentence(rng), "style": rng.choice(["Bibliography", ""]), "bookmark": bookmark}
    style = rng.choice(["", "", "BodyText", "Heading1"])
    return {"kind": "p", "text": _sentence(rng), "style": style, "bookmark": f"ref_s{serial}" if rng.random() < 0.05 else None}


def _blocks(specs: list[dict]) -> list[Block]:
    out, number = [], 0
    for spec in specs:
        text = spec.get("text", "")
        if "bib" in spec:
            number += 1
            text = f"[{number}] {spec['bib']}"
        out.append(_block(text, style=spec.get("style", ""), bookmark=spec.get("bookmark"),
                          kind=spec["kind"], drawing=spec.get("drawing", False)))
    return out


def _pair(rng: random.Random) -> tuple[list[Block], list[Block]]:
    base: list[dict] = []
    for serial in range(rng.randint(4, 40)):
        base.append(dict(rng.choice(base)) if base and rng.random() < 0.07 else _spec(rng, serial))
    current: list[dict] = []
    for spec in base:
        roll, new = rng.random(), dict(spec)
        if roll < 0.08:
            continue
        if roll < 0.24:
            key = "bib" if "bib" in new else "text"
            if new.get(key):
                new[key] = _edit(rng, new[key])
        elif roll < 0.29:
            new["bookmark"] = rng.choice([None, "ref_x", spec.get("bookmark")])
        elif roll < 0.33:
            new["style"] = rng.choice(["", "BodyText", "Bibliography"])
        current.append(new)
        if rng.random() < 0.08:
            current.append(_spec(rng, 100 + len(current)) if rng.random() < 0.7 else dict(spec))
    for _ in range(rng.choice([0, 1, 2])):
        if len(current) < 6:
            break
        start = rng.randrange(len(current) - 2)
        chunk = current[start : start + rng.randint(2, 10)]
        del current[start : start + len(chunk)]
        if rng.random() < 0.5:
            chunk = [dict(s, text=_edit(rng, s["text"])) if s.get("text") else s for s in chunk]
        position = rng.choice([0, len(current), rng.randrange(len(current) + 1)])
        current[position:position] = chunk
    return _blocks(base), _blocks(current)


@pytest.mark.parametrize("seed", range(8))
def test_align_matches_frozen_pre_banding_aligner(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(seed)
    for index in range(6):
        base, current = _pair(rng)
        expected = _frozen_align(base, current)
        with monkeypatch.context() as patch:
            if index % 2:
                # A narrow band exercises the excursion bound and widening.
                patch.setattr(redline, "_BAND_MIN_WIDTH", rng.randint(0, 3))
                patch.setattr(redline, "_BAND_MARGIN", rng.randint(0, 2))
            assert _align(base, current, workers=1) == expected, (seed, index)
