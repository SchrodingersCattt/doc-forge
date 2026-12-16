"""Word tracked-changes diffing with comment preservation.

``create_tracked_docx`` aligns the paragraphs/tables of a reviewed baseline
with a freshly generated DOCX, then rebuilds the current package so that:

- unchanged paragraphs are copied intact (preserving page breaks, tabs,
  fields, drawings, and run-level formatting);
- text edits become native Word revisions (``w:ins`` / ``w:del`` /
  ``w:moveFrom`` / ``w:moveTo`` / ``w:rPrChange`` / ``w:pPrChange``);
- review comments and their anchors are carried forward from the baseline;
- the resulting package is validated (relationship ids, tracking ordering,
  and acceptance-identity against the fresh document).
"""

from __future__ import annotations

from array import array
import copy
import difflib
import hashlib
import json
import os
import posixpath
import re
import unicodedata
import zipfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from lxml import etree

from .package import Package
from ..output import _detect_format, validate_output_path
from ..roundtrip import redact_alignment_actions

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
XML = "http://www.w3.org/XML/1998/namespace"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
NS = {"w": W}
TOKEN_RE = re.compile(r"\s+|[^\W_]+(?:[’'][^\W_]+)*|_|[^\w\s]", re.UNICODE)
CLOSING_PUNCTUATION = frozenset("，。；：！？、）】》〉」』〕〗〙〛”’)]}")
# Markdown round-trips and Word's Unicode-script normalizer can represent the
# same visible character in several ways.  Redline alignment must compare the
# semantic text, not those transport details.  In particular, Pandoc emits
# escaped punctuation (``\<``/``\[``) and the template converter turns
# ``N₅⁻`` into an ASCII ``N5–`` run with true script formatting.
_ESCAPED_PUNCTUATION = re.compile(r"\\([\\`*{}\[\]()#+\-.!_>~|<%$&=:?@])")
BLOCK_REPLACE_THRESHOLD = 0.25
REVISION_NAMES = ("ins", "del", "moveFrom", "moveTo", "rPrChange", "pPrChange", "sectPrChange")
COMMENT_NAMES = (
    "comments.xml",
    "commentsExtended.xml",
    "commentsExtensible.xml",
    "commentsIds.xml",
    "people.xml",
)
PASSTHROUGH_LOCAL_NAMES = {
    "drawing",
    "pict",
    "object",
    "fldChar",
    "fldSimple",
    "instrText",
    "footnoteReference",
    "endnoteReference",
    "sym",
    "noBreakHyphen",
    "softHyphen",
    "ptab",
    "sdt",
    "sectPr",
}
MATH_ROOT_NAMES = frozenset({"oMath", "oMathPara"})
DRAWING_ROOT_NAMES = frozenset({"drawing"})
WP14 = "http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing"
REFERENCE_MATCH_RATIO = 0.96
# An unstyled paragraph is treated as a bibliography entry only when its
# leading bracket is a numeric citation.  Formulae and chemical expressions
# commonly begin with brackets too (for example ``[K(ClO4)6] units``), and
# treating those as references prevents otherwise valid in-place rewrites.
NUMERIC_REFERENCE_MARKER = re.compile(
    r"\s*\[\s*\d+(?:\s*[,;]\s*\d+|\s*[-–—]\s*\d+)*\s*\]\s+\S"
)
MATH_PUA_START = 0xE000
MATH_PUA_SIZE = 0x1900
# Internal citation links are ordinary runs plus a w:hyperlink wrapper.
# Treating every hyperlink as opaque layout XML forces a whole-paragraph
# replacement, so Word shows the old paragraph as live text and the new one
# as a separate insertion. Relationship-bearing hyperlinks are still copied
# only from the current package, whose relationship ids remain valid.


@dataclass(frozen=True)
class Style:
    rpr: etree._Element | None
    revision: etree._Element | None = None
    link: tuple[tuple[str, str], ...] | None = None


@dataclass(frozen=True)
class Token:
    text: str
    start: int
    end: int
    style: Style


@dataclass(frozen=True)
class Event:
    kind: str
    offset: int
    order: int
    element: etree._Element


@dataclass(frozen=True)
class Block:
    element: etree._Element
    kind: str
    text: str
    style: str
    drawing: bool
    companion: etree._Element | None = None


class SparseRedlineError(ValueError):
    """Raised when a document-level replacement is too sparse to review.

    ``summary`` is intentionally attached to the exception so callers that do
    not use the CLI can still audit why no output was written.
    """

    def __init__(self, summary: dict[str, int], diagnostic: str) -> None:
        self.summary = dict(summary)
        self.diagnostic = diagnostic
        super().__init__(diagnostic)


class Context:
    def __init__(self, author: str, next_id: int, revision_date: str | None = None):
        self.author = author
        self.next_id = next_id
        self.date = revision_date or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def attrs(self) -> dict[str, str]:
        result = {
            f"{{{W}}}id": str(self.next_id),
            f"{{{W}}}author": self.author,
            f"{{{W}}}date": self.date,
        }
        self.next_id += 1
        return result


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text)).strip()


def _semantic_text(text: str) -> str:
    """Canonicalize text for alignment while preserving source XML on output.

    This is deliberately used only for comparison.  The emitted runs still
    come from the current DOCX, so punctuation, Unicode scripts, and
    formatting are not silently rewritten in the deliverable.
    """
    value = unicodedata.normalize("NFKC", text)
    value = _ESCAPED_PUNCTUATION.sub(r"\1", value)
    # NFKC produces U+2212 for superscript minus, while the DOCX converter
    # uses an en dash in superscript chemical charges.  Dash typography is not
    # a semantic manuscript edit for redline purposes.
    value = value.replace("−", "-").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", value).strip()


_NOISE_PARAGRAPH = re.compile(
    r"^(?:suppnote|supprecord|landscape|small(?:\s+\d+pt)?)$",
    re.IGNORECASE,
)


def _hyperlink_attrs(node: etree._Element) -> tuple[tuple[str, str], ...] | None:
    parent = node.getparent()
    while parent is not None:
        if parent.tag == f"{{{W}}}hyperlink":
            return tuple(sorted(parent.attrib.items()))
        if parent.tag == f"{{{W}}}p":
            return None
        parent = parent.getparent()
    return None


def _inside(node: etree._Element, local_name: str) -> bool:
    target = f"{{{W}}}{local_name}"
    parent = node.getparent()
    while parent is not None:
        if parent.tag == target:
            return True
        parent = parent.getparent()
    return False


def _atomic_roots(paragraph: etree._Element) -> list[etree._Element]:
    """Return top-level OMML and drawing objects in document order."""
    roots: list[etree._Element] = []
    for node in paragraph.iter():
        qname = etree.QName(node)
        is_math = qname.namespace == M and qname.localname in MATH_ROOT_NAMES
        is_drawing = qname.namespace == W and qname.localname in DRAWING_ROOT_NAMES
        if not (is_math or is_drawing):
            continue
        ancestor = node.getparent()
        nested = False
        while ancestor is not None and ancestor is not paragraph:
            ancestor_qname = etree.QName(ancestor)
            ancestor_is_math = ancestor_qname.namespace == M and ancestor_qname.localname in MATH_ROOT_NAMES
            ancestor_is_drawing = ancestor_qname.namespace == W and ancestor_qname.localname in DRAWING_ROOT_NAMES
            if ancestor_is_math or ancestor_is_drawing:
                nested = True
                break
            ancestor = ancestor.getparent()
        if not nested:
            roots.append(node)
    return roots


def _atomic_signature(root: etree._Element) -> bytes:
    """Return an identity for an atomic object independent of package IDs.

    Drawing relationship IDs, ``docPr``/``cNvPr`` ids, and Word's
    ``wp14:anchorId``/``editId`` are allocated independently in each package.
    They are transport details rather than a change to the picture, so ignore
    them when tokenizing a drawing.  Changed image payloads are still detected
    by ``_drawing_payloads`` before paragraph rendering.
    """
    clone = copy.deepcopy(root)
    if etree.QName(root).namespace == W and etree.QName(root).localname == "drawing":
        for node in clone.iter():
            local = etree.QName(node).localname
            for key in list(node.attrib):
                qname = etree.QName(key)
                # Relationship ids, Word session ids, and shape ids are allocated
                # per package. The picture bytes are compared separately.
                bookkeeping = qname.namespace == WP14 and qname.localname in ("anchorId", "editId")
                if qname.namespace == R or bookkeeping or (local in ("docPr", "cNvPr") and qname.localname == "id"):
                    del node.attrib[key]
    # Exclusive canonicalization: unused in-scope namespace declarations differ
    # between packages and are not part of the object.
    return etree.tostring(clone, method="c14n", exclusive=True)


class _AtomicRegistry:
    """Assign collision-free private tokens to complete atomic signatures."""

    def __init__(self) -> None:
        self._tokens: dict[bytes, str] = {}
        self._next = 0

    def token(self, root: etree._Element) -> str:
        signature = _atomic_signature(root)
        existing = self._tokens.get(signature)
        if existing is not None:
            return existing
        if self._next >= MATH_PUA_SIZE:
            raise ValueError("too many atomic objects in one paragraph")
        token = chr(MATH_PUA_START + self._next)
        self._next += 1
        self._tokens[signature] = token
        return token


_DEFAULT_ATOMIC_REGISTRY = _AtomicRegistry()


def _atomic_token(root: etree._Element, registry: _AtomicRegistry | None = None) -> str:
    """Return a collision-free token for a complete atomic object signature."""
    return (registry or _DEFAULT_ATOMIC_REGISTRY).token(root)


def visible_text(element: etree._Element, view: str = "final") -> str:
    out: list[str] = []

    if (
        view == "final"
        and element.tag == f"{{{W}}}p"
        and element.find("./w:pPr/w:rPr/w:del", NS) is not None
    ):
        return ""

    def walk(node: etree._Element, hidden: bool = False) -> None:
        if (
            view == "final"
            and node.tag == f"{{{W}}}p"
            and node.find("./w:pPr/w:rPr/w:del", NS) is not None
        ):
            return
        if node.tag in (f"{{{W}}}del", f"{{{W}}}moveFrom"):
            hidden = view == "final"
        elif node.tag in (f"{{{W}}}ins", f"{{{W}}}moveTo"):
            hidden = view == "original"
        elif node.tag == f"{{{W}}}tr":
            # Word stores row-level insertions/deletions in ``w:trPr``.
            # Treat those markers like run-level revisions for both text
            # alignment and acceptance validation.
            tr_pr = node.find("./w:trPr", NS)
            if tr_pr is not None:
                if tr_pr.find("./w:del", NS) is not None:
                    hidden = view == "final"
                elif tr_pr.find("./w:ins", NS) is not None:
                    hidden = view == "original"
        if hidden:
            return
        if node.tag in (f"{{{W}}}t", f"{{{M}}}t"):
            out.append(node.text or "")
            return
        if node.tag == f"{{{W}}}delText":
            if view != "final":
                out.append(node.text or "")
            return
        if node.tag == f"{{{W}}}tab":
            out.append("\t")
            return
        if node.tag in (f"{{{W}}}br", f"{{{W}}}cr"):
            out.append("\n")
            return
        for child in node:
            walk(child, hidden)

    walk(element)
    return "".join(out)


def _paragraph_style(paragraph: etree._Element) -> str:
    style = paragraph.find("./w:pPr/w:pStyle", NS)
    return style.get(f"{{{W}}}val", "") if style is not None else ""


def _style_id_crosswalk(
    base_styles: etree._Element,
    current_styles: etree._Element,
) -> dict[str, str]:
    """Map baseline style ids onto the ids of the same named styles in the output.

    Word and python-docx do not share style ids: a reviewed file stores Heading
    1 as ``1`` and Heading 2 as ``21``, while a generated file stores
    ``Heading1`` and ``Heading2``. Unchanged paragraphs are copied from the
    baseline into the generated package. Leaving those ids in place makes Word
    drop H1/H2 and paint the headings as body text.
    """

    def index(root: etree._Element) -> tuple[dict[str, str], dict[str, str]]:
        by_id: dict[str, str] = {}
        by_name: dict[str, str] = {}
        for style in root.findall(f"{{{W}}}style"):
            style_id = style.get(f"{{{W}}}styleId")
            name_node = style.find(f"{{{W}}}name")
            if not style_id or name_node is None:
                continue
            name = name_node.get(f"{{{W}}}val", "").casefold()
            by_id[style_id] = name
            by_name.setdefault(name, style_id)
        return by_id, by_name

    base_ids, _base_names = index(base_styles)
    current_ids, current_names = index(current_styles)
    mapping: dict[str, str] = {}
    for style_id, name in base_ids.items():
        target = current_names.get(name)
        if not target or target == style_id:
            continue
        # This id already names a different style in the output package.
        # Rewriting every use would retarget paragraphs that were generated
        # with that id.
        if style_id in current_ids and current_ids[style_id] != name:
            continue
        mapping[style_id] = target
    return mapping


def _apply_style_crosswalk(root: etree._Element, mapping: dict[str, str]) -> None:
    if not mapping:
        return
    for node in root.iter():
        if etree.QName(node).localname not in {"pStyle", "rStyle"}:
            continue
        value = node.get(f"{{{W}}}val")
        if value in mapping:
            node.set(f"{{{W}}}val", mapping[value])


def _blocks(root: etree._Element) -> tuple[etree._Element, list[Block]]:
    body = root.find(".//w:body", NS)
    if body is None:
        raise ValueError("DOCX has no document body")
    # Body-level bookmark and proofing markers carry no content; aligning
    # them as blocks reports their absence as deleted paragraphs.
    markers = {f"{{{W}}}{name}" for name in ("sectPr", "bookmarkStart", "bookmarkEnd", "proofErr")}
    raw = [element for element in body if element.tag not in markers]
    blocks: list[Block] = []
    index = 0
    while index < len(raw):
        element = raw[index]
        kind = "p" if element.tag == f"{{{W}}}p" else "tbl" if element.tag == f"{{{W}}}tbl" else "other"
        drawing = element.find(".//w:drawing", NS) is not None
        companion = None
        if drawing and index + 1 < len(raw):
            following = visible_text(raw[index + 1]).strip()
            if re.match(r"Figure S\d+\.", following):
                companion = raw[index + 1]
        text_element = companion if companion is not None else element
        blocks.append(
            Block(
                element,
                kind,
                visible_text(text_element),
                _paragraph_style(element) if kind == "p" else "",
                drawing,
                companion,
            )
        )
        index += 2 if companion is not None else 1
    return body, blocks


def _pair_ratio(pair: tuple[str, str]) -> float:
    return difflib.SequenceMatcher(None, pair[0], pair[1], autojunk=False).ratio()


def _ratio_key(a: str, b: str) -> str:
    return hashlib.sha1(a.encode("utf-8")).hexdigest() + hashlib.sha1(b.encode("utf-8")).hexdigest()


_WORKER_RATIO_STRINGS: list[str] | None = None


def _init_ratio_worker(strings: list[str]) -> None:
    """Load the interned string table once per process-pool worker."""
    global _WORKER_RATIO_STRINGS
    _WORKER_RATIO_STRINGS = strings


def _pair_ratios_for_right(payload: tuple[int, list[tuple[int, int]]]) -> list[tuple[int, float]]:
    """Compute ratios for many left texts against one cached right text.

    ``SequenceMatcher.set_seq2`` keeps the right-hand index, so repeated
    ``ratio()`` calls stay bit-identical to building a fresh matcher per pair
    while doing less indexing work inside each worker.
    """
    strings = _WORKER_RATIO_STRINGS
    assert strings is not None
    right_index, pairs = payload
    matcher = difflib.SequenceMatcher(None, autojunk=False)
    matcher.set_seq2(strings[right_index])
    out: list[tuple[int, float]] = []
    for result_index, left_index in pairs:
        matcher.set_seq1(strings[left_index])
        out.append((result_index, matcher.ratio()))
    return out


