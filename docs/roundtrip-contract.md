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

For Markdown, LaTeX, or a semantic document written to DOCX, the loss policy
is checked first. `convert` and `write` read the source, add the renderer's
findings (see [Citation commands](#citation-commands)) to the loss report,
and apply the loss policy before anything is staged. A refusal raises
`ConversionError` with code `LOSS_POLICY`; nothing is rendered or published,
and the destination is left as it was. Only then is the DOCX rendered at the
staging path, audited, and published. The returned `LossReport` carries those
read and renderer findings, followed by the style findings when a style
profile is applied.

`docforge.roundtrip.RoundTripAdapter` is a typing protocol for this runner:
`probe`, `export`, `build`, `project`, `compare`, and `unsupported_features`.
docforge does not ship an implementation of it yet. The semantic format
adapters in `docforge.adapters` (Markdown, LaTeX, DOCX readers and writers)
implement the separate reader/writer protocol in `docforge.adapters.protocol`,
not this one. A round-trip adapter is supplied by the caller or by a later
change. The shared projection uses these invariant codes:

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
The semantic LaTeX reader and legacy `tex2docx` extract those letters with one
shared parser, `docforge.latex_syntax.parse_column_alignments`.

## Citation commands

One table, `docforge.latex_syntax.CITATION_COMMANDS`, lists the citation
commands every path renders as a numbered citation:

| Command | Meaning |
| --- | --- |
| `\cite{k1,k2}` | Numbered citation. |
| `\citep{k1,k2}` | Same as `\cite` (numeric natbib parenthetical). |
| `\mainref{k1,k2}` | Numbered citation that uses the inherited main-text number when the key has one. |

The semantic Markdown and LaTeX readers, legacy `tex2docx`, and
template-backed Markdown all recognize these three commands, and only these.
Whitespace between the command and its brace is allowed.

Anything else is reported. This includes textual and author-year forms
(`\citet`, `\citeauthor`, `\parencite`), starred forms, and optional
arguments (`\citep[p.~5]{k}`).

- The semantic LaTeX reader reports such a command as
  `latex.unsupported_command` (category `loss`). The same goes for any other
  command outside its inline subset. This applies in paragraphs, headings,
  list items, quotes, captions, table cells, and the title.
- Legacy `tex2docx` emits one `UserWarning` per command,
  `tex.unrendered_command`, when it drops a text-mode command and keeps only
  its argument as plain text. Layout declarations with no visible content,
  such as `\noindent` or `\centering`, are not reported. Every inline command
  the semantic reader models is rendered by `tex2docx`, including
  `\underline`, `\textsubscript`, and `\mathit`. A command that `tex2docx`
  drops is therefore also on the semantic loss report.
- The semantic Markdown reader reports such a command as
  `citation.unsupported_command` (category `loss`, detail `command`). The
  tree keeps it only as text, so every writer would print it literally.
  Code spans and math are not checked.
- Template-backed Markdown refuses such a command with a `ValueError`
  before it writes the DOCX, as it does for an unknown key. Code spans and
  code or equation blocks are not checked.
- Markdown written to DOCX through the shared inline renderer also warns when
  a citation would be printed verbatim (`citation.unresolved`,
  `citation.unsupported_command` `UserWarning`s). The warning is an extra
  signal; `convert` and `write` report the same cases as diagnostics.

`convert` and `write` to DOCX report the citations that the chosen renderer
cannot resolve as `citation.unresolved` diagnostics (severity `warning`,
category `loss`). `loss_policy=error` therefore refuses to publish, and
`warn` publishes and keeps the diagnostic on the returned `LossReport`.

- Markdown to DOCX without a template, and a semantic document written to
  DOCX, use legacy `md2docx`, which has no bibliography input. Every
  distinct citation token is one diagnostic (detail `token`, such as
  `\citep{k1}`).
- LaTeX to DOCX through `tex2docx` reports each cited key that is not in
  `bib`, or every key when no `bib` is given (detail `key`). `tex2docx`
  prints a number for such a key but has no reference entry. This applies to
  `target="main"` and `target="si"`. For `target="si"`, `convert` reads and
  checks the file that `tex2docx` renders, the `si` file. Its read
  diagnostics, including unsupported citation commands, go on the report;
  the main file's do not. `convert` does not pass inherited main-text numbers
  to `tex2docx`, so `\mainref` in the SI file gets an `S` number like `\cite`
  and needs its key in `bib`. Whether the main file cites the key does not
  matter.

### Citation command attribute

The semantic tree has one `citation` inline kind. Its attributes are `keys`
(comma-separated keys) and `command`, the name from `CITATION_COMMANDS` that
wrote it: `cite`, `citep`, or `mainref`. Both semantic readers set
`command`. The Markdown and LaTeX writers emit that command, so a
Markdown → LaTeX → Markdown or LaTeX → Markdown → LaTeX round trip keeps
`\mainref` apart from `\cite` and `\citep`. A citation without `command` is
written as `\cite`. A `command` outside the table fails
`SemanticDocument.validate`, so a writer never silently changes it. The
generated LaTeX preamble defines `\citep` and `\mainref` with
`\providecommand` as `\cite` when the body uses them, so the export compiles
without natbib or a companion-document macro.

Template-backed Markdown reuses main numbers by bibliography key for
`\cite`, `\citep` and `\mainref` when a citation base is supplied.
New entries start at S1. Legacy `tex2docx` retains command-specific
inheritance through `\mainref`.

## Tracked Word drawings

When an image is unchanged, the redline keeps the current drawing and its
relationship ID. Review comments retain their positions before or around the
image. Styles referenced by comments and their anchors are resolved against
the current styles, including inherited and linked styles from the review.
When one picture replaces another, its comment anchors surround the inserted
drawing outside the revision so that acceptance preserves the selection.
