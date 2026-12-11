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
`PATH_COLLISION` before publication.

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
- Markdown written to DOCX through the shared inline renderer warns when a
  citation would be printed verbatim. `citation.unresolved` covers a supported
  token that no bibliography replaced, such as on the legacy no-template
  `md2docx` path. `citation.unsupported_command` covers an unsupported
  citation command on any path.

Known gap: legacy no-template `md2docx` has no bibliography input. It prints
citation tokens verbatim, and `convert` still returns a clean loss report for
that case. The warning above is the only signal.
`tests/test_citation_commands.py` holds an expected-failure test for the
target behaviour.

The semantic tree has one `citation` inline kind. `\mainref` is read as a
plain citation, and both writers emit `\cite`.