def _pair_ratios_sequential(missing: list[tuple[str, str]]) -> list[float]:
    """In-process ratios with ``set_seq2`` reuse grouped by the right text."""
    grouped: dict[str, list[tuple[int, str]]] = {}
    for index, (left, right) in enumerate(missing):
        grouped.setdefault(right, []).append((index, left))
    values = [0.0] * len(missing)
    for right, items in grouped.items():
        matcher = difflib.SequenceMatcher(None, autojunk=False)
        matcher.set_seq2(right)
        for index, left in items:
            matcher.set_seq1(left)
            values[index] = matcher.ratio()
    return values


class _RatioTable:
    """Paragraph similarity ratios, optionally persisted across runs.

    The ratio of two texts never changes, so a cache keyed by both texts
    returns exactly what ``SequenceMatcher`` would compute. In memory the table
    keeps ``(text_a, text_b)`` keys; SHA-1 digests are used only when reading or
    writing the optional on-disk cache.
    """

    def __init__(self, cache_path: Path | None) -> None:
        self.cache_path = cache_path
        self.values: dict[tuple[str, str], float] = {}
        self.used: set[tuple[str, str]] = set()
        self.dirty = False
        self._disk_values: dict[str, float] = {}
        if cache_path is not None and cache_path.is_file():
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            if isinstance(raw, dict):
                # A cache is only an accelerator: a malformed entry means the
                # file cannot be trusted, so fall back to a cold start.
                try:
                    values = {str(key): float(value) for key, value in raw.items()}
                except (TypeError, ValueError, OverflowError):
                    values = {}
                if not all(0.0 <= value <= 1.0 for value in values.values()):
                    values = {}
                self._disk_values = values

    def _load_disk_hit(self, a: str, b: str) -> float | None:
        if not self._disk_values:
            return None
        value = self._disk_values.get(_ratio_key(a, b))
        return None if value is None else float(value)

    def fill(self, pairs: set[tuple[str, str]], workers: int | None) -> None:
        self.used.update(pairs)
        if len(self.used) != len(self.values):
            self.dirty = True
        missing = [pair for pair in pairs if pair not in self.values]
        if self._disk_values and missing:
            still: list[tuple[str, str]] = []
            for pair in missing:
                hit = self._load_disk_hit(*pair)
                if hit is None:
                    still.append(pair)
                else:
                    self.values[pair] = hit
            missing = still
        if not missing:
            return
        ratios = self._compute_ratios(missing, workers)
        for pair, ratio in zip(missing, ratios):
            self.values[pair] = ratio
        self.dirty = True

    def _compute_ratios(
        self, missing: list[tuple[str, str]], workers: int | None
    ) -> list[float]:
        if workers == 1 or len(missing) < 2000:
            return _pair_ratios_sequential(missing)
        # Intern strings once per worker so the pool only pickles integer index
        # groups after startup. Groups share one ``set_seq2`` cache per right
        # text, matching the in-process path.
        strings: list[str] = []
        index: dict[str, int] = {}
        for left, right in missing:
            if left not in index:
                index[left] = len(strings)
                strings.append(left)
            if right not in index:
                index[right] = len(strings)
                strings.append(right)
        grouped: dict[int, list[tuple[int, int]]] = {}
        for result_index, (left, right) in enumerate(missing):
            grouped.setdefault(index[right], []).append((result_index, index[left]))
        payloads = list(grouped.items())
        values = [0.0] * len(missing)
        with ProcessPoolExecutor(
            max_workers=workers,
            initializer=_init_ratio_worker,
            initargs=(strings,),
        ) as pool:
            for batch in pool.map(_pair_ratios_for_right, payloads, chunksize=1):
                for result_index, ratio in batch:
                    values[result_index] = ratio
        return values

    def get(self, a: str, b: str) -> float:
        key = (a, b)
        if key not in self.used:
            self.used.add(key)
            self.dirty = True
        if key not in self.values:
            hit = self._load_disk_hit(a, b)
            if hit is None:
                hit = _pair_ratio((a, b))
                self.dirty = True
            self.values[key] = hit
        return self.values[key]

    def save(self) -> None:
        if self.cache_path is None or not self.dirty:
            return
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.cache_path.with_suffix(".tmp")
        kept = {_ratio_key(*key): self.values[key] for key in self.used if key in self.values}
        temporary.write_text(json.dumps(kept), encoding="utf-8")
        os.replace(temporary, self.cache_path)


def _float_label(text: str) -> str | None:
    match = re.match(r"((?:Figure|Table)\s+S?\d+)\b", text)
    return match.group(1) if match else None


def _stable_block_label(block: Block) -> str | None:
    """Return a label that identifies a block across wording changes.

    TeX bibliography entries carry ``ref_<label>`` bookmarks.  Markdown
    reference paragraphs generally expose the same identity as a leading
    ``[label]`` or ``label.`` marker.  Comparing those labels before a text
    similarity score prevents a changed bibliography entry from being paired
    with its neighbour merely because both entries share an author's name.
    """
    for marker in block.element.findall(".//w:bookmarkStart", NS):
        if _inside(marker, "del") or _inside(marker, "moveFrom"):
            continue
        name = marker.get(f"{{{W}}}name", "")
        # Numeric ref_34 anchors are citation ordinals. They move when an
        # earlier reference is inserted, so they are not a stable identity.
        if name.startswith("ref_") and not name[4:].isdigit():
            return name
    # Displayed bibliography ordinals (`[1]`, `1.`, `1)`) are deliberately
    # excluded: inserting an earlier citation renumbers every later entry.
    # `_reference_content` below applies an explicit content match instead.
    return None


def _reference_content(block: Block) -> str | None:
    """Return bibliography prose after a displayed ordinal marker."""
    if block.kind != "p":
        return None
    style = block.style.casefold()
    numbered = NUMERIC_REFERENCE_MARKER.match(block.text) is not None
    if "reference" not in style and "bibliograph" not in style and not numbered:
        return None
    match = re.match(
        r"\s*(?:\[[^\]]+\]\s*|[A-Za-z]?\d+[.)]\s+)(.*)$",
        block.text,
    )
    if match is None or not match.group(1).strip():
        return None
    return _normalize(match.group(1))


def _ratio_cutoff(left: Block, right: Block) -> float | None:
    """Return the paragraph-ratio cutoff used to reject a candidate pair."""
    if left.kind != "p" or right.kind != "p":
        return None
    a, b = _normalize(left.text), _normalize(right.text)
    if not a or not b:
        return None
    heading = "heading" in left.style.lower() or "heading" in right.style.lower()
    return 0.22 if heading or min(len(a), len(b)) < 80 else 0.55


def _score(left: Block, right: Block, ratios: _RatioTable | None = None) -> float:
    if left.kind != right.kind:
        return -10.0
    # An image paragraph must not be aligned with body text, and two different
    # images must not inherit each other's place. Otherwise a later caption is
    # word-merged onto the wrong figure.
    if left.drawing != right.drawing:
        return -8.0
    a, b = _semantic_text(left.text), _semantic_text(right.text)
    label_a, label_b = _float_label(a), _float_label(b)
    if label_a and label_b and label_a != label_b:
        return -8.0
    stable_a, stable_b = _stable_block_label(left), _stable_block_label(right)
    if stable_a and stable_b:
        if stable_a != stable_b:
            return -8.0
        # A stable key is stronger evidence than a wording ratio. Keep the
        # entry in place even when an author list or title was rewritten.
        # A label on only one side is new bookkeeping, not a different block.
        return 7.0
    reference_a, reference_b = _reference_content(left), _reference_content(right)
    if reference_a and reference_b:
        # Numeric markers are presentation, not identity. Pair entries whose
        # substantive prose remains recognisably the same even when citation
        # insertion renumbers both sides. A high threshold prevents adjacent
        # entries that merely share an author from being cross-paired.
        reference_ratio = _pair_ratio((reference_a, reference_b))
        if reference_ratio >= REFERENCE_MATCH_RATIO:
            return 5.0 * reference_ratio - 1.0 + (0.5 if left.style == right.style else 0.0)
        # Once both blocks are known bibliography entries, a weak body match
        # is evidence of different references. Do not fall through to the
        # generic paragraph score, which could cross-pair adjacent entries
        # that happen to share an author or journal name.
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
    # Two gaps cost -2.70, so a weak match must score below that or the
    # aligner splices unrelated sentences into one paragraph. Long paragraphs
    # need a higher bar: a 0.3 overlap is still a different sentence, and
    # word-merging it is unreadable. Short strings stay on the 0.22 bar so
    # small edits such as "before"/"after" remain in-paragraph revisions.
    cutoff = _ratio_cutoff(left, right)
    assert cutoff is not None
    upper = 2.0 * min(len(a), len(b)) / (len(a) + len(b))
    if upper < cutoff:
        return -8.0
    if ratios is not None:
        ratio = ratios.get(a, b)
    else:
        matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
        if matcher.quick_ratio() < cutoff:
            return -8.0
        ratio = matcher.ratio()
    return -8.0 if ratio < cutoff else 5.0 * ratio - 1.5 + (0.5 if left.style == right.style else 0.0)




def _exact_key(block: Block) -> tuple[str, bool, str] | None:
    """Identity used for affix stripping and the equality banding pass."""
    text = _semantic_text(block.text)
    if not text:
        return None
    return (block.kind, block.drawing, text)


def _affix_key(block: Block) -> tuple[str, bool, str] | None:
    """Exact key of a block that may take part in affix stripping, else None.

    Only blocks whose same-text ``_score`` is the plain exact-text value
    (6.0 for paragraphs, 5.0 otherwise) qualify. A ``ref_*`` bookmark can earn
    7.0 against a differently worded block, and bibliography prose is scored
    on the reference path (at most 4.5), where an identical block with another
    style could outscore it; both are left to the full aligner.
    """
    key = _exact_key(block)
    if key is None or _stable_block_label(block) is not None:
        return None
    if _reference_content(block) is not None:
        return None
    return key


def _common_affix_lengths(
    base: list[Block], current: list[Block]
) -> tuple[int, int]:
    """Return how many leading and trailing pairs are forced matches.

    A pair is stripped only when both blocks have the same ``_affix_key`` and
    no other block in ``base`` or ``current`` has that ``_exact_key``
    (labelled and reference blocks included).

    Why this equals the full Needleman–Wunsch result: for such a pair
    ``(x, y)``, ``_score(x, y)`` is the largest score ``_score`` can give
    ``x`` or ``y`` with any partner. No stable label means no 7.0, no reference
    content means no reference path, and any other partner has a different
    exact key, so it scores at least 2.0 lower (a distinct paragraph is below
    4.0, a distinct table 2.0). Exchange argument: take an alignment that does
    not match ``(x, y)``. Either ``x`` is matched to some ``y'`` while ``y`` is a
    gap, ``y`` is matched to some ``x'`` while ``x`` is a gap, or both are gaps.
    Rematching ``x`` with ``y`` and turning the displaced partner into a gap
    keeps the alignment valid (``x`` and ``y`` are the first, or last, blocks
    left) and raises the total by at least 2.0, or by ``score + 2.70`` in the
    two-gap case. So every optimal alignment uses the pair, with a margin far
    above float rounding, and no tie can make the full matrix choose another
    path. Uniqueness is what rules out ties with an identical duplicate.

    The full matrix reaches the middle sub-problem with the prefix score
    already added; ``_align`` passes that sum to ``_align_dp`` as ``origin`` so
    the middle cells hold bit-identical values. A stripped suffix leaves the
    middle cells unchanged because forward DP values only depend on earlier
    rows and columns.
    """
    base_keys = [_affix_key(block) for block in base]
    current_keys = [_affix_key(block) for block in current]
    # Count every block with the key, including labelled or reference blocks
    # that cannot be stripped themselves: they still score 6.0 against it.
    base_counts: dict[tuple[str, bool, str], int] = {}
    for block in base:
        key = _exact_key(block)
        if key is not None:
            base_counts[key] = base_counts.get(key, 0) + 1
    current_counts: dict[tuple[str, bool, str], int] = {}
    for block in current:
        key = _exact_key(block)
        if key is not None:
            current_counts[key] = current_counts.get(key, 0) + 1

    def forced(left: int, right: int) -> bool:
        key = base_keys[left]
        return (
            key is not None
            and key == current_keys[right]
            and base_counts[key] == 1
            and current_counts[key] == 1
        )

    prefix = 0
    limit = min(len(base), len(current))
    while prefix < limit and forced(prefix, prefix):
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and forced(
        len(base) - 1 - suffix, len(current) - 1 - suffix
    ):
        suffix += 1
    return prefix, suffix


def _equality_path_deviation(base: list[Block], current: list[Block]) -> int:
    """Return max ``|i-j|`` on an exact-key Needleman–Wunsch path.

    Exact keys score 6.0 under ``_score`` and everything else is treated as
    -8.0 here. The resulting deviation is a cheap lower bound on how far the
    fuzzy aligner must look from the diagonal.
    """
    n, m, gap = len(base), len(current), -1.35
    if n == 0 or m == 0:
        return max(n, m)
    scores = [array("d", [0.0] * (m + 1)) for _ in range(n + 1)]
    steps = [array("b", [0] * (m + 1)) for _ in range(n + 1)]
    base_keys = [_exact_key(block) for block in base]
    current_keys = [_exact_key(block) for block in current]
    for i in range(1, n + 1):
        scores[i][0] = scores[i - 1][0] + gap
        steps[i][0] = 2
    for j in range(1, m + 1):
        scores[0][j] = scores[0][j - 1] + gap
        steps[0][j] = 3
    for i in range(1, n + 1):
        left_key = base_keys[i - 1]
        score_row = scores[i]
        prev_row = scores[i - 1]
        step_row = steps[i]
        for j in range(1, m + 1):
            right_key = current_keys[j - 1]
            match_score = 6.0 if left_key is not None and left_key == right_key else -8.0
            match = prev_row[j - 1] + match_score
            delete = prev_row[j] + gap
            insert = score_row[j - 1] + gap
            if match >= delete and match >= insert:
                score_row[j] = match
                step_row[j] = 1
            elif delete >= insert:
                score_row[j] = delete
                step_row[j] = 2
            else:
                score_row[j] = insert
                step_row[j] = 3
    deviation = 0
    i, j = n, m
    while i or j:
        action = steps[i][j]
        if action == 1:
            deviation = max(deviation, abs((i - 1) - (j - 1)))
            i -= 1
            j -= 1
        elif action == 2:
            i -= 1
        else:
            j -= 1
    return deviation


# Band geometry for ``_alignment_band_width``. Module-level so tests can narrow
# the band and exercise the banded and widening paths on small inputs.
_BAND_MIN_WIDTH = 32
_BAND_MARGIN = 32


def _alignment_band_width(base: list[Block], current: list[Block]) -> int:
    """Band width that keeps the fuzzy NW path for typical manuscript edits.

    The width covers the length imbalance, the exact-key path deviation, and a
    fixed margin so nearby fuzzy rewrites can still compete. When a banded path
    later touches the edge, ``_align`` widens and retries up to a full matrix.
    """
    imbalance = abs(len(base) - len(current))
    deviation = _equality_path_deviation(base, current)
    return max(_BAND_MIN_WIDTH, imbalance, deviation) + _BAND_MARGIN


def _outside_band_bounds(
    base: list[Block], current: list[Block], width: int
) -> tuple[list[float], list[float]]:
    """Upper bounds on ``_score`` for each block against far partners.

    A far partner sits more than ``width`` positions away, outside the band.
    The bounds follow ``_score`` without computing any ratio: 7.0 needs the
    same stable label, 6.0 (5.0 for tables and other blocks) needs the same
    kind, drawing flag and semantic text, and otherwise a paragraph scores at
    most 4.5 (reference path; a fuzzy ratio below 1 gives less than 4.0), a
    table 2.0 and any other block -2.0.
    """

    def bounds(blocks: list[Block], others: list[Block]) -> list[float]:
        key_spans: dict[tuple[str, bool, str], tuple[int, int]] = {}
        label_spans: dict[str, tuple[int, int]] = {}
        for index, block in enumerate(others):
            key = (block.kind, block.drawing, _semantic_text(block.text))
            low, high = key_spans.get(key, (index, index))
            key_spans[key] = (min(low, index), max(high, index))
            label = _stable_block_label(block)
            if label is not None:
                low, high = label_spans.get(label, (index, index))
                label_spans[label] = (min(low, index), max(high, index))

        def far(span: tuple[int, int] | None, index: int) -> bool:
            return span is not None and (span[0] < index - width or span[1] > index + width)

        out: list[float] = []
        for index, block in enumerate(blocks):
            label = _stable_block_label(block)
            key = (block.kind, block.drawing, _semantic_text(block.text))
            if label is not None and far(label_spans.get(label), index):
                out.append(7.0)
            elif far(key_spans.get(key), index):
                out.append(6.0 if block.kind == "p" else 5.0)
            elif block.kind == "p":
                out.append(4.5)
            elif block.kind == "tbl":
                out.append(2.0)
            else:
                out.append(-2.0)
        return out

    return bounds(base, current), bounds(current, base)


