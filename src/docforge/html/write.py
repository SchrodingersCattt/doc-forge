"""Write a rendered page to disk: staged, verified, then published with its checksum.

The page bytes are written to a staging file beside the destination, read
back, compared with the digest of the rendered text and checked with
``check_html_contract``.  Only then are the page and its ``.sha256`` sidecar
moved into place with ``docforge.publish.publish_files``.  A refused render
or a failed check raises before any destination changes, so an existing page
and sidecar stay as they were.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ..contracts import digest_bytes, digest_hex
from ..pipeline.models import Diagnostic, ValidationReport
from ..publish import VerificationError, publish_files, staging_path
from .contract import _check_html_payload
from .render import HtmlResult

HTML_SUFFIXES = (".html", ".htm")


def checksum_path(output: Path) -> Path:
    """The ``.sha256`` sidecar of *output*: the same name with the suffix replaced (``page.html`` -> ``page.sha256``)."""

    return Path(output).with_suffix(".sha256")


@dataclass(frozen=True)
class HtmlWriteResult:
    """A published page: where it is, its digest and the contract report of the staged bytes."""

    output: Path
    checksum: Path
    digest: str
    report: ValidationReport

    def to_dict(self) -> dict[str, object]:
        """A JSON record with file names only (no directories)."""

        return {
            "output": self.output.name,
            "checksum": self.checksum.name,
            "digest": self.digest,
            "report": self.report.to_dict(),
        }


def verify_html_file(path: Path, expected_digest: str) -> ValidationReport:
    """Check that the file at *path* has *expected_digest* and passes ``check_html_contract``."""

    path = Path(path)
    payload = path.read_bytes()
    actual = digest_bytes(payload)
    if actual != expected_digest:
        return ValidationReport("fail", (Diagnostic(
            "error", "html.write.digest_mismatch",
            f"the staged page has digest {actual}, expected {expected_digest}",
        ),))
    return _check_html_payload(payload, asset_root=path.parent)


def write_html(result: HtmlResult, output: str | os.PathLike[str], *, force: bool = False) -> HtmlWriteResult:
    """Publish *result* at *output* with a ``.sha256`` sidecar beside it.

    The sidecar holds one line, ``<hex>  <file name>``, the format of
    ``sha256sum``.  Raised before anything is published:

    * ``ValueError`` when *output* does not end in ``.html`` or ``.htm``;
    * ``VerificationError`` when *result* has error diagnostics (the render
      left something out, for example an unusable reference) or when the
      staged file fails ``verify_html_file``; ``diagnostics`` and
      ``report`` say why;
    * ``FileExistsError`` when the page or the sidecar exists and *force* is
      false; ``IsADirectoryError`` when either is a directory.

    On any failure the staged files are removed and existing files are not
    touched.  Replacing the page and then the sidecar is the sequential
    replace of ``publish_files``, not a two-file transaction.
    """

    output = Path(output)
    if output.suffix.lower() not in HTML_SUFFIXES:
        raise ValueError(f"HTML output must end in .html or .htm: {output.name}")
    checksum = checksum_path(output)
    if result.errors:
        raise VerificationError(
            f"the rendered page has {len(result.errors)} error diagnostic(s); {output.name} was not written",
            diagnostics=result.errors,
        )
    for dest in (output, checksum):
        if dest.is_dir():
            raise IsADirectoryError(f"Output is a directory: {dest}")
        if not force and (dest.exists() or dest.is_symlink()):
            raise FileExistsError(f"Output exists; pass --force to overwrite: {dest}")
    payload = result.html.encode("utf-8")
    digest = digest_bytes(payload)
    staged_page = staging_path(output)
    staged_checksum = None
    try:
        staged_checksum = staging_path(checksum)
        staged_page.write_bytes(payload)
        report = verify_html_file(staged_page, digest)
        if not report.ok:
            raise VerificationError(
                f"the staged page failed the docforge.html.v1 contract check; {output.name} was not written",
                diagnostics=report.diagnostics, report=report,
            )
        staged_checksum.write_bytes(f"{digest_hex(digest)}  {output.name}\n".encode("utf-8"))
        publish_files([(staged_page, output), (staged_checksum, checksum)], overwrite=force)
    finally:
        for staged in (staged_page, staged_checksum):
            if staged is None:
                continue
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                pass
    return HtmlWriteResult(output, checksum, digest, report)


__all__ = ["HTML_SUFFIXES", "HtmlWriteResult", "checksum_path", "verify_html_file", "write_html"]
