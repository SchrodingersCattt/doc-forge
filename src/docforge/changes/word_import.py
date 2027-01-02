"""Turn a reviewed DOCX into a proposal against its exact baseline source.

``record_baseline`` stores which DOCX was sent out and which source version
it came from.  ``import_word_review`` accepts a review of that DOCX only, and
only while the source still has that version.  The paragraph mapping and the
list of unsupported Word edits are those of
``docforge.tex.review_roundtrip``; this module adds no second DOCX reader.
"""

from __future__ import annotations

import io
import os
import re
import tempfile
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..contracts import digest_bytes, digest_hex, is_digest, utc_timestamp
from ..publish import publish_file, staged_output
from ._state import ChangeError, State, require_text, resolve_source, source_path
from .store import ChangeSet, ChangeStore, SourceEdit


BASELINE_SCHEMA = "docforge.review-baseline.v1"
_MARKDOWN = (".md", ".markdown")
_TEX_HEAD, _TEX_TAIL = "\\begin{document}\n", "\n\\end{document}\n"
_MARKDOWN_SYNTAX = frozenset("*`[]<>|@")
_MARKDOWN_BLOCK_START = re.compile(r"\s|[-+:=](?:\s|$|[-=:])|\(?(?:\d+|[A-Za-z]|[ivxlcdmIVXLCDM]+)[.)]\s")


class ReviewImportError(ChangeError):
    """The reviewed DOCX cannot be imported; ``code`` says which rule refused it."""


@dataclass(frozen=True)
class ReviewBaseline:
    """A DOCX that was sent for review and the exact source version behind it."""

    docx_digest: str
    source: str
    source_digest: str
    recorded_by: str
    recorded_at: str


def record_baseline(
    root: str | os.PathLike[str], docx: str | os.PathLike[str], source: str, *, actor: str,
) -> ReviewBaseline:
    """Record that *docx* was produced from *source* as it is now.

    This is *actor*'s statement; it is not derived from a build receipt.  The
    import still requires each changed paragraph to match the source exactly.
    """

    state = State(root)
    path = source_path(source)
    if not path.casefold().endswith((".tex", *_MARKDOWN)):
        raise ReviewImportError("review.unsupported", "the canonical source must be a .tex or Markdown file")
    target = resolve_source(state.root, path)
    if not target.is_file():
        raise ReviewImportError("review.detached", f"{path} does not exist")
    package = _read_docx(Path(docx))
    baseline = ReviewBaseline(
        digest_bytes(package), path, digest_bytes(target.read_bytes()), require_text(actor, label="actor"), utc_timestamp(),
    )
    with state.lock():
        record = _record_path(state, baseline.docx_digest)
        if record.exists():
            known = _load_baseline(state, baseline.docx_digest)
            if (known.source, known.source_digest) != (baseline.source, baseline.source_digest):
                raise ReviewImportError("review.baseline_conflict", f"this DOCX is already recorded for {known.source} at another version")
            return known
        copy = record.with_suffix(".docx")
        with staged_output(copy) as staged:
            staged.write_bytes(package)
            publish_file(staged, copy, overwrite=True)
        state.write(record, {"schema": BASELINE_SCHEMA, **asdict(baseline)})
    return baseline


def import_word_review(
    root: str | os.PathLike[str], reviewed: str | os.PathLike[str], *, baseline: str, author: str,
    note: str = "", session: str | None = None,
) -> ChangeSet:
    """Propose the supported text edits of *reviewed*.

    *baseline* is the digest of the DOCX that was sent out.  The result is a
    normal proposal: the source is unchanged until someone accepts it.
    """

    from ..tex.review_roundtrip import ReviewRoundtripError, export_review_bundle

    state = State(root)
    if not is_digest(baseline):
        raise ReviewImportError("review.baseline_unknown", "the baseline must be given as a sha256 digest")
    known = _load_baseline(state, baseline)
    try:
        original = _record_path(state, baseline).with_suffix(".docx").read_bytes()
    except OSError as exc:
        raise ReviewImportError("review.baseline_altered", "the stored baseline DOCX is missing") from exc
    if digest_bytes(original) != baseline:
        raise ReviewImportError("review.baseline_altered", "the stored baseline DOCX no longer has its recorded digest")
    target = resolve_source(state.root, known.source)
    data = target.read_bytes() if target.is_file() else None
    if data is None or digest_bytes(data) != known.source_digest:
        what = "no longer exists" if data is None else "changed since the baseline was recorded"
        raise ReviewImportError("review.detached", f"{known.source} {what}")
    try:
        source = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReviewImportError("review.unsupported", "the canonical source must be UTF-8") from exc
    review = _read_docx(Path(reviewed))
    markdown = known.source.casefold().endswith(_MARKDOWN)
    head, tail = (_TEX_HEAD, _TEX_TAIL) if markdown else ("", "")
    with tempfile.TemporaryDirectory(prefix="docforge-review-") as temporary:
        work = Path(temporary)
        (work / "baseline.docx").write_bytes(original)
        (work / "reviewed.docx").write_bytes(review)
        (work / "source.tex").write_bytes((head + source + tail).encode("utf-8"))
        try:
            manifest = export_review_bundle(
                work / "baseline.docx", work / "reviewed.docx", work / "source.tex", work / "bundle",
            )
        except ReviewRoundtripError as exc:
            raise ReviewImportError("review.unsupported", str(exc)) from exc
        except (ValueError, KeyError, OSError, SyntaxError, zipfile.BadZipFile) as exc:
            raise ReviewImportError("review.invalid", "the reviewed DOCX could not be read") from exc
        mapped = (work / "bundle" / "document.tex").read_bytes().decode("utf-8")
    text = mapped[len(head):len(mapped) - len(tail)]
    comments = max(0, _comment_count(review) - _comment_count(original))
    if text == source:
        raise ReviewImportError(
            "review.no_changes", f"the review has no text change to propose ({comments} new comments are not imported)",
        )
    if markdown:
        _check_markdown(source, text)
    origin: dict[str, Any] = {
        "kind": "word-review", "baseline_digest": baseline, "reviewed_digest": digest_bytes(review),
        "changed_paragraphs": manifest["reviewed_changed_paragraphs"], "comments_not_imported": comments,
    }
    return ChangeStore(state.root).propose(
        [SourceEdit(known.source, known.source_digest, text)], author=author, note=note, session=session, origin=origin,
    )