def _band_ratio_pairs(base: list[Block], current: list[Block], width: int) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    current_count = len(current)
    for index, block in enumerate(base):
        if block.kind != "p":
            continue
        left = _semantic_text(block.text)
        if not left:
            continue
        start = max(0, index - width)
        stop = min(current_count, index + width + 1)
        for other in current[start:stop]:
            if other.kind != "p":
                continue
            right = _semantic_text(other.text)
            if right and right != left:
                pairs.add((left, right))
    return pairs


def _align(
    base: list[Block],
    current: list[Block],
    *,
    cache_path: Path | None = None,
    workers: int | None = None,
) -> list[tuple[str, int | None, int | None]]:
    ratios = _RatioTable(cache_path)
    prefix, suffix = _common_affix_lengths(base, current)
    if suffix == 0:
        middle_base = base[prefix:]
        middle_current = current[prefix:]
    else:
        middle_base = base[prefix : len(base) - suffix]
        middle_current = current[prefix : len(current) - suffix]
    # The full matrix enters the middle with the stripped prefix already
    # scored; start the middle DP from the same value so its cells match the
    # full matrix exactly (see ``_common_affix_lengths``).
    origin = 0.0
    for index in range(prefix):
        origin += _score(base[index], current[index])
    try:
        if not middle_base and not middle_current:
            middle: list[tuple[str, int | None, int | None]] = []
        else:
            width = _alignment_band_width(middle_base, middle_current)
            max_width = max(len(middle_base), len(middle_current), 1)
            while True:
                width = min(width, max_width)
                ratios.fill(_band_ratio_pairs(middle_base, middle_current, width), workers)
                middle, touched_edge = _align_dp(
                    middle_base, middle_current, ratios, width=width, origin=origin
                )
                if not touched_edge or width >= max_width:
                    break
                width = max_width if width * 2 >= max_width else max(1, width * 2)
        edits: list[tuple[str, int | None, int | None]] = [
            ("match", index, index) for index in range(prefix)
        ]
        for action, left, right in middle:
            edits.append(
                (
                    action,
                    None if left is None else left + prefix,
                    None if right is None else right + prefix,
                )
            )
        for offset in range(suffix):
            edits.append(
                (
                    "match",
                    len(base) - suffix + offset,
                    len(current) - suffix + offset,
                )
            )
        return _pair_in_place_rewrites(base, current, edits)
    finally:
        ratios.save()


def _align_dp(
    base: list[Block],
    current: list[Block],
    ratios: _RatioTable,
    *,
    width: int | None = None,
    origin: float = 0.0,
) -> tuple[list[tuple[str, int | None, int | None]], bool]:
    """Needleman–Wunsch over ``_score``.

    When ``width`` is set, only cells with ``|i-j| <= width`` are evaluated.
    The boolean result is true when the banded result is not proven equal to
    the full matrix, which signals ``_align`` to widen and retry: either the
    recovered path uses a cell on the band edge, or the excursion bound below
    cannot rule out a better path through cells outside the band. ``origin``
    is the score of cell ``(0, 0)``: the stripped prefix score, so float
    rounding in every later cell matches the full matrix.

    Excursion bound. A path that leaves the band does so from an edge cell
    ``(i, i+w)`` (or ``(j+w, j)``), runs through skipped cells, and re-enters
    at a later cell on the same edge. While outside it consumes base rows
    ``i..i2-1`` (current columns on the lower side); each consumed block is
    either a gap or matched to a partner more than ``w`` positions away, so
    it adds at most ``max(bound, gap)`` from ``_outside_band_bounds``. A
    second DP layer ``outside`` carries an upper bound on every path that has
    left the band at least once. If that bound at ``(n, m)`` is below the
    banded optimum, every optimal path of the full matrix lies inside the
    band, so both tracebacks make the same choices.
    """
    n, m, gap = len(base), len(current), -1.35
    if n == 0 and m == 0:
        return [], False
    unreachable = -1e100
    banded = width is not None
    scores = [array("d", [unreachable] * (m + 1)) for _ in range(n + 1)]
    # 1 = match, 2 = delete, 3 = insert
    steps = [array("b", [0] * (m + 1)) for _ in range(n + 1)]
    scores[0][0] = origin
    for i in range(1, n + 1):
        scores[i][0] = scores[i - 1][0] + gap
        steps[i][0] = 2
    for j in range(1, m + 1):
        scores[0][j] = scores[0][j - 1] + gap
        steps[0][j] = 3
    band = 0
    row_prefix: list[float] = []
    column_prefix: list[float] = []
    best_upper = best_lower = unreachable
    outside_prev = array("d", [unreachable] * (m + 1))
    if banded:
        assert width is not None
        band = width
        row_bounds, column_bounds = _outside_band_bounds(base, current, band)
        row_prefix = [0.0]
        for bound in row_bounds:
            row_prefix.append(row_prefix[-1] + max(bound, gap))
        column_prefix = [0.0]
        for bound in column_bounds:
            column_prefix.append(column_prefix[-1] + max(bound, gap))
        # Row 0 and column 0 beyond the band only lose score, so the band
        # corners dominate every exit from them.
        if band <= m:
            best_upper = scores[0][band] - row_prefix[0]
        if band <= n:
            best_lower = scores[band][0] - column_prefix[0]
    for i in range(1, n + 1):
        score_row = scores[i]
        prev_row = scores[i - 1]
        step_row = steps[i]
        left_block = base[i - 1]
        if banded:
            j_start = max(1, i - band)
            j_stop = min(m, i + band)
            outside_row = array("d", [unreachable] * (m + 1))
        else:
            j_start = 1
            j_stop = m
        for j in range(j_start, j_stop + 1):
            score = _score(left_block, current[j - 1], ratios)
            match = prev_row[j - 1] + score
            delete = prev_row[j] + gap if prev_row[j] > unreachable / 2 else unreachable
            insert = score_row[j - 1] + gap if score_row[j - 1] > unreachable / 2 else unreachable
            if match >= delete and match >= insert:
                score_row[j] = match
                step_row[j] = 1
            elif delete >= insert:
                score_row[j] = delete
                step_row[j] = 2
            else:
                score_row[j] = insert
                step_row[j] = 3
            if banded:
                outside = unreachable
                if outside_prev[j - 1] > unreachable / 2:
                    outside = outside_prev[j - 1] + score
                if outside_prev[j] > unreachable / 2:
                    outside = max(outside, outside_prev[j] + gap)
                if outside_row[j - 1] > unreachable / 2:
                    outside = max(outside, outside_row[j - 1] + gap)
                if j == i + band and best_upper > unreachable / 2:
                    outside = max(outside, best_upper + row_prefix[i])
                if j == i - band and best_lower > unreachable / 2:
                    outside = max(outside, best_lower + column_prefix[j])
                outside_row[j] = outside
        if banded:
            # Exits from this row's edge cells serve re-entries further down.
            if i + band <= m:
                reach = max(score_row[i + band], outside_row[i + band])
                best_upper = max(best_upper, reach - row_prefix[i])
            if 1 <= i - band:
                reach = max(score_row[i - band], outside_row[i - band])
                best_lower = max(best_lower, reach - column_prefix[i - band])
            outside_prev = outside_row
    if scores[n][m] <= unreachable / 2:
        return [], True
    # A small margin keeps a near-tie outside the band from being ignored.
    escaped = banded and outside_prev[m] > scores[n][m] - 1e-6
    edits: list[tuple[str, int | None, int | None]] = []
    touched_edge = escaped
    i, j = n, m
    while i or j:
        action = steps[i][j]
        if action == 0:
            return [], True
        if banded and i > 0 and j > 0 and abs(i - j) >= band:
            touched_edge = True
        if action == 1:
            edits.append(("match", i - 1, j - 1))
            i -= 1
            j -= 1
        elif action == 2:
            edits.append(("delete", i - 1, None))
            i -= 1
        else:
            edits.append(("insert", None, j - 1))
            j -= 1
    return list(reversed(edits)), touched_edge


def _align_scored(
    base: list[Block],
    current: list[Block],
    ratios: _RatioTable,
) -> list[tuple[str, int | None, int | None]]:
    """Full-matrix alignment without affix stripping or banding.

    This is the reference ``_align`` must reproduce; the tests compare both.
    """
    edits, _touched = _align_dp(base, current, ratios, width=None)
    return _pair_in_place_rewrites(base, current, edits)

def _same_slot(left: Block, right: Block) -> bool:
    """Whether two blocks can represent an in-place rewrite.

    Keep paragraph styles and drawing/table geometry stable.  This lets a
    manuscript rewrite become a character diff while preserving true block
    insertions, deletions, and moved figures as structural revisions.
    """
    left_label, right_label = _stable_block_label(left), _stable_block_label(right)
    if left_label and right_label and left_label != right_label:
        return False
    left_reference, right_reference = _reference_content(left), _reference_content(right)
    if (left_reference is None) != (right_reference is None):
        return False
    if left_reference and right_reference and _pair_ratio((left_reference, right_reference)) < REFERENCE_MATCH_RATIO:
        return False
    return (
        left.kind == right.kind
        and left.drawing == right.drawing
        and (left.kind != "p" or left.style == right.style)
    )


def _same_block_shape(base: list[Block], current: list[Block]) -> bool:
    """Return whether every document slot has the same layout role."""
    return len(base) == len(current) and all(
        _same_slot(left, right) for left, right in zip(base, current)
    )


def _pair_in_place_rewrites(
    base: list[Block],
    current: list[Block],
    edits: list[tuple[str, int | None, int | None]],
) -> list[tuple[str, int | None, int | None]]:
    """Pair adjacent delete/insert slots with the same layout role.

    The paragraph aligner intentionally rejects weak textual matches so it
    does not splice unrelated sentences.  A weak match is still an in-place
    rewrite when the two sides occupy the same run of paragraph slots and
    carry the same style.  Pair only such slots; leftover actions retain their
    structural insertion/deletion semantics.
    """
    result: list[tuple[str, int | None, int | None]] = []
    cursor = 0
    while cursor < len(edits):
        if edits[cursor][0] == "match":
            result.append(edits[cursor])
            cursor += 1
            continue
        end = cursor
        while end < len(edits) and edits[end][0] != "match":
            end += 1
        run = edits[cursor:end]
        deletes = [item for item in run if item[0] == "delete"]
        inserts = [item for item in run if item[0] == "insert"]
        paired_base: dict[int, int] = {}
        # Pair in source order.  More elaborate matching would risk turning a
        # genuine paragraph move into a rewrite; the stable style/geometry
        # check is deliberately conservative.
        for deleted, inserted in zip(deletes, inserts):
            base_index, current_index = deleted[1], inserted[2]
            if base_index is None or current_index is None:
                continue
            if _same_slot(base[base_index], current[current_index]):
                paired_base[base_index] = current_index
        # Re-emit unpaired actions in their original order.  A paired rewrite
        # is emitted where the new paragraph sits.  Emitting it at the baseline
        # deletion instead moves that paragraph after any new paragraphs the
        # aligner inserted first, so accepting the revisions no longer
        # reproduces the current document.
        paired_insert_base = {current_index: base_index for base_index, current_index in paired_base.items()}
        for item in run:
            if item[0] == "delete" and item[1] in paired_base:
                continue
            if item[0] == "insert" and item[2] in paired_insert_base:
                result.append(("match", paired_insert_base[item[2]], item[2]))
                continue
            result.append(item)
        cursor = end
    return result


def _opaque_reasons(block: Block) -> tuple[str, ...]:
    """Describe layout-bearing controls that make a block opaque to word diff."""
    reasons: set[str] = set()
    elements = [block.element]
    if block.companion is not None:
        elements.append(block.companion)
    for element in elements:
        for node in element.iter():
            local = etree.QName(node).localname
            if local == "drawing":
                reasons.add("drawing")
            elif local in {"oMath", "oMathPara"}:
                reasons.add("oMath")
            elif local in {"fldChar", "fldSimple", "instrText"}:
                reasons.add("field")
            elif local == "sdt":
                reasons.add("content-control")
    return tuple(sorted(reasons))


def _best_rejected_ratio(
    block: Block, candidates: list[Block]
) -> tuple[float | None, float | None]:
    """Return the strongest ratio and its pair cutoff.

    Prefer candidates that fell below the cutoff. An unmatched block can also
    be left in a gap by the global alignment even when its best candidate
    clears the ratio cutoff; retaining that ratio in the diagnostic still
    tells the reviewer why the paragraph was considered.
    """
    all_candidates: list[tuple[float, float]] = []
    rejected: list[tuple[float, float]] = []
    for candidate in candidates:
        cutoff = _ratio_cutoff(block, candidate)
        if cutoff is None or block.kind != candidate.kind:
            continue
        left, right = _normalize(block.text), _normalize(candidate.text)
        if not left or not right:
            continue
        ratio = _pair_ratio((left, right))
        all_candidates.append((ratio, cutoff))
        if ratio < cutoff:
            rejected.append((ratio, cutoff))
    if rejected:
        return max(rejected, key=lambda item: item[0])
    if not all_candidates:
        return None, None
    return max(all_candidates, key=lambda item: item[0])


def _truncate_diagnostic(text: str, limit: int = 96) -> str:
    value = _normalize(text).replace("|", "\\|") or "∅"
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _format_sparse_diagnostic(
    base: list[Block],
    current: list[Block],
    aligned: list[tuple[str, int | None, int | None]],
    matched: int,
) -> str:
    """Render the alignment that caused a sparse redline refusal."""
    threshold = BLOCK_REPLACE_THRESHOLD
    rate = matched / max(len(aligned), 1)
    lines = [
        (
            "redline refused: sparse alignment (block_replace=1); "
            f"matched={matched}/{len(aligned)} ({rate:.1%}) is below "
            f"the {threshold:.0%} threshold"
        ),
        "",
        "baseline index | current index | action | normalized text | best rejected ratio | cutoff | opaque",
        "--- | --- | --- | --- | --- | --- | ---",
    ]
    for action, base_index, current_index in aligned:
        if action == "match":
            old = base[base_index]  # type: ignore[index]
            new = current[current_index]  # type: ignore[index]
            text = f"{_truncate_diagnostic(old.text)} → {_truncate_diagnostic(new.text)}"
            opaque = ",".join(sorted(set(_opaque_reasons(old)) | set(_opaque_reasons(new)))) or "no"
            best, cutoff = None, None
            label = "pair"
        elif action == "insert":
            new = current[current_index]  # type: ignore[index]
            text = _truncate_diagnostic(new.text)
            best, cutoff = _best_rejected_ratio(new, base)
            opaque = ",".join(_opaque_reasons(new)) or "no"
            label = "insert"
        else:
            old = base[base_index]  # type: ignore[index]
            text = _truncate_diagnostic(old.text)
            best, cutoff = _best_rejected_ratio(old, current)
            opaque = ",".join(_opaque_reasons(old)) or "no"
            label = "delete"
        best_text = f"{best:.2f}" if best is not None else "—"
        cutoff_text = f"{cutoff:.2f}" if cutoff is not None else "—"
        lines.append(
            f"{base_index if base_index is not None else '—'} | "
            f"{current_index if current_index is not None else '—'} | "
            f"{label} | {text} | {best_text} | {cutoff_text} | {opaque}"
        )
    return "\n".join(lines)


