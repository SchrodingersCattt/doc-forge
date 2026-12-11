# Cross-format round-trip contract

Adapters share one portable contract for reversible round trips. A fixture is
created under an isolated temporary directory (`tmp_path` in tests); committed
fixtures use opaque IDs and synthetic content. Real local decks and workbooks
are opt-in through an environment-controlled fixture directory and never enter
reports or committed tests.

The runner has three modes:

- `EXACT_REUSE` copies an unchanged source to a distinct destination. It first
  verifies the opaque source snapshot SHA-256, rejects resolved path collisions,
  leaves the source untouched, and checks byte-for-byte SHA equality after the
  copy.
- `SOURCE_PATCH` applies a source-package edit. It compares semantic content
  and structure and does not require package bytes to match.
- `REBUILD` exports and rebuilds a changed model. It compares only the adapter's
  semantic projection.

A result reports the mode that actually ran. `docforge roundtrip` receipts use
the lowercase spellings `exact-reuse` and `source-patch`: an edited bundle is
patched into the source package, so it is `source-patch`, not `rebuild`.
Markdown or LaTeX converted to DOCX is `REBUILD` even when a style profile is
applied afterwards. The DOCX, receipt, and optional redline are published only
after every check passes. They are then replaced one after another; if a later
replacement fails, docforge makes a best-effort attempt to restore the previous
files and reports any restore that failed. This is not a multi-file atomic
transaction: a crash during publication, or a reader that looks while it runs,
can see a mix of previous and new files.

The public `convert`, `write`, and `restyle` functions build a DOCX at a
staging path beside the destination, run `audit()` on the staged file, and
publish it only when the status is not `fail`. A failed audit raises
`AuditFailedError` (code `AUDIT_FAILED`) with the failing `ValidationReport`
as `report`, and the destination is left as it was. `warn` and `unavailable`
are published.

Every adapter exposes `probe`, `export`, `build`, `project`, and
`unsupported_features`. The shared projection uses these invariant codes:

`RT-OPEN`, `RT-EXACT`, `RT-CONTENT`, `RT-STRUCTURE`, `RT-STYLE`,
`RT-GEOMETRY`, `RT-REL`, `RT-MEDIA`, `RT-IDEMP`, and `RT-UNSUPPORTED`.

A public receipt contains only a synthetic artifact ID, format, mode, invariant
statuses, aggregate counts, stable diagnostic categories, and block ordinals.
It does not contain source text, XML, user filenames, absolute paths, project
identifiers, or raw hashes. Volatile package metadata is excluded from semantic
projections. Missing or corrupted snapshots fail with
`SNAPSHOT_SHA_MISMATCH`; source/output/report collisions fail with
`PATH_COLLISION` before publication. `apply-delta` also refuses, with a
`ValueError` and even with `--force`, an output that is the same file as the
source DOCX or the Markdown inputs through a hard link or other alias that path
resolution alone does not reveal.

For OOXML sources, format dispatch checks both extension and package magic
before staging or invoking Pandoc. Word-processing OOXML is supported;
presentations, spreadsheets, OLE2 workbooks, and extension/content mismatches
return typed `UNSUPPORTED_FORMAT` or `INVALID_FORMAT` results without creating
work directories or outputs.

Explicit pipe-table alignment is part of the semantic projection. A Markdown
cell stores `alignment` of `left`, `center`, or `right` when the separator
says so, and the Markdown writer emits `:---`, `:---:`, or `---:`. An unmarked
column has no alignment attribute. A DOCX read copies a direct left, center,
or right `w:jc` onto the cell and leaves every other cell unmarked, so a
template style's alignment is not promoted to a pipe marker.

LaTeX `tabular` column specifications use the same cell `alignment` values for
`l` / `c` / `r`. Write-back emits the matching colspec. When a table caption is
present (sibling `caption` with `kind=table`, or a caption child), the LaTeX
writer wraps the tabular in `\begin{table}` and emits `\caption{...}`.