def _check_markdown(old: str, new: str) -> None:
    """Refuse a change whose line is not one plain, standalone Markdown paragraph."""

    before, after = old.split("\n"), new.split("\n")
    if len(before) != len(after):
        raise ReviewImportError("review.unsupported", "the review changes the Markdown line structure")
    for index, (left, right) in enumerate(zip(before, after)):
        if left == right:
            continue
        where = f"line {index + 1}"
        neighbours = before[max(0, index - 1):index] + before[index + 1:index + 2]
        if any(line.strip() for line in neighbours):
            raise ReviewImportError("review.unsupported", f"{where} is not a standalone Markdown paragraph")
        for line in (left.rstrip("\r"), right.rstrip("\r")):
            if _MARKDOWN_SYNTAX & set(line) or _MARKDOWN_BLOCK_START.match(line) or line != line.rstrip():
                raise ReviewImportError("review.unsupported", f"{where} contains or would become Markdown syntax")
        if _inside_block(before[:index]):
            raise ReviewImportError("review.unsupported", f"{where} is inside metadata, code, math or an HTML block")


def _inside_block(lines: list[str]) -> bool:
    if lines and lines[0].rstrip() == "---" and not any(line.rstrip() in {"---", "..."} for line in lines[1:]):
        return True
    fence = ""
    for line in lines:
        match = re.match(r" {0,3}(`{3,}|~{3,})(.*)", line.rstrip("\r"))
        if match is None:
            continue
        if not fence:
            fence = match.group(1)
        elif match.group(1).startswith(fence) and not match.group(2).strip():
            fence = ""
    text = "\n".join(lines)
    if fence or text.count("$$") % 2 or text.rfind("<!--") > text.rfind("-->"):
        return True
    return any(
        len(re.findall(rf"<{tag}\b", text, re.I)) != len(re.findall(rf"</{tag}\s*>", text, re.I))
        for tag in ("pre", "script", "style", "textarea", "table", "div")
    )


def _read_docx(path: Path) -> bytes:
    if path.suffix.lower() != ".docx" or not path.is_file():
        raise ReviewImportError("review.invalid", "the review file must be an existing .docx file")
    if not zipfile.is_zipfile(path):
        raise ReviewImportError("review.invalid", "the review file is not a DOCX package")
    return path.read_bytes()


def _comment_count(package: bytes) -> int:
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        if "word/comments.xml" not in archive.namelist():
            return 0
        return len(re.findall(rb"<w:comment[\s>]", archive.read("word/comments.xml")))


def _record_path(state: State, docx_digest: str) -> Path:
    return state.path("baselines", f"{digest_hex(docx_digest)}.json")


def _load_baseline(state: State, docx_digest: str) -> ReviewBaseline:
    path = _record_path(state, docx_digest)
    if not path.exists():
        raise ReviewImportError("review.baseline_unknown", "no baseline with this digest was recorded in this workspace")
    record = state.load(path, schema=BASELINE_SCHEMA)
    record.pop("schema")
    try:
        baseline = ReviewBaseline(**record)
    except TypeError as exc:
        raise ChangeError("change.tampered", "the baseline record is not valid") from exc
    if baseline.docx_digest != docx_digest:
        raise ChangeError("change.tampered", "the baseline record names another DOCX")
    return baseline


__all__ = ["BASELINE_SCHEMA", "ReviewBaseline", "ReviewImportError", "import_word_review", "record_baseline"]