def _revision_shell(node: etree._Element) -> etree._Element | None:
    """Copy an enclosing insertion marker without its children."""
    ancestor = node.getparent()
    while ancestor is not None and ancestor.tag != f"{{{W}}}p":
        if ancestor.tag in (f"{{{W}}}ins", f"{{{W}}}moveTo"):
            return etree.Element(ancestor.tag, attrib=dict(ancestor.attrib), nsmap=ancestor.nsmap)
        ancestor = ancestor.getparent()
    return None


def _has_revisions(element: etree._Element) -> bool:
    return any(
        next(element.iter(f"{{{W}}}{name}"), None) is not None
        for name in ("ins", "del", "moveFrom", "moveTo")
    )


def _hidden_revision_nodes(paragraph: etree._Element) -> list[tuple[int, etree._Element]]:
    """Return baseline deletions with their final-view character offsets."""
    result: list[tuple[int, etree._Element]] = []
    offset = 0

    def walk(node: etree._Element) -> None:
        nonlocal offset
        if node.tag in (f"{{{W}}}del", f"{{{W}}}moveFrom"):
            if node.find(f".//{{{W}}}delText") is not None or node.find(f".//{{{W}}}t") is not None:
                result.append((offset, copy.deepcopy(node)))
            return
        if node.tag in (f"{{{W}}}t", f"{{{W}}}delText"):
            offset += len(node.text or "")
            return
        if node.tag in (f"{{{W}}}tab", f"{{{W}}}br", f"{{{W}}}cr"):
            offset += 1
            return
        for child in node:
            walk(child)

    walk(paragraph)
    return result


def _segments(
    paragraph: etree._Element,
    view: str,
    *,
    atomic_math: bool = False,
    atomic_registry: _AtomicRegistry | None = None,
) -> tuple[str, list[tuple[int, int, Style]]]:
    pieces: list[str] = []
    spans: list[tuple[int, int, Style]] = []
    offset = 0
    roots = _atomic_roots(paragraph) if atomic_math else []
    root_set = set(roots)
    registry = atomic_registry or _AtomicRegistry()
    for node in paragraph.iter():
        if atomic_math and node is not paragraph and node not in root_set:
            ancestor = node.getparent()
            inside_math = False
            while ancestor is not None and ancestor is not paragraph:
                if ancestor in root_set:
                    inside_math = True
                    break
                ancestor = ancestor.getparent()
            if inside_math:
                continue
        if atomic_math and node in root_set:
            if view == "final" and (_inside(node, "del") or _inside(node, "moveFrom")):
                continue
            value = _atomic_token(node, registry)
            style = Style(None)
            run = node
            while run is not None and run.tag != f"{{{W}}}r":
                run = run.getparent()
            if run is not None:
                rpr = run.find("./w:rPr", NS)
                style = Style(copy.deepcopy(rpr) if rpr is not None else None, revision=_revision_shell(node), link=_hyperlink_attrs(node))
            pieces.append(value)
            spans.append((offset, offset + 1, style))
            offset += 1
            continue
        if node.tag in (f"{{{W}}}tab", f"{{{W}}}br", f"{{{W}}}cr"):
            value = "\t" if node.tag == f"{{{W}}}tab" else "\n"
        elif node.tag in (f"{{{W}}}t", f"{{{W}}}delText"):
            value = node.text or ""
        else:
            continue
        if view == "final" and (_inside(node, "del") or _inside(node, "moveFrom")):
            continue
        if not value:
            continue
        run = node
        while run is not None and run.tag != f"{{{W}}}r":
            run = run.getparent()
        rpr = run.find("./w:rPr", NS) if run is not None else None
        style = Style(
            copy.deepcopy(rpr) if rpr is not None else None,
            revision=_revision_shell(node),
            link=_hyperlink_attrs(node),
        )
        pieces.append(value)
        spans.append((offset, offset + len(value), style))
        offset += len(value)
    return "".join(pieces), spans


def _vert_align(style: Style) -> str | None:
    if style.rpr is None:
        return None
    marker = style.rpr.find(f"{{{W}}}vertAlign")
    if marker is None:
        return None
    return marker.get(f"{{{W}}}val")


def _style_at(spans: list[tuple[int, int, Style]], offset: int) -> Style:
    for start, end, style in spans:
        if start <= offset < end:
            return style
    return spans[-1][2] if spans else Style(None)


def _style_signature(style: Style) -> tuple[bytes | None, tuple[tuple[str, str], ...] | None, bytes | None]:
    """Return the formatting identity that matters when tokenizing text.

    Word commonly splits one visible word across several runs while keeping
    the same formatting.  Run-level revision IDs and rsid attributes are
    transport metadata, so treating those boundaries as semantic formatting
    changes creates false delete/insert pairs.  Keep boundaries only when the
    effective run properties, hyperlink, or enclosing revision actually
    differs.
    """

    # These properties change the character's visible script or emphasis.  The
    # remaining run properties in this workflow (font hints, language, size,
    # theme color, and rsids) are routinely rewritten by Pandoc/Word and must
    # not turn an unchanged word into a textual replacement.
    semantic_rpr = {
        "b",
        "i",
        "u",
        "strike",
        "dstrike",
        "vertAlign",
        "outline",
        "shadow",
        "emboss",
        "imprint",
        "caps",
        "smallCaps",
        "vanish",
        "rtl",
        "oMath",
    }

    def canonical(node: etree._Element | None, *, strip_rsid: bool = False) -> bytes | None:
        if node is None:
            return None
        if node.tag == f"{{{W}}}rPr":
            clone = etree.Element(node.tag, nsmap=node.nsmap)
            for child in node:
                if etree.QName(child).localname in semantic_rpr:
                    clone.append(copy.deepcopy(child))
        else:
            clone = copy.deepcopy(node)
        if strip_rsid:
            for element in clone.iter():
                for key in list(element.attrib):
                    if etree.QName(key).localname.startswith("rsid"):
                        del element.attrib[key]
        return etree.tostring(clone, method="c14n")

    return (
        canonical(style.rpr, strip_rsid=True),
        style.link,
        canonical(style.revision),
    )


def _tokenize(
    text: str,
    spans: list[tuple[int, int, Style]],
    split_offsets: set[int] | None = None,
    *,
    glue_breaks: set[int] | None = None,
) -> list[Token]:
    split_offsets = set(split_offsets or ())
    glue_breaks = set(glue_breaks or ())
    # ``glue_breaks`` only suppresses the punctuation-glue step below. Folding
    # those offsets into ``split_offsets`` would divide a word and turn a
    # one-character insertion such as color/colour into a character revision.
    # Preserve character-level formatting boundaries (e.g. true Word
    # subscript/superscript inside chemical formulae) even when the tokenizer
    # would otherwise treat the whole alphanumeric formula as one token.  Do
    # not preserve arbitrary run boundaries when the effective formatting is
    # identical: Word and Markdown round-trips frequently split one word into
    # several equivalent runs, and diffing those fragments produces false
    # replacements such as ``sorptionsorption``.
    for previous, current in zip(spans, spans[1:]):
        if _style_signature(previous[2]) != _style_signature(current[2]):
            split_offsets.add(previous[1])
    result: list[Token] = []
    for match in TOKEN_RE.finditer(text):
        points = [
            match.start(),
            *sorted(x for x in split_offsets if match.start() < x < match.end()),
            match.end(),
        ]
        for start, end in zip(points, points[1:]):
            token = Token(text[start:end], start, end, _style_at(spans, start))
            if (
                token.text in CLOSING_PUNCTUATION
                and result and result[-1].end == start
                and start not in glue_breaks
            ):
                previous = result[-1]
                # Chinese closing punctuation must stay with the preceding
                # token. Word frequently stores it in a separate run (or at a
                # review-format boundary); preserving that artificial boundary
                # creates a standalone revision run that can wrap to the next
                # line as an orphan punctuation mark. Do not glue across a
                # script change: a baseline ")" or "]" after a subscript would
                # otherwise inherit that subscript.
                if _vert_align(previous.style) == _vert_align(token.style):
                    result[-1] = Token(previous.text + token.text, previous.start, token.end, previous.style)
                else:
                    result.append(token)
            else:
                result.append(token)
    return result


def _events(paragraph: etree._Element, *, atomic_math: bool = False) -> list[Event]:
    tags = {
        f"{{{W}}}commentRangeStart": "start",
        f"{{{W}}}commentRangeEnd": "end",
        f"{{{W}}}commentReference": "reference",
        f"{{{W}}}bookmarkStart": "start",
        f"{{{W}}}bookmarkEnd": "end",
    }
    events: list[Event] = []
    offset = 0
    roots = _atomic_roots(paragraph) if atomic_math else []
    root_set = set(roots)

    def walk(node: etree._Element) -> None:
        nonlocal offset
        if node.tag in (f"{{{W}}}del", f"{{{W}}}moveFrom"):
            return
        if atomic_math and node in root_set:
            offset += 1
            return
        if atomic_math:
            ancestor = node.getparent()
            while ancestor is not None and ancestor is not paragraph:
                if ancestor in root_set:
                    return
                ancestor = ancestor.getparent()
        if node.tag in tags:
            owner = node.getparent() if tags[node.tag] == "reference" else node
            events.append(Event(tags[node.tag], offset, len(events), copy.deepcopy(owner)))
            return
        if node.tag in (f"{{{W}}}t", f"{{{W}}}delText", f"{{{M}}}t"):
            offset += len(node.text or "")
            return
        if node.tag in (f"{{{W}}}tab", f"{{{W}}}br", f"{{{W}}}cr"):
            offset += 1
            return
        for child in node:
            walk(child)

    walk(paragraph)
    return events


_FIELD_LOCAL_NAMES = frozenset({"fldChar", "instrText"})


def _only_internal_hyperlink_fields(paragraph: etree._Element) -> bool:
    """True when every field in the paragraph is an internal ``HYPERLINK \\l`` link.

    Word saves a reviewed document's citation links as field codes, while the
    generated document uses ``w:hyperlink`` wrappers. Such a field carries no
    layout of its own, so it must not force a whole-paragraph replacement.
    """
    instructions = [node.text or "" for node in paragraph.iter(f"{{{W}}}instrText")]
    if not instructions:
        return False
    return all(re.match(r"\s*HYPERLINK\s+\\l\s", text) for text in instructions)


def _needs_passthrough(paragraph: etree._Element) -> bool:
    """Identify paragraphs whose layout-bearing XML must remain intact."""
    fields_are_links = _only_internal_hyperlink_fields(paragraph)
    atomic = set(_atomic_roots(paragraph))
    for node in paragraph.iter():
        if node in atomic:
            continue
        local = etree.QName(node).localname
        if (
            local in PASSTHROUGH_LOCAL_NAMES
            and not (fields_are_links and local in _FIELD_LOCAL_NAMES)
        ):
            return True
        if node.tag == f"{{{W}}}br" and node.get(f"{{{W}}}type") in ("page", "column"):
            return True
    return False


def _run(token: Token, deleted: bool = False) -> etree._Element:
    run = etree.Element(f"{{{W}}}r")
    if token.style.rpr is not None:
        run.append(copy.deepcopy(token.style.rpr))
    if token.text == "\t":
        etree.SubElement(run, f"{{{W}}}tab")
        return run
    if token.text == "\n":
        etree.SubElement(run, f"{{{W}}}br")
        return run
    text = etree.SubElement(run, f"{{{W}}}{'delText' if deleted else 't'}")
    if token.text[:1].isspace() or token.text[-1:].isspace():
        text.set(f"{{{XML}}}space", "preserve")
    text.text = token.text
    return run


def _materialize(token: Token, *, deleted: bool = False) -> etree._Element:
    node = _run(token, deleted=deleted)
    if token.style.revision is not None and not deleted:
        wrapper = copy.deepcopy(token.style.revision)
        wrapper.append(node)
        return wrapper
    return node


def _revision(kind: str, tokens: list[Token], context: Context) -> etree._Element:
    wrapper = etree.Element(f"{{{W}}}{kind}", attrib=context.attrs())
    for token in tokens:
        wrapper.append(_materialize(token, deleted=kind == "del"))
    return wrapper


def _emit_link(token: Token, kind: str | None) -> tuple[tuple[str, str], ...] | None:
    link = token.style.link
    if link is None:
        return None
    # Deleted text is copied from the reviewed package. An r:id on that
    # hyperlink points at the baseline relationships, not the package being
    # written, so keep the run formatting and drop the relationship.
    if kind == "del" and any(key == f"{{{R}}}id" for key, _value in link):
        return None
    return link


def _append_tracked(
    nodes: list[etree._Element],
    tokens: list[Token],
    kind: str | None,
    context: Context,
    boundary: dict[int, int],
    index0: int | None,
) -> None:
    """Append runs, grouping consecutive tokens that share one hyperlink."""
    index = 0
    while index < len(tokens):
        link = _emit_link(tokens[index], kind)
        end = index + 1
        if link is not None:
            while end < len(tokens) and _emit_link(tokens[end], kind) == link:
                end += 1
        else:
            while end < len(tokens) and _emit_link(tokens[end], kind) is None:
                end += 1
        group = tokens[index:end]
        if link is None and kind is None:
            for offset, token in enumerate(group):
                if index0 is not None:
                    boundary.setdefault(index0 + index + offset, len(nodes))
                nodes.append(_run(token))
                if index0 is not None:
                    boundary[index0 + index + offset + 1] = len(nodes)
            index = end
            continue
        if index0 is not None:
            for offset in range(index, end):
                boundary.setdefault(index0 + offset, len(nodes))
        if link is None:
            nodes.extend(
                [_run(token) for token in group]
                if kind is None
                else [_revision(kind, group, context)]
            )
        else:
            hyperlink = etree.Element(f"{{{W}}}hyperlink")
            for key, value in link:
                hyperlink.set(key, value)
            if kind is None:
                # An ordinary hyperlink remains a direct paragraph child.
                # Tracked hyperlinks are handled below so Word/WPS sees the
                # revision as the outer wrapper.
                for token in group:
                    hyperlink.append(_run(token))
                nodes.append(hyperlink)
            else:
                # Word accepts a revision around a hyperlink, while several
                # readers (notably WPS) hide a link when the ``w:ins``/``w:del``
                # marker is nested inside ``w:hyperlink``.  Keep one native
                # revision wrapper and put the relationship-bearing hyperlink
                # inside it.
                revision = etree.Element(f"{{{W}}}{kind}", attrib=context.attrs())
                for token in group:
                    # The outer marker is the only revision shell allowed in
                    # this branch; an accepted current package has no stale
                    # insertion wrappers to preserve here.
                    hyperlink.append(_run(token, deleted=kind == "del"))
                revision.append(hyperlink)
                nodes.append(revision)
        if index0 is not None:
            boundary[index0 + end] = len(nodes)
        index = end


def _atomic_token_map(
    paragraph: etree._Element,
    registry: _AtomicRegistry | None = None,
) -> dict[str, etree._Element]:
    registry = registry or _AtomicRegistry()
    return {
        _atomic_token(root, registry): root
        for root in _atomic_roots(paragraph)
    }


def _replace_atomic_tokens(
    nodes: list[etree._Element],
    base_atomic: dict[str, etree._Element],
    current_atomic: dict[str, etree._Element],
    context: Context,
) -> None:
    """Replace private tokens with their original OMML/drawing objects."""
    for parent in list(nodes):
        for child in list(parent.iter()):
            if child.tag not in (f"{{{W}}}t", f"{{{W}}}delText"):
                continue
            token = child.text or ""
            root = current_atomic.get(token)
            if root is None:
                root = base_atomic.get(token)
            if root is None:
                continue
            run = child.getparent()
            if run is None or run.tag != f"{{{W}}}r":
                continue
            revision = run.getparent()
            kind: str | None = None
            while revision is not None:
                local = etree.QName(revision).localname
                if local in ("del", "moveFrom"):
                    kind = "del"
                    break
                if local in ("ins", "moveTo"):
                    kind = "ins"
                    break
                revision = revision.getparent()
            replacement = copy.deepcopy(root)
            is_drawing = etree.QName(root).namespace == W and etree.QName(root).localname == "drawing"
            if kind == "del" and not is_drawing:
                _mark_math_structures(replacement, "del", context)
            owner = run.getparent()
            if owner is None:
                try:
                    position = nodes.index(parent)
                except ValueError:
                    continue
                if is_drawing:
                    run.remove(child)
                    run.insert(0, replacement)
                else:
                    nodes[position] = replacement
            else:
                if is_drawing:
                    owner_run = run
                    child_position = owner_run.index(child)
                    owner_run.remove(child)
                    owner_run.insert(child_position, replacement)
                else:
                    position = owner.index(run)
                    owner.remove(run)
                    owner.insert(position, replacement)


def _comment_event_id(event: Event) -> str | None:
    element = event.element
    if element.tag in (f"{{{W}}}commentRangeStart", f"{{{W}}}commentRangeEnd"):
        return element.get(f"{{{W}}}id")
    reference = element if element.tag == f"{{{W}}}commentReference" else element.find("./w:commentReference", NS)
    return reference.get(f"{{{W}}}id") if reference is not None else None


def _comment_signature(events: list[Event]) -> list[tuple[str, str | None, int]]:
    return [(event.kind, _comment_event_id(event), event.offset) for event in events if _comment_event_id(event)]


def _merge_paragraph(
    base: etree._Element,
    current: etree._Element,
    context: Context,
    *,
    preserve_base_revisions: bool = False,
) -> etree._Element:
    atomic_math = bool(_atomic_roots(base) or _atomic_roots(current))
    atomic_registry = _AtomicRegistry() if atomic_math else None
    base_atomic = _atomic_token_map(base, atomic_registry) if atomic_registry else {}
    current_atomic = _atomic_token_map(current, atomic_registry) if atomic_registry else {}
    base_text, base_spans = _segments(
        base, "final", atomic_math=atomic_math, atomic_registry=atomic_registry
    )
    current_text, current_spans = _segments(
        current, "final", atomic_math=atomic_math, atomic_registry=atomic_registry
    )
    events = _events(base, atomic_math=atomic_math)
    # The current paragraph decides where its comments are anchored; the
    # baseline only supplies anchors for comments the current text lacks.
    current_comments = [
        event for event in _events(current, atomic_math=atomic_math) if _comment_event_id(event)
    ]
    current_ids = {_comment_event_id(event) for event in current_comments}
    comments_moved = _comment_signature(events) != _comment_signature(current_comments)
    events = [event for event in events if _comment_event_id(event) not in current_ids]
    base_has_revisions = preserve_base_revisions and _has_revisions(base)
    # Unchanged final text keeps the reviewed w:ins/w:del author, date, and
    # boundaries. Rebuilding the paragraph would drop metadata deletions such
    # as a removed corresponding-author mark or email.
    if base_has_revisions and base_text == current_text and not comments_moved and not (
        _needs_passthrough(base) or _needs_passthrough(current)
    ):
        result = copy.deepcopy(base)
        current_ppr = current.find("./w:pPr", NS)
        old_ppr = result.find("./w:pPr", NS)
        if current_ppr is not None:
            if old_ppr is not None:
                result.replace(old_ppr, copy.deepcopy(current_ppr))
            else:
                result.insert(0, copy.deepcopy(current_ppr))
        elif old_ppr is not None:
            result.remove(old_ppr)
        return result
    # Preserve structurally complex paragraphs as complete current-package XML.
    # Character-level redlining would otherwise discard layout controls that
    # have no w:t representation. Review comments remain available by carrying
    # their anchors onto the preserved paragraph.
    if _needs_passthrough(base) or _needs_passthrough(current):
        return _carry_comment_markers(base, current, current_ids) if events else copy.deepcopy(current)
    # Identical final text is not a content edit. Re-rendered Markdown often
    # splits the same words into different runs (for example around bold
    # figure references, bookmarks, or subscript spans); diffing those runs
    # creates false deletions/insertions such as ``multi-ionicmulti-ionic`` in
    # Word's All Markup view. Keep the reviewed baseline paragraph intact so
    # only semantic text changes become revisions. Layout-bearing paragraphs
    # are handled by the passthrough branch above.
    if base_text == current_text and not comments_moved:
        return copy.deepcopy(base)
    # Closing punctuation stays glued to the preceding token so an unchanged
    # mark does not become its own revision run. An edit that starts or ends
    # on that mark must not take the mark with it: otherwise inserting text
    # before ")" or "）" deletes the original punctuation and inserts a copy.
    # Every insert, delete, and replacement edge is such a boundary, including
    # when the paragraph also contains a drawing or more than one edit.
    base_glue_breaks: set[int] = set()
    current_glue_breaks: set[int] = set()
    if not base_has_revisions and base_text != current_text:
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
            None, base_text, current_text, autojunk=False
        ).get_opcodes():
            if tag == "equal":
                continue
            base_glue_breaks.update((i1, i2))
            current_glue_breaks.update((j1, j2))
    base_tokens = _tokenize(
        base_text, base_spans, {event.offset for event in events}, glue_breaks=base_glue_breaks
    )
    current_tokens = _tokenize(
        current_text, current_spans, {event.offset for event in current_comments},
        glue_breaks=current_glue_breaks,
    )
    current_index = {0: 0}
    for index, token in enumerate(current_tokens, 1):
        current_index[token.end] = index
    cuts = sorted({current_index.get(event.offset, 0) for event in current_comments})
    current_boundary: dict[int, int] = {}

    def emit_current(j1: int, j2: int, kind: str | None, i1: int | None) -> None:
        edges = [j1, *(cut for cut in cuts if j1 < cut < j2), j2]
        for start, end in zip(edges, edges[1:]):
            current_boundary.setdefault(start, len(nodes))
            index0 = None if i1 is None else i1 + start - j1
            _append_tracked(nodes, current_tokens[start:end], kind, context, boundary, index0)
            current_boundary[end] = len(nodes)

    matcher = difflib.SequenceMatcher(
        None, [t.text for t in base_tokens], [t.text for t in current_tokens], autojunk=False
    )
    nodes: list[etree._Element] = []
    boundary: dict[int, int] = {0: 0}
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        boundary.setdefault(i1, len(nodes))
        if tag == "equal":
            if base_has_revisions:
                for offset, token in enumerate(current_tokens[j1:j2], i1):
                    current_boundary.setdefault(j1 + offset - i1, len(nodes))
                    boundary.setdefault(offset, len(nodes))
                    base_token = base_tokens[offset] if offset < len(base_tokens) else None
                    if base_token is not None:
                        nodes.append(_materialize(base_token))
                    else:
                        nodes.append(_run(token))
                    boundary[offset + 1] = len(nodes)
                    current_boundary[j1 + offset - i1 + 1] = len(nodes)
            else:
                emit_current(j1, j2, None, i1)
        elif tag == "delete":
            current_boundary.setdefault(j1, len(nodes))
            _append_tracked(nodes, base_tokens[i1:i2], "del", context, boundary, i1)
        elif tag == "insert":
            emit_current(j1, j2, "ins", None)
        else:
            _append_tracked(nodes, base_tokens[i1:i2], "del", context, boundary, i1)
            emit_current(j1, j2, "ins", None)
        boundary[i2] = len(nodes)
    offset_map = {0: 0}
    for index, token in enumerate(base_tokens, 1):
        offset_map[token.end] = index
    placed: dict[int, list[Event]] = {}
    for event in events:
        token_boundary = offset_map.get(event.offset, 0)
        placed.setdefault(boundary.get(token_boundary, len(nodes)), []).append(event)
    for event in current_comments:
        position = current_boundary.get(current_index.get(event.offset, 0), len(nodes))
        placed.setdefault(position, []).append(event)
    if base_has_revisions:
        for offset, revision in _hidden_revision_nodes(base):
            token_boundary = offset_map.get(offset, 0)
            placed.setdefault(boundary.get(token_boundary, len(nodes)), []).append(
                Event("baseline-revision", offset, -1, revision)
            )
    if atomic_math:
        _replace_atomic_tokens(nodes, base_atomic, current_atomic, context)
    result = etree.Element(f"{{{W}}}p", nsmap=current.nsmap)
    ppr = current.find("./w:pPr", NS)
    ppr_from_current = ppr is not None
    if ppr is None:
        ppr = base.find("./w:pPr", NS)
    if ppr is not None:
        copied_ppr = copy.deepcopy(ppr)
        # Relationship ids are package-local. A section definition copied from
        # the reviewed package can therefore point to an unrelated part in the
        # newly generated package and make Word reject the document. Section
        # definitions originating in the current package are safe and must
        # remain, because they carry the intermediate section break.
        if not ppr_from_current:
            for sectpr in copied_ppr.findall("./w:sectPr", NS):
                copied_ppr.remove(sectpr)
        result.append(copied_ppr)
    for position in range(len(nodes) + 1):
        for event in sorted(placed.get(position, []), key=lambda item: item.order):
            result.append(copy.deepcopy(event.element))
        if position < len(nodes):
            result.append(nodes[position])
    return result


def _append_block(children: list[etree._Element], element: etree._Element, companion: etree._Element | None) -> None:
    children.append(element)
    if companion is not None:
        children.append(companion)


def _drop_complex_field_codes(element: etree._Element) -> None:
    """Keep a deleted field's visible text and drop its field codes.

    A hyperlink field is several runs (begin, instruction, separate, result,
    end). Wrapping each run in its own ``w:del`` makes Word report the file
    as unreadable. The result text is what the deletion needs to show.
    """
    for run in list(element.findall(".//w:r", NS)):
        if run.find("./w:fldChar", NS) is not None or run.find("./w:instrText", NS) is not None:
            parent = run.getparent()
            if parent is not None:
                parent.remove(run)


def _mark_deleted_runs(element: etree._Element, context: Context) -> None:
    """Mark surviving runs deleted without pulling hyperlinks inside ``w:del``."""
    for child in list(element):
        local = etree.QName(child).localname
        if local in ("pPr", "del", "moveFrom"):
            continue
        if local == "r":
            for text in child.iter(f"{{{W}}}t"):
                text.tag = f"{{{W}}}delText"
            parent = child.getparent()
            if parent is None:
                continue
            index = parent.index(child)
            parent.remove(child)
            wrapper = etree.Element(f"{{{W}}}del", attrib=context.attrs())
            wrapper.append(child)
            parent.insert(index, wrapper)
            continue
        if local == "hyperlink":
            # A revision marker nested inside ``w:hyperlink`` is ignored by
            # WPS (and can make Word repair the package).  Move the marker
            # around the complete relationship-bearing hyperlink instead.
            parent = child.getparent()
            if parent is None:
                continue
            for text in child.iter(f"{{{W}}}t"):
                text.tag = f"{{{W}}}delText"
            index = parent.index(child)
            parent.remove(child)
            wrapper = etree.Element(f"{{{W}}}del", attrib=context.attrs())
            wrapper.append(child)
            parent.insert(index, wrapper)
            continue
        if len(child):
            _mark_deleted_runs(child, context)


_MATH_STRUCTURES = {
    "f", "sSub", "sSup", "sSubSup", "nary", "d", "rad", "acc", "bar", "func",
    "eqArr", "m", "limLow", "limUpp", "groupChr", "box", "borderBox", "sPre", "phant",
}


def _mark_math_structures(element: etree._Element, kind: str, context: Context) -> None:
    """Hide empty math slots when only the text of an equation is revised."""
    tag = "del" if kind == "del" else "ins"
    for node in element.iter():
        if etree.QName(node).localname not in _MATH_STRUCTURES:
            continue
        if etree.QName(node).namespace != M:
            continue
        props_tag = f"{{{M}}}{etree.QName(node).localname}Pr"
        props = node.find(props_tag)
        if props is None:
            props = etree.Element(props_tag)
            node.insert(0, props)
        ctrl = props.find(f"{{{M}}}ctrlPr")
        if ctrl is None:
            ctrl = etree.SubElement(props, f"{{{M}}}ctrlPr")
        rpr = ctrl.find(f"{{{W}}}rPr")
        if rpr is None:
            rpr = etree.SubElement(ctrl, f"{{{W}}}rPr")
        if rpr.find(f"{{{W}}}{tag}") is None:
            rpr.insert(0, etree.Element(f"{{{W}}}{tag}", attrib=context.attrs()))


def _mark_paragraph(
    paragraph: etree._Element, kind: str, context: Context
) -> etree._Element:
    if kind == "del":
        # A paragraph-level deletion marker hides the paragraph in the final
        # view.  Keep the original runs in place so Word's original view can
        # still show the deleted paragraph; diffing against an empty paragraph
        # would otherwise discard those runs entirely.
        result = copy.deepcopy(paragraph)
        result_ppr = result.find("./w:pPr", NS)
        if result_ppr is None:
            result_ppr = etree.Element(f"{{{W}}}pPr")
            result.insert(0, result_ppr)
        rpr = result_ppr.find("./w:rPr", NS)
        if rpr is None:
            rpr = etree.SubElement(result_ppr, f"{{{W}}}rPr")
        rpr.insert(0, etree.Element(f"{{{W}}}del", attrib=context.attrs()))
        # Word still applies w:sectPr on paragraph-mark deletions for live layout
        # while revisions are shown. Drop section properties from deleted
        # paragraphs so column breaks come only from surviving current content
        # (and the final body sectPr), not from baseline-only deletion markup.
        for sectpr in list(result_ppr.findall("./w:sectPr", NS)):
            result_ppr.remove(sectpr)
        # A paragraph-mark deletion does not hide drawings. Word keeps rendering
        # the old figure beside the inserted replacement, so drop the picture
        # from the deleted paragraph and leave the deletion on the paragraph mark.
        for drawing in list(result.findall(".//w:drawing", NS)):
            parent = drawing.getparent()
            if parent is not None:
                parent.remove(drawing)
        for pict in list(result.findall(".//w:pict", NS)):
            parent = pict.getparent()
            if parent is not None:
                parent.remove(pict)
        _drop_complex_field_codes(result)
        # The paragraph-mark marker only joins this paragraph into the next
        # one when the revision is accepted. The runs themselves stay live
        # unless they are wrapped in w:del.
        _mark_deleted_runs(result, context)
        _mark_math_structures(result, "del", context)
        return result
    result = copy.deepcopy(paragraph)
    ppr = result.find("./w:pPr", NS)
    if ppr is None:
        ppr = etree.Element(f"{{{W}}}pPr")
        result.insert(0, ppr)
    rpr = ppr.find("./w:rPr", NS)
    if rpr is None:
        rpr = etree.SubElement(ppr, f"{{{W}}}rPr")
    rpr.insert(0, etree.Element(f"{{{W}}}ins", attrib=context.attrs()))
    children = [child for child in result if child.tag != f"{{{W}}}pPr"]
    for child in children:
        result.remove(child)
    wrapper = etree.Element(f"{{{W}}}ins", attrib=context.attrs())
    for child in children:
        wrapper.append(child)
    result.append(wrapper)
    _mark_math_structures(result, "ins", context)
    return result


def _mark_table(table: etree._Element, kind: str, context: Context) -> etree._Element:
    """Track a whole table through native Word row insertions or deletions."""
    result = copy.deepcopy(table)
    for row in result.findall("./w:tr", NS):
        properties = row.find("./w:trPr", NS)
        if properties is None:
            properties = etree.Element(f"{{{W}}}trPr")
            row.insert(0, properties)
        properties.append(etree.Element(f"{{{W}}}{kind}", attrib=context.attrs()))
    return result


def _base_relationships(base_package: Package, current_package: Package):
    """Copy relationships referenced by deleted baseline paragraphs into the output."""
    rel_name = "word/_rels/document.xml.rels"
    original = base_package.xml(rel_name)
    current = current_package.xml(rel_name)
    # Deleted baseline drawings may reference media formats that are absent
    # from the freshly rendered package (for example TIFF images).  When the
    # media part is carried into the redline package, carry its content-type
    # declaration as well so the resulting DOCX remains a valid OPC package.
    base_content_types = base_package.xml("[Content_Types].xml")
    current_content_types = current_package.xml("[Content_Types].xml")
    content_type_defaults = {
        node.get("Extension", "").lower(): node.get("ContentType", "")
        for node in current_content_types.findall(f"{{{CONTENT_TYPES}}}Default")
    }
    content_type_overrides = {
        node.get("PartName", ""): node.get("ContentType", "")
        for node in current_content_types.findall(f"{{{CONTENT_TYPES}}}Override")
    }

    def ensure_media_content_type(target: str) -> None:
        part_name = "/" + target.replace("\\", "/")
        suffix = posixpath.splitext(part_name)[1].lstrip(".").lower()
        if suffix in content_type_defaults or part_name in content_type_overrides:
            return
        base_part_name = part_name.replace("/redline_base_", "/image", 1)
        base_override = next(
            (
                node
                for node in base_content_types.findall(f"{{{CONTENT_TYPES}}}Override")
                if node.get("PartName", "").lower() == base_part_name.lower()
            ),
            None,
        )
        if base_override is not None:
            current_content_types.append(copy.deepcopy(base_override))
            current_content_types[-1].set("PartName", part_name)
            content_type_overrides[part_name] = base_override.get("ContentType", "")
            return
        base_default = next(
            (
                node
                for node in base_content_types.findall(f"{{{CONTENT_TYPES}}}Default")
                if node.get("Extension", "").lower() == suffix
            ),
            None,
        )
        if base_default is not None:
            current_content_types.append(copy.deepcopy(base_default))
            content_type_defaults[suffix] = base_default.get("ContentType", "")
    sources = {rel.get("Id"): rel for rel in original}
    current_sources = {rel.get("Id"): rel for rel in current}
    used = {rel.get("Id") for rel in current}
    # Maps baseline rId -> new rId, or None when the target was intentionally dropped.
    copied: dict[str, str | None] = {}
    # Relationships and media parts introduced for baseline drawings. Parts the
    # rendered document never references are removed again in ``save``.
    added_relationships: list[tuple[str, str | None]] = []

    def fresh_id() -> tuple[int, str]:
        number = 1
        while f"rId{number}" in used:
            number += 1
        new_id = f"rId{number}"
        used.add(new_id)
        return number, new_id

    def map_relationship(old_id: str) -> str | None:
        rel = copy.deepcopy(sources[old_id])
        existing = current_sources.get(old_id)
        target = posixpath.normpath(posixpath.join("word", rel.get("Target", "")))
        if (
            existing is not None
            and all(existing.get(key) == rel.get(key) for key in ("Type", "Target", "TargetMode"))
            and target.startswith("word/media/")
            and target in base_package.parts
            and base_package.parts[target] == current_package.parts.get(target)
        ):
            return old_id
        if rel.get("TargetMode") != "External":
            # Only media payloads can be safely re-homed into the current
            # package. Header/footer/other part refs from deleted baseline
            # runs are dropped so redline can finish (AML baselines may cite
            # word/header*.xml). Never leave the reference element without
            # r:id — Word refuses to open sectPr header/footer refs that lack
            # the attribute.
            if not target.startswith("word/media/") or target not in base_package.parts:
                return None
            number, new_id = fresh_id()
            rel.set("Id", new_id)
            suffix = posixpath.splitext(target)[1]
            new_target = f"media/redline_base_{number}{suffix}"
            part = f"word/{new_target}"
            current_package.parts[part] = base_package.parts[target]
            ensure_media_content_type(part)
            rel.set("Target", new_target)
            current.append(rel)
            added_relationships.append((new_id, part))
            return new_id
        _number, new_id = fresh_id()
        rel.set("Id", new_id)
        current.append(rel)
        added_relationships.append((new_id, None))
        return new_id

    def carry(paragraph: etree._Element) -> etree._Element:
        result = copy.deepcopy(paragraph)
        drop: list[etree._Element] = []
        for node in result.iter():
            for attr in (f"{{{R}}}id", f"{{{R}}}embed", f"{{{R}}}link"):
                old_id = node.get(attr)
                if old_id is None:
                    continue
                if old_id not in sources:
                    raise ValueError(f"Missing baseline relationship: {old_id}")
                if old_id not in copied:
                    copied[old_id] = map_relationship(old_id)
                mapped = copied[old_id]
                if mapped is None:
                    node.attrib.pop(attr, None)
                    if etree.QName(node).localname in ("headerReference", "footerReference"):
                        drop.append(node)
                    continue
                node.set(attr, mapped)
        for node in drop:
            parent = node.getparent()
            if parent is not None:
                parent.remove(node)
        return result

    def save() -> None:
        if "word/document.xml" in current_package.parts:
            document = current_package.xml("word/document.xml")
            referenced: set[str] = set()
            for node in document.iter():
                for attr in (f"{{{R}}}id", f"{{{R}}}embed", f"{{{R}}}link"):
                    value = node.get(attr)
                    if value:
                        referenced.add(value)
            for rid, part in added_relationships:
                if rid in referenced:
                    continue
                for rel in list(current):
                    if rel.get("Id") == rid:
                        current.remove(rel)
                if part is None:
                    continue
                current_package.parts.pop(part, None)
                part_name = "/" + part.replace("\\", "/")
                for override in list(current_content_types.findall(f"{{{CONTENT_TYPES}}}Override")):
                    if override.get("PartName") == part_name:
                        current_content_types.remove(override)
                        content_type_overrides.pop(part_name, None)
        current_package.set_xml(rel_name, current)
        current_package.set_xml("[Content_Types].xml", current_content_types)

    return carry, save


def _carry_if_drawing(element: etree._Element, carry_base) -> etree._Element:
    """Remap package-local relationships when baseline XML keeps a drawing."""
    if element.find(".//w:drawing", NS) is None:
        return element
    return carry_base(element)


def _drawing_payloads(paragraph: etree._Element, package: Package) -> list[bytes]:
    rels = {rel.get("Id"): rel for rel in package.xml("word/_rels/document.xml.rels")}
    result = []
    for node in paragraph.findall(".//a:blip", {"a": A}):
        rel = rels.get(node.get(f"{{{R}}}embed"))
        if rel is not None and rel.get("TargetMode") != "External":
            target = posixpath.normpath(posixpath.join("word", rel.get("Target", "")))
            result.append(package.parts[target])
    return result


def _table_is_deleted(table: etree._Element) -> bool:
    rows = table.findall("./w:tr", NS)
    return bool(rows) and all(row.find("./w:trPr/w:del", NS) is not None for row in rows)


def _uncommented_drawing(paragraph: etree._Element) -> etree._Element:
    """Prepare a drawing for revision markup without tracking the review itself."""
    result = copy.deepcopy(paragraph)
    for local in _COMMENT_MARKERS:
        for marker in list(result.iter(f"{{{W}}}{local}")):
            parent = marker.getparent()
            parent.remove(marker)
            if parent.tag == f"{{{W}}}r" and all(c.tag == f"{{{W}}}rPr" for c in parent):
                parent.getparent().remove(parent)
    return result


def _carry_drawing_anchors(base: etree._Element, current: etree._Element) -> etree._Element:
    """Keep both point and range comments on the same side of the image."""
    result = copy.deepcopy(current)
    existing = _comment_counts(current)
    insert_at = 1 if len(result) and result[0].tag == f"{{{W}}}pPr" else 0
    after = False
    for child in base:
        if child.find(".//w:drawing", NS) is not None:
            after = True
        for event in _events(child):
            identifier = _comment_event_id(event)
            if identifier is None or identifier in existing:
                continue
            if after:
                result.append(event.element)
            else:
                result.insert(insert_at, event.element)
                insert_at += 1
    return result


def _carry_comment_markers(
    base: etree._Element, current: etree._Element, skip: set[str] | frozenset[str] = frozenset()
) -> etree._Element:
    """Attach comment anchors from a non-text paragraph to its current drawing."""
    result = copy.deepcopy(current)
    events = [event for event in _events(base) if _comment_event_id(event) not in skip]
    if not events:
        return result
    insert_at = 1 if len(result) and result[0].tag == f"{{{W}}}pPr" else 0
    starts = [copy.deepcopy(event.element) for event in events if event.kind == "start"]
    endings = [copy.deepcopy(event.element) for event in events if event.kind != "start"]
    for element in reversed(starts):
        result.insert(insert_at, element)
    for element in endings:
        result.append(element)
    return result


def _row_revision(row: etree._Element, kind: str, context: Context) -> etree._Element:
    """Mark a table row with a valid Word row-level revision property."""
    result = copy.deepcopy(row)
    tr_pr = result.find("./w:trPr", NS)
    if tr_pr is None:
        tr_pr = etree.Element(f"{{{W}}}trPr")
        result.insert(0, tr_pr)
    # A row can carry at most one insertion/deletion marker in a single pass.
    for name in ("ins", "del", "moveFrom", "moveTo"):
        for marker in list(tr_pr.findall(f"./w:{name}", NS)):
            tr_pr.remove(marker)
    tr_pr.append(etree.Element(f"{{{W}}}{kind}", attrib=context.attrs()))
    return result


def _merge_row_cells(
    base_row: etree._Element,
    current_row: etree._Element,
    context: Context,
    carry_base,
    *,
    preserve_base_revisions: bool = False,
) -> etree._Element:
    """Merge corresponding cell paragraphs while retaining current row XML."""
    result = copy.deepcopy(current_row)
    base_cells = base_row.findall("./w:tc", NS)
    current_cells = result.findall("./w:tc", NS)
    if len(base_cells) != len(current_cells):
        return result
    for base_cell, current_cell in zip(base_cells, current_cells):
        base_paragraphs = base_cell.findall("./w:p", NS)
        current_paragraphs = current_cell.findall("./w:p", NS)
        if len(base_paragraphs) != len(current_paragraphs):
            continue
        for base_paragraph, current_paragraph in zip(base_paragraphs, current_paragraphs):
            if (visible_text(base_paragraph) != visible_text(current_paragraph) and
                    (_needs_passthrough(base_paragraph) or _needs_passthrough(current_paragraph))):
                parent = current_paragraph.getparent()
                index = parent.index(current_paragraph)
                parent.remove(current_paragraph)
                parent.insert(index, _mark_paragraph(carry_base(base_paragraph), "del", context))
                parent.insert(index + 1, _mark_paragraph(current_paragraph, "ins", context))
                continue
            merged = _merge_paragraph(
                _carry_if_drawing(base_paragraph, carry_base),
                current_paragraph,
                context,
                preserve_base_revisions=preserve_base_revisions,
            )
            current_paragraph.getparent().replace(current_paragraph, merged)
    return result


def _merge_table(
    base: etree._Element,
    current: etree._Element,
    context: Context,
    carry_base,
    *,
    preserve_base_revisions: bool = False,
) -> tuple[etree._Element, bool]:
    """Diff table rows and cell text, tracking inserted/deleted rows natively."""
    result = copy.deepcopy(current)
    base_rows = base.findall("./w:tr", NS)
    current_rows = result.findall("./w:tr", NS)
    if not base_rows or not current_rows:
        return result, False

    base_keys = [_normalize(visible_text(row)) for row in base_rows]
    current_keys = [_normalize(visible_text(row)) for row in current_rows]
    matcher = difflib.SequenceMatcher(None, base_keys, current_keys, autojunk=False)
    output_rows: list[etree._Element] = []
    row_revision = False
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for base_row, current_row in zip(base_rows[i1:i2], current_rows[j1:j2]):
                output_rows.append(
                    _merge_row_cells(
                        base_row,
                        current_row,
                        context,
                        carry_base,
                        preserve_base_revisions=preserve_base_revisions,
                    )
                )
        elif tag == "replace" and (i2 - i1) == (j2 - j1):
            # Same geometry, changed cell text: preserve row formatting and
            # expose the cell-level insertions/deletions.
            for base_row, current_row in zip(base_rows[i1:i2], current_rows[j1:j2]):
                output_rows.append(
                    _merge_row_cells(
                        base_row,
                        current_row,
                        context,
                        carry_base,
                        preserve_base_revisions=preserve_base_revisions,
                    )
                )
        else:
            for base_row in base_rows[i1:i2]:
                output_rows.append(_row_revision(_carry_if_drawing(base_row, carry_base), "del", context))
                row_revision = True
            for current_row in current_rows[j1:j2]:
                output_rows.append(_row_revision(current_row, "ins", context))
                row_revision = True

    # Replace only the row children; table properties, grid, bookmarks and
    # relationships remain sourced from the current DOCX.
    for row in result.findall("./w:tr", NS):
        result.remove(row)
    insert_at = len(result)
    for index, child in enumerate(result):
        if child.tag == f"{{{W}}}tblGrid":
            insert_at = index + 1
    for offset, row in enumerate(output_rows):
        result.insert(insert_at + offset, row)
    return result, row_revision


def _next_id(root: etree._Element) -> int:
    values: list[int] = []
    for name in REVISION_NAMES:
        for node in root.findall(f".//w:{name}", NS):
            try:
                values.append(int(node.get(f"{{{W}}}id", "-1")))
            except ValueError:
                pass
    return max(values, default=-1) + 1


def _comment_counts(root: etree._Element) -> dict[str, tuple[int, int, int]]:
    result: dict[str, list[int]] = {}
    for index, name in enumerate(("commentRangeStart", "commentRangeEnd", "commentReference")):
        for node in root.findall(f".//w:{name}", NS):
            result.setdefault(node.get(f"{{{W}}}id", ""), [0, 0, 0])[index] += 1
    return {key: tuple(value) for key, value in result.items()}


_COMMENT_MARKERS = ("commentRangeStart", "commentRangeEnd", "commentReference")


def _comment_anchor_texts(root: etree._Element) -> dict[str, set[str]]:
    """Final-view text of every paragraph that anchors each comment id."""
    result: dict[str, set[str]] = {}
    for paragraph in root.iter(f"{{{W}}}p"):
        for name in _COMMENT_MARKERS:
            for node in paragraph.iter(f"{{{W}}}{name}"):
                result.setdefault(node.get(f"{{{W}}}id", ""), set()).add(_normalize(visible_text(paragraph)))
    return result


def _drop_moved_comment_copies(
    raw: etree._Element, merged: etree._Element, current_anchors: dict[str, set[str]]
) -> None:
    """Keep the current document's anchor for a comment it moved elsewhere.

    Deleted baseline text still carries the old anchor, so a comment the
    current document re-anchored would otherwise appear twice.
    """
    wanted = _comment_counts(raw)
    for identifier, counts in _comment_counts(merged).items():
        limit = wanted.get(identifier)
        if limit is None or identifier not in current_anchors:
            continue
        if all(count <= allowed for count, allowed in zip(counts, limit)):
            continue
        for paragraph in list(merged.iter(f"{{{W}}}p")):
            if _normalize(visible_text(paragraph)) in current_anchors[identifier]:
                continue
            for name in _COMMENT_MARKERS:
                for node in list(paragraph.iter(f"{{{W}}}{name}")):
                    if node.get(f"{{{W}}}id") != identifier:
                        continue
                    owner = node.getparent() if name == "commentReference" else node
                    if name == "commentReference" and owner.tag == f"{{{W}}}r" and len(owner) > 2:
                        owner = node
                    owner.getparent().remove(owner)


def _carry_missing_comment_markers(raw: etree._Element, merged: etree._Element) -> None:
    """Carry anchors from accepted-away paragraphs to corresponding text.

    A paragraph can disappear while accepting an earlier review pass.  Word's
    comment part still contains that thread, so dropping its XML anchors makes
    the comment look orphaned. Match the old paragraph text first; if no
    corresponding visible text survives, fail closed instead of attaching the
    comment to an arbitrary paragraph (which can move it to the document cover).
    """
    wanted = _comment_counts(raw)
    present = _comment_counts(merged)
    missing_ids = {
        identifier for identifier, counts in wanted.items()
        if present.get(identifier, (0, 0, 0)) != counts
    }
    if not missing_ids:
        return
    raw_body = raw.find(".//w:body", NS)
    current_body = merged.find(".//w:body", NS)
    if raw_body is None or current_body is None:
        raise AssertionError(f"Unmatched comment anchors: {sorted(missing_ids)}")
    raw_paragraphs = list(raw_body.iter(f"{{{W}}}p"))
    # Include paragraphs nested in table cells. Comments on REF/HYPERLINK
    # fields frequently live inside a table and must follow that field's text.
    current_paragraphs = list(current_body.iter(f"{{{W}}}p"))
    if not current_paragraphs:
        raise AssertionError(f"Unmatched comment anchors: {sorted(missing_ids)}")
    targets: dict[str, etree._Element] = {}
    unmatched: list[str] = []
    for identifier in missing_ids:
        old_index = None
        old_text = ""
        for index, paragraph in enumerate(raw_paragraphs):
            if any(node.get(f"{{{W}}}id") == identifier for node in paragraph.findall(".//w:commentRangeStart", NS) + paragraph.findall(".//w:commentRangeEnd", NS) + paragraph.findall(".//w:commentReference", NS)):
                old_index, old_text = index, _normalize(visible_text(paragraph))
                break
        target = None
        if old_text:
            for paragraph in current_paragraphs:
                if _normalize(visible_text(paragraph)) == old_text:
                    target = paragraph
                    break
        if target is None:
            unmatched.append(identifier)
            continue
        targets[identifier] = target
    if unmatched:
        raise AssertionError(f"Unmatched comment anchors: {sorted(unmatched)}")
    by_kind = (("commentRangeStart", 0), ("commentRangeEnd", 1), ("commentReference", 2))
    for name, position in by_kind:
        for node in raw.findall(f".//w:{name}", NS):
            identifier = node.get(f"{{{W}}}id", "")
            if identifier not in targets:
                continue
            counts = present.get(identifier, (0, 0, 0))
            if counts[position] >= wanted.get(identifier, (0, 0, 0))[position]:
                continue
            target = targets[identifier]
            clone = copy.deepcopy(node)
            if name == "commentRangeStart":
                insert_at = 1 if target.find("./w:pPr", NS) is not None else 0
                target.insert(insert_at, clone)
            else:
                target.append(clone)
            updated = list(counts)
            updated[position] += 1
            present[identifier] = tuple(updated)


def _copy_comment_styles(base: Package, current: Package) -> None:
    """Resolve the styles used in copied comments and their document anchors."""
    key = "word/styles.xml"
    if "word/comments.xml" not in base.parts or key not in base.parts or key not in current.parts:
        return
    source, target = base.xml(key), current.xml(key)
    mapping = _style_id_crosswalk(source, target)
    comments = current.xml("word/comments.xml")
    val, style_id = f"{{{W}}}val", f"{{{W}}}styleId"
    refs = comments.xpath(".//w:pStyle | .//w:rStyle", namespaces=NS)
    pending = [node.get(val) for node in refs]
    if any(name in mapping for name in pending):
        _apply_style_crosswalk(comments, mapping)
        current.set_xml("word/comments.xml", comments)
    pending.extend(node.get(val) for node in current.xml("word/document.xml").xpath(
        ".//w:r[w:commentReference]/w:rPr/w:rStyle", namespaces=NS
    ))
    available = {node.get(style_id) for node in target.findall("w:style", NS)}
    originals = {node.get(style_id): node for node in source.findall("w:style", NS)}
    while pending:
        name = pending.pop()
        if name in available or name in mapping or name not in originals:
            continue
        style = copy.deepcopy(originals[name])
        available.add(name)
        for dep in style.xpath("./w:basedOn | ./w:link | ./w:next", namespaces=NS):
            parent = dep.get(val)
            if parent in mapping:
                dep.set(val, mapping[parent])
            else:
                pending.append(parent)
        target.append(style)
    current.set_xml(key, target)


def _copy_comment_parts(base: Package, current: Package) -> None:
    def is_review_relationship(rel_type: str, target: str = "") -> bool:
        rel_type = rel_type.lower()
        target = target.lower()
        return "comment" in rel_type or rel_type.endswith("/people") or "people.xml" in target

    for short_name in COMMENT_NAMES:
        name = f"word/{short_name}"
        if name in base.parts:
            current.parts[name] = base.parts[name]
    rel_name = "word/_rels/document.xml.rels"
    if rel_name in base.parts and rel_name in current.parts:
        base_rel = etree.fromstring(base.parts[rel_name])
        current_rel = etree.fromstring(current.parts[rel_name])
        existing_ids = {node.get("Id") for node in current_rel}
        existing_types = {node.get("Type") for node in current_rel}
        for relationship in base_rel:
            rel_type = relationship.get("Type", "")
            if not is_review_relationship(rel_type, relationship.get("Target", "")) or rel_type in existing_types:
                continue
            copied = copy.deepcopy(relationship)
            if copied.get("Id") in existing_ids:
                number = 1
                while f"rId{number}" in existing_ids:
                    number += 1
                copied.set("Id", f"rId{number}")
            existing_ids.add(copied.get("Id"))
            existing_types.add(rel_type)
            current_rel.append(copied)
        current.parts[rel_name] = etree.tostring(
            current_rel, xml_declaration=True, encoding="UTF-8", standalone=True
        )
    content_name = "[Content_Types].xml"
    if content_name in base.parts and content_name in current.parts:
        base_types = etree.fromstring(base.parts[content_name])
        current_types = etree.fromstring(current.parts[content_name])
        existing = {node.get("PartName") for node in current_types}
        for node in base_types:
            part_name = node.get("PartName", "")
            lowered = part_name.lower()
            if ("comment" in lowered or lowered.endswith("/people.xml")) and part_name not in existing:
                current_types.append(copy.deepcopy(node))
        current.parts[content_name] = etree.tostring(
            current_types, xml_declaration=True, encoding="UTF-8", standalone=True
        )


REVISION_VIEW_ATTRIBUTES = (
    ("markup", "true"),
    ("comments", "true"),
    ("insDel", "true"),
    ("formatting", "false"),
    ("inkAnnotations", "false"),
)


def _write_revision_view(root: etree._Element) -> None:
    """Display the markup area and the comment annotations in a tracked package.

    Word paints review comments in the right margin only while the markup area
    is displayed. A baseline saved with the inline view carries
    ``w:revisionView w:markup="false"``, and a package without the element
    defers to the reader's last view state, which can deliver the comments to
    the reviewing pane instead of the margin. Write the review view explicitly
    so every tracked package opens the same way.
    """

    view = root.find("./w:revisionView", NS)
    if view is None:
        view = etree.Element(f"{{{W}}}revisionView")
        # CT_Settings is an ordered sequence. revisionView belongs after
        # proofState and immediately before trackChanges.
        anchor = root.find("./w:trackRevisions", NS)
        if anchor is None:
            anchor = root.find("./w:defaultTabStop", NS)
        if anchor is not None:
            root.insert(root.index(anchor), view)
        else:
            root.append(view)
    for attribute, value in REVISION_VIEW_ATTRIBUTES:
        view.set(f"{{{W}}}{attribute}", value)


def _enable_tracking(package: Package) -> None:
    name = "word/settings.xml"
    root = package.xml(name)
    _write_revision_view(root)
    if root.find("./w:trackRevisions", NS) is None:
        marker = etree.Element(f"{{{W}}}trackRevisions")
        # CT_Settings is an ordered sequence. trackRevisions belongs after
        # proofState/revisionView and before defaultTabStop and later settings.
        default_tab = root.find("./w:defaultTabStop", NS)
        if default_tab is not None:
            root.insert(root.index(default_tab), marker)
        else:
            root.append(marker)
    package.set_xml(name, root)


def _strip_incomplete_header_footer_refs(root: etree._Element) -> None:
    """Remove header/footer references that lack r:id (Word will not open them)."""
    for local in ("headerReference", "footerReference"):
        for element in list(root.findall(f".//{{{W}}}{local}")):
            if element.get(f"{{{R}}}id"):
                continue
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)


def _bare_drawing_paragraph(paragraph: etree._Element) -> bool:
    """True when a paragraph holds one drawing and no text or extra objects."""
    drawings = paragraph.findall(".//w:drawing", NS)
    if len(drawings) != 1:
        return False
    if paragraph.findall(".//w:t", NS) or paragraph.findall(".//w:delText", NS):
        return False
    for local in ("bookmarkStart", "bookmarkEnd", "hyperlink", "fldSimple", "sectPr"):
        if paragraph.findall(f".//w:{local}", NS):
            return False
    return True


def _validate_package_relationships(package: Package) -> None:
    """Reject package-local relationship ids copied from another DOCX."""
    document = package.xml("word/document.xml")
    relationships = package.xml("word/_rels/document.xml.rels")
    by_id = {node.get("Id", ""): node.get("Type", "") for node in relationships}
    checks = (
        (f".//{{{W}}}headerReference", "header"),
        (f".//{{{W}}}footerReference", "footer"),
        (f".//{{{W}}}hyperlink", "hyperlink"),
        (f".//{{{A}}}blip", "image"),
    )
    for path, expected in checks:
        for element in document.findall(path):
            rid = element.get(f"{{{R}}}id") or element.get(f"{{{R}}}embed")
            if not rid:
                if expected in ("header", "footer"):
                    raise AssertionError(
                        f"{etree.QName(element).localname} is missing r:id"
                    )
                continue
            rel_type = by_id.get(rid, "")
            if not rel_type.endswith(f"/{expected}"):
                raise AssertionError(
                    f"Relationship {rid!r} used by {etree.QName(element).localname} "
                    f"has type {rel_type!r}, expected {expected!r}"
                )


def _validate_tracking_position(package: Package) -> None:
    settings = package.xml("word/settings.xml")
    names = [etree.QName(child).localname for child in settings]
    index = names.index("trackRevisions")
    if "defaultTabStop" in names and index > names.index("defaultTabStop"):
        raise AssertionError("trackRevisions is out of order in word/settings.xml")
    for earlier in ("zoom", "proofState", "revisionView"):
        if earlier in names and index < names.index(earlier):
            raise AssertionError("trackRevisions is out of order in word/settings.xml")
    view = settings.find("./w:revisionView", NS)
    if view is None or view.get(f"{{{W}}}markup") != "true":
        raise AssertionError("word/settings.xml must display the markup area")


def _final_blocks(root: etree._Element) -> list[str]:
    body = root.find(".//w:body", NS)
    if body is None:
        return []
    result: list[str] = []
    for element in body:
        if element.tag not in (f"{{{W}}}p", f"{{{W}}}tbl"):
            continue
        if element.tag == f"{{{W}}}p" and element.find("./w:pPr/w:rPr/w:del", NS) is not None:
            continue
        if element.tag == f"{{{W}}}tbl" and _table_is_deleted(element):
            continue
        result.append(visible_text(element, "final"))
    return result


def _xml_signature(element: etree._Element) -> tuple:
    """Return a prefix-independent structural signature for an OOXML node."""
    name = etree.QName(element).localname
    attrs = tuple(sorted((etree.QName(key).localname, value) for key, value in element.attrib.items()))
    return name, attrs, tuple(_xml_signature(child) for child in element)


def _final_special_structure(root: etree._Element) -> list[tuple]:
    """Capture final-view controls whose layout effect is absent from text."""
    body = root.find(".//w:body", NS)
    if body is None:
        return []
    result: list[tuple] = []

    def walk(node: etree._Element, hidden: bool, items: list[tuple]) -> None:
        if node.tag in (f"{{{W}}}del", f"{{{W}}}moveFrom"):
            hidden = True
        elif node.tag in (f"{{{W}}}ins", f"{{{W}}}moveTo"):
            hidden = False
        elif node.tag == f"{{{W}}}tr":
            tr_pr = node.find("./w:trPr", NS)
            if tr_pr is not None and tr_pr.find("./w:del", NS) is not None:
                hidden = True
        if hidden:
            return
        local = etree.QName(node).localname
        if node.tag == f"{{{W}}}sectPr":
            items.append(("sectPr", _xml_signature(node)))
            return
        if node.tag in (f"{{{W}}}br", f"{{{W}}}cr", f"{{{W}}}tab"):
            attrs = tuple(
                sorted((etree.QName(key).localname, value) for key, value in node.attrib.items())
            )
            items.append((local, attrs))
            return
        if local == "drawing":
            items.append(("drawing",))
            return
        for child in node:
            walk(child, hidden, items)

    for block in body:
        if block.tag == f"{{{W}}}sectPr":
            continue
        if block.tag == f"{{{W}}}p" and block.find("./w:pPr/w:rPr/w:del", NS) is not None:
            continue
        if block.tag == f"{{{W}}}tbl" and _table_is_deleted(block):
            continue
        items: list[tuple] = []
        walk(block, False, items)
        # Empty paragraphs carry no controls whose accepted-view identity can
        # be audited here.  Redline alignment may legitimately retain a blank
        # paragraph around a moved figure or section break, so compare only
        # paragraphs that actually contain a drawing, break, tab, or section
        # definition.
        if items:
            result.append(tuple(items))
    body_section = body.find("./w:sectPr", NS)
    result.append(("bodySectPr", _xml_signature(body_section) if body_section is not None else None))
    return result


def _park_comment_markers(source: etree._Element, host: etree._Element, position: int) -> None:
    """Move comment anchors out of content that acceptance is about to drop."""
    markers = [
        node
        for name in _COMMENT_MARKERS
        for node in list(source.iter(f"{{{W}}}{name}"))
    ]
    for node in markers:
        parent = node.getparent()
        if parent is not None:
            parent.remove(node)
        if etree.QName(node).localname == "commentReference":
            run = etree.Element(f"{{{W}}}r")
            run.append(node)
            host.insert(position, run)
        else:
            host.insert(position, node)
        position += 1


def _accepted_revision_view(root: etree._Element) -> etree._Element:
    """Return a comment-preserving copy with all earlier revisions accepted.

    A reviewed baseline may itself contain tracked changes. Diffing its raw
    revision tree can align deleted cover metadata with similarly worded body
    paragraphs and leak stale deletion text into the next redline. The next
    comparison must therefore start from the baseline's accepted view while
    retaining comment anchors and the separate comment parts.
    """
    result = copy.deepcopy(root)

    # Word tracks whole-table changes by marking each row. Removing the last
    # deleted row also removes its now-empty table from the accepted view.
    for table in list(result.findall(".//w:tbl", NS)):
        for row in list(table.findall("./w:tr", NS)):
            if row.find("./w:trPr/w:del", NS) is not None:
                table.remove(row)
        if not table.findall("./w:tr", NS):
            parent = table.getparent()
            if parent is not None:
                parent.remove(table)

    # Paragraph deletions use a revision marker in pPr rather than a wrapper
    # around the paragraph text. Remove those paragraphs before stripping the
    # remaining revision metadata, otherwise they would survive as empty blocks.
    # A comment anchored only on the deleted paragraph moves to the next
    # surviving paragraph so acceptance does not drop the reviewer's note.
    deleted_paragraphs = list(result.xpath(".//w:p[w:pPr/w:rPr/w:del]", namespaces=NS))
    deleted_ids = set(map(id, deleted_paragraphs))
    for paragraph in deleted_paragraphs:
        parent = paragraph.getparent()
        if parent is None:
            continue
        siblings = [child for child in parent if child.tag == f"{{{W}}}p" and id(child) not in deleted_ids]
        following = None
        seen = False
        for child in parent:
            if child is paragraph:
                seen = True
                continue
            if not seen or child.tag != f"{{{W}}}p" or id(child) in deleted_ids:
                continue
            following = child
            break
        host = following if following is not None else (siblings[-1] if siblings else None)
        if host is not None:
            props = host.find("./w:pPr", NS)
            _park_comment_markers(paragraph, host, host.index(props) + 1 if props is not None else 0)
        parent.remove(paragraph)

    # Table-row revisions are stored in w:trPr rather than as wrappers.
    for row in list(result.xpath(".//w:tr[w:trPr/w:del or w:trPr/w:moveFrom]", namespaces=NS)):
        parent = row.getparent()
        if parent is not None:
            parent.remove(row)
    for row in result.xpath(".//w:tr[w:trPr/w:ins or w:trPr/w:moveTo]", namespaces=NS):
        tr_pr = row.find("./w:trPr", NS)
        if tr_pr is not None:
            for name in ("ins", "moveTo"):
                for marker in list(tr_pr.findall(f"./w:{name}", NS)):
                    tr_pr.remove(marker)

    # Reject deleted/moved-from content.  Comment anchors inside that content
    # stay at the same position, without the deleted text.
    for name in ("del", "moveFrom"):
        for node in list(result.findall(f".//w:{name}", NS)):
            parent = node.getparent()
            if parent is None:
                continue
            _park_comment_markers(node, parent, parent.index(node))
            parent.remove(node)

    # Accept inserted/moved-to content by unwrapping it in place. Iterate until
    # no wrappers remain so nested revisions are handled deterministically.
    for name in ("ins", "moveTo"):
        while True:
            wrappers = list(result.findall(f".//w:{name}", NS))
            if not wrappers:
                break
            for node in wrappers:
                parent = node.getparent()
                if parent is None:
                    continue
                position = parent.index(node)
                for child in list(node):
                    node.remove(child)
                    parent.insert(position, child)
                    position += 1
                parent.remove(node)

    # The current formatting already represents the accepted formatting state.
    for name in ("rPrChange", "pPrChange", "sectPrChange"):
        for node in list(result.findall(f".//w:{name}", NS)):
            parent = node.getparent()
            if parent is not None:
                parent.remove(node)
    return result


def _balance_bookmarks(root: etree._Element) -> None:
    """Drop bookmark starts or ends whose partner did not survive alignment."""
    starts = {node.get(f"{{{W}}}id"): node for node in root.iter(f"{{{W}}}bookmarkStart")}
    ends = {node.get(f"{{{W}}}id"): node for node in root.iter(f"{{{W}}}bookmarkEnd")}
    for key in set(starts) ^ set(ends):
        node = starts.get(key) if key in starts else ends[key]
        node.getparent().remove(node)


def _public_alignment_report(
    alignment_report: list[dict[str, object]], summary: dict[str, int]
) -> list[dict[str, object]]:
    """Project private alignment records into the shared public report."""
    return redact_alignment_actions(alignment_report, summary)


def create_tracked_docx(
    base_path: Path,
    current_path: Path,
    output_path: Path,
    *,
    author: str = "M.Y.G.",
    overwrite: bool = False,
    preserve_base_revisions: bool = True,
    ratio_cache: Path | None = None,
    workers: int | None = None,
    accept_baseline: bool = False,
    report_path: Path | None = None,
    revision_date: str | None = None,
    allow_block_replace: bool = False,
) -> dict[str, int]:
    """Write ``output_path`` as ``current_path`` tracked against ``base_path``.

    ``ratio_cache`` persists paragraph similarity ratios between runs, and
    ``workers`` sets the process count for ratios not yet cached (``1`` keeps
    the computation in this process). Set ``accept_baseline`` to materialize
    earlier baseline revisions first. When ``report_path`` is provided, write
    a JSON alignment report without changing the historical count-only return
    value. ``allow_block_replace`` opts into the
    legacy insertion-then-deletion output when fewer than a quarter of the
    aligned blocks pair; by default that sparse redline raises
    :class:`SparseRedlineError` before writing ``output_path``. Neither ratio
    caching nor worker count changes the result.
    """
    _detect_format(base_path)
    _detect_format(current_path)
    validate_output_path(output_path)
    validate_output_path(report_path, label="report")
    base_package = Package.load(base_path)
    current_package = Package.load(current_path)
    raw_base_root = base_package.xml("word/document.xml")
    # Keep the reviewed author's w:ins/w:del tree. Alignment still uses the
    # final view, so only new differences are added on top of those traces.
    baseline_preserve = preserve_base_revisions and not accept_baseline
    base_root = raw_base_root if baseline_preserve else _accepted_revision_view(raw_base_root)
    # A freshly supplied current document may itself contain an earlier
    # review pass.  Diff only its accepted view so stale w:ins/w:del and
    # formatting-change markers cannot leak into the new redline.
    raw_current_root = current_package.xml("word/document.xml")
    current_root = _accepted_revision_view(raw_current_root)
    current_anchors = _comment_anchor_texts(current_root)
    base_body, base_blocks = _blocks(base_root)
    current_body, current_blocks = _blocks(current_root)
    # Converter leftovers such as "suppnote" are not manuscript text. Leaving
    # them in the baseline makes Word paint them on top of the new cover.
    base_blocks = [
        block for block in base_blocks
        if block.drawing or not _NOISE_PARAGRAPH.fullmatch(_normalize(block.text))
    ]
    context = Context(author, _next_id(raw_base_root), revision_date)
    carry_base, save_base_relationships = _base_relationships(base_package, current_package)
    summary: dict[str, int] = {
        "matched": 0,
        "changed": 0,
        "inserted": 0,
        "deleted": 0,
        "tables_replaced": 0,
    }
    children: list[etree._Element] = []
    aligned = _align(
        base_blocks, current_blocks, cache_path=ratio_cache, workers=workers
    )
    alignment_report: list[dict[str, object]] = []
    for action, base_index, current_index in aligned:
        old = base_blocks[base_index] if base_index is not None else None
        new = current_blocks[current_index] if current_index is not None else None
        alignment_report.append({
            "action": action,
            "baseline_index": base_index,
            "current_index": current_index,
            "baseline_text": old.text if old is not None else None,
            "current_text": new.text if new is not None else None,
        })
    matched = sum(action == "match" for action, _, _ in aligned)
    # A rewritten document has too few shared paragraphs to interleave. Word
    # then drops old sentences into the new cover and headings. Keep the new
    # pages intact and put the old document after them as deletions.
    # A document whose slots are unchanged in kind/style is an in-place edit,
    # even when every sentence was rewritten and textual similarity is near
    # zero.  Keep those slots paired so ``_merge_paragraph`` can emit word-
    # level revisions.  Full block replacement remains appropriate for a
    # structural rewrite (different geometry, figures, or paragraph roles).
    block_replace = (
        not _same_block_shape(base_blocks, current_blocks)
        and matched < BLOCK_REPLACE_THRESHOLD * max(len(aligned), 1)
    )
    if block_replace and not allow_block_replace:
        summary["block_replace"] = 1
        raise SparseRedlineError(
            summary,
            _format_sparse_diagnostic(base_blocks, current_blocks, aligned, matched),
        )
    if block_replace:
        summary["block_replace"] = 1
    if block_replace:
        alignment_report.append(
            {
                "action": "document-replace",
                "reason": "block-shape",
                "ratio": None,
                "baseline_index": None,
                "current_index": None,
                "baseline_text": None,
                "current_text": None,
                "summary_key": "block_replace",
            }
        )
        aligned = [("insert", None, index) for index in range(len(current_blocks))]
        aligned += [("delete", index, None) for index in range(len(base_blocks))]

    def record(
        action: str,
        reason: str,
        base_index: int | None,
        current_index: int | None,
        *,
        ratio: float | None = None,
        summary_key: str | None = None,
    ) -> None:
        """Record one final rendering decision for the optional audit report."""
        old_block = base_blocks[base_index] if base_index is not None else None
        new_block = current_blocks[current_index] if current_index is not None else None
        alignment_report.append(
            {
                "action": action,
                "reason": reason,
                "ratio": ratio,
                "baseline_index": base_index,
                "current_index": current_index,
                "baseline_text": old_block.text if old_block is not None else None,
                "current_text": new_block.text if new_block is not None else None,
                "summary_key": summary_key,
            }
        )
    for action, base_index, current_index in aligned:
        if action == "match":
            old = base_blocks[base_index]
            new = current_blocks[current_index]
            ratio = (
                _pair_ratio((_normalize(old.text), _normalize(new.text)))
                if old.kind == new.kind == "p"
                else None
            )
            if old.kind == "p" and (old.companion is not None or new.companion is not None):
                _append_block(children, copy.deepcopy(new.element), None)
                if old.companion is not None and new.companion is not None:
                    children.append(_merge_paragraph(
                        old.companion, new.companion, context,
                        preserve_base_revisions=baseline_preserve,
                    ))
                elif new.companion is not None:
                    children.append(copy.deepcopy(new.companion))
                summary_key = "matched" if old.text == new.text else "changed"
                summary[summary_key] += 1
                record(
                    "match",
                    "unchanged" if summary_key == "matched" else "caption-word-diff",
                    base_index,
                    current_index,
                    ratio=ratio,
                    summary_key=summary_key,
                )
            elif old.kind == "p":
                changed_drawing = (old.drawing or new.drawing) and (
                    _drawing_payloads(old.element, base_package)
                    != _drawing_payloads(new.element, current_package)
                )
                needs_passthrough = _needs_passthrough(old.element) or _needs_passthrough(new.element)
                if (_normalize(old.text) != _normalize(new.text) and needs_passthrough) or changed_drawing:
                    previous, replacement = carry_base(old.element), new.element
                    transfer = (
                        changed_drawing and _bare_drawing_paragraph(old.element)
                        and _bare_drawing_paragraph(new.element)
                        and (_comment_counts(old.element) or _comment_counts(new.element))
                    )
                    if transfer:
                        previous = _uncommented_drawing(previous)
                        replacement = _uncommented_drawing(replacement)
                    children.append(_mark_paragraph(previous, "del", context))
                    inserted = _mark_paragraph(replacement, "ins", context)
                    if transfer:
                        # Keep references outside the revision so accepting the change
                        # leaves each comment attached to the new picture.
                        inserted = _carry_drawing_anchors(new.element, inserted)
                        inserted = _carry_drawing_anchors(old.element, inserted)
                    children.append(inserted)
                    summary["changed"] += 1
                    record(
                        "paragraph-replace",
                        "drawing-change" if changed_drawing else "layout-passthrough",
                        base_index,
                        current_index,
                        ratio=ratio,
                        summary_key="changed",
                    )
                    continue
                # Atomic drawing revisions may retain baseline XML. Remap its
                # package-local relationships before merging into the output.
                if (
                    old.drawing
                    and new.drawing
                    and not changed_drawing
                    and _bare_drawing_paragraph(old.element)
                    and _bare_drawing_paragraph(new.element)
                ):
                    # Identical image bytes in a figure-only paragraph: keep the
                    # current paragraph whole. Word-level merging compares
                    # relationship ids, so it would report an unchanged figure
                    # as a deleted and an inserted image.
                    children.append(_carry_drawing_anchors(old.element, new.element))
                    summary["matched"] += 1
                    record("match", "identical-drawing", base_index, current_index,
                           ratio=ratio, summary_key="matched")
                    continue
                children.append(
                    _merge_paragraph(
                        _carry_if_drawing(old.element, carry_base),
                        new.element,
                        context,
                        preserve_base_revisions=baseline_preserve,
                    )
                )
                summary_key = "matched" if old.text == new.text else "changed"
                summary[summary_key] += 1
                record(
                    "passthrough" if needs_passthrough else "match",
                    "layout-passthrough"
                    if needs_passthrough
                    else ("unchanged" if summary_key == "matched" else "word-diff"),
                    base_index,
                    current_index,
                    ratio=ratio,
                    summary_key=summary_key,
                )
            elif old.kind == "tbl":
                merged_table, row_revision = _merge_table(
                    old.element,
                    new.element,
                    context,
                    carry_base,
                    preserve_base_revisions=baseline_preserve,
                )
                children.append(merged_table)
                if _normalize(old.text) == _normalize(new.text):
                    summary["matched"] += 1
                    summary_key, reason = "matched", "unchanged"
                elif row_revision:
                    summary["changed"] += 1
                    summary_key, reason = "changed", "row-revision"
                else:
                    summary["tables_replaced"] += 1
                    summary_key, reason = "tables_replaced", "table-replacement"
                record(
                    "table",
                    reason,
                    base_index,
                    current_index,
                    summary_key=summary_key,
                )
            else:
                unchanged = _normalize(old.text) == _normalize(new.text)
                children.append(copy.deepcopy(old.element if unchanged else new.element))
                summary_key = "matched" if unchanged else "tables_replaced"
                summary[summary_key] += 1
                record(
                    "match" if unchanged else "paragraph-replace",
                    "unchanged" if unchanged else "non-text-replacement",
                    base_index,
                    current_index,
                    summary_key=summary_key,
                )
        elif action == "delete":
            old = base_blocks[base_index]
            if old.kind == "p":
                _append_block(
                    children,
                    _mark_paragraph(carry_base(old.element), "del", context),
                    _mark_paragraph(carry_base(old.companion), "del", context) if old.companion is not None else None,
                )
            elif old.kind == "tbl":
                children.append(_mark_table(_carry_if_drawing(old.element, carry_base), "del", context))
            else:
                children.append(copy.deepcopy(old.element))
            summary["deleted"] += 1
            record("delete", "removed-block", base_index, current_index, summary_key="deleted")
        else:
            new = current_blocks[current_index]
            if new.kind == "p":
                _append_block(
                    children,
                    _mark_paragraph(new.element, "ins", context),
                    _mark_paragraph(new.companion, "ins", context) if new.companion is not None else None,
                )
            elif new.kind == "tbl":
                children.append(_mark_table(new.element, "ins", context))
            else:
                children.append(copy.deepcopy(new.element))
            summary["inserted"] += 1
            record("insert", "new-block", base_index, current_index, summary_key="inserted")
    # Interleaved redlines need a break after each caption so a deleted heading
    # cannot sit on the figure. A block replacement already keeps the new pages
    # intact, and an extra break there opens a blank page.
    if not block_replace:
        for index, child in enumerate(children[1:], start=1):
            previous = visible_text(children[index - 1]).strip()
            if child.tag != f"{{{W}}}p" or not re.match(r"Figure S\d+\.", previous):
                continue
            if child.find(".//w:ins", NS) is None and child.find(".//w:del", NS) is None:
                continue
            props = child.find("./w:pPr", NS)
            if props is None:
                props = etree.Element(f"{{{W}}}pPr")
                child.insert(0, props)
            if props.find("./w:pageBreakBefore", NS) is None:
                etree.SubElement(props, f"{{{W}}}pageBreakBefore")
    current_sectpr = current_body.find("./w:sectPr", NS)
    for child in list(current_body):
        current_body.remove(child)
    for child in children:
        current_body.append(child)
    if current_sectpr is not None:
        current_body.append(copy.deepcopy(current_sectpr))
    _balance_bookmarks(current_root)
    _drop_moved_comment_copies(raw_base_root, current_root, current_anchors)
    _carry_missing_comment_markers(raw_base_root, current_root)
    original_markers = _comment_counts(raw_base_root)
    final_markers = _comment_counts(current_root)
    if final_markers != original_markers:
        missing = {key: value for key, value in original_markers.items() if final_markers.get(key) != value}
        if missing:
            raise AssertionError(f"Comment anchors were not preserved: {missing}")
    if "word/styles.xml" in base_package.parts and "word/styles.xml" in current_package.parts:
        _apply_style_crosswalk(
            current_root,
            _style_id_crosswalk(
                base_package.xml("word/styles.xml"),
                current_package.xml("word/styles.xml"),
            ),
        )
    _strip_incomplete_header_footer_refs(current_root)
    current_package.set_xml("word/document.xml", current_root)
    save_base_relationships()
    _copy_comment_parts(base_package, current_package)
    _copy_comment_styles(base_package, current_package)
    _enable_tracking(current_package)
    _validate_package_relationships(current_package)
    _validate_tracking_position(current_package)
    if _final_blocks(current_root) != _final_blocks(current_package.xml("word/document.xml")):
        raise AssertionError("Tracked final view changed while packaging the document")
    original_current_root = Package.load(current_path).xml("word/document.xml")
    if _final_blocks(current_root) != _final_blocks(original_current_root):
        raise AssertionError("Accepting all revisions would not reproduce the generated DOCX")
    if _final_special_structure(current_root) != _final_special_structure(original_current_root):
        raise AssertionError("Tracked final view changed non-text layout controls from the generated DOCX")
    report_counts = {
        key: sum(item.get("summary_key") == key for item in alignment_report)
        for key in summary
    }
    if report_counts != summary:
        raise AssertionError(
            f"Alignment report does not describe rendered actions: {report_counts} != {summary}"
        )
    current_package.write(output_path, overwrite=overwrite)
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(
                {
                    "schema": "docforge.redline.v1",
                    "actions": _public_alignment_report(alignment_report, summary),
                    "summary": summary,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return summary


__all__ = ["create_tracked_docx", "Package", "SparseRedlineError"]
