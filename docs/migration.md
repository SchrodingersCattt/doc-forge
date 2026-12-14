# Migration notes for the semantic hub

Template-backed Markdown now assigns separate counters to Figure, Scheme, Chart,
and Supplementary Fig. captions. Mixed caption types that previously shared one
image counter can therefore receive different generated numbers; their manifest
`figures[].number` and `figures[].label` reflect the relevant caption sequence.
Images without a recognized caption kind still consume the Figure sequence.
Dual captions such as `Figure S8 | R.` keep one `R` sequence shared by all
caption kinds, so a document that mixes `Scheme … | R.` and `Figure … | R.`
still prints each `R` number once.

`figures[].number` is therefore no longer unique across a manifest. Consumers
that keyed figure records on `number` should key them on the new
`figures[].index` (1-based output position) and can read the series from the
new `figures[].kind`. `number` and `label` keep their meaning. Generated drawing
ids (`wp:docPr/@id`) are now unique across the output package. Earlier output
could repeat an id: deferred figures all received id 1, and a generated id
could match a drawing in a template header.

Issue 50 is the acceptance ledger. This slice adds the hub and keeps the historical Markdown and TeX DOCX renderers.

Scientific Markdown compilation accepts an ordered `source.inputs` list. The
joined projection is not a second authoring file: the snapshot records each
path and digest, and the join reads the materialized snapshot rather than a
later view of the workspace. Image paths, including paths that contain spaces,
and `\label` anchors come from the existing Markdown parser. Bindings keep
that fragment's line number. A single Markdown file is unchanged.

An HTML-only scientific build can number citations from `scientific-html.bibliography`
without a Word template or a DOCX stage. `citation_inheritance` `command` keeps
`\mainref` on the companion numbers and an `S` sequence for `\cite` and `\citep`.
`continue` reuses the companion number for ordinary citations and extends that
sequence for keys that are new in the supplement. The same key may use
`\mainref` and `\cite` together: each command keeps its own number. Requesting
DOCX in the same build still takes the citation map from the template-backed
Word render, and that render is the only producer of `<target>.citations`.

Scientific HTML typesets math with pinned KaTeX 0.16.25 at build time when
`node` is on `PATH`, and writes MathML into the page. No math script or
network resource is added. Without Node, formulas stay source.
TeX KaTeX cannot parse remains visible source with a diagnostic. A binding
can name one source slice of the nearest preceding formula with `span`.
That slice must equal the formatted evidence value and be one visible scalar
in the MathML. A fraction or phantom is not flattened into that scalar. A second
span that overlaps one already bound is not a handle. A mismatch fails a
strict build and is marked in a draft; it is not a current inspection handle.
The formula glyphs stay as authored. A validated slice is current only when
the MathML renders an inspection handle for it.

Scientific HTML inspection follows receipt inputs that the target's
`public_evidence` permits. An input that is not granted is `unavailable`.
An input that is not in the registry is `unknown`. Neither status keeps the
identifier. Receipt parameters and limitations stay off the page. Values the
document itself binds are kept. Newly expanded upstream evidence stops at 24
nodes or depth 8. A node already recorded is not counted again. Past that
limit the record sets `lineage_limited`; the inspector says the chain may be
incomplete. A draft names a missing required occurrence. Strict mode still
refuses a stale lock and does not replace the previous release.

## Adopt scientific compilation incrementally

| Existing operation | Scientific workspace equivalent |
| --- | --- |
| Run `md2docx` or `tex2docx` directly | Add a named `DocumentSpec` with the canonical inputs and requested formats. Set reusable renderer options under `policy.compile`. Direct conversions remain available. |
| Run an existing `PipelineSpec` | Keep the existing stages, validators and release policy, then use `docforge compile --plan` to inspect the added document stages and pins. Python callers pass their registry to `compile_targets`. |
| Generate figures in consumer scripts | Resolve locked plot records and declare saved panel dimensions in `docforge.figure.v1`. Export a checked publication rendition or embed its versioned HTML fragment. Register custom scene providers in Python. |
| Copy numbers into documents manually | Register and accept the materialized data, then bind a stable occurrence to an exact selector in Markdown or TeX. Declare the authorized references for each target. |
| Check an output or assess scientific evidence | Use `docforge audit` for DOCX package checks. With a scientific workspace, `docforge obligations run --spec docforge.pipeline.json` binds coverage and checks to its accepted data versions. Use `load_workspace_audit` when recording attributable reviews or exceptions from Python. |
| Review a local draft | Use `docforge preview` for read-only HTML with diagnostics. Use `docforge compile --strict` for the configured release. |

The [compile guide](compile.md) covers typed profiles, citation handoff and
sidecar differences. The [workspace guide](workspace.md) shows how to add
the scientific policy and build HTML, DOCX and PDF with one snapshot.
Figure exports add a render receipt and usage sidecar. Scientific releases
record the runner manifest and checksums. Keep the authoring files and
accepted lock under version control so a historical checkout can resolve the
same evidence.

The public acceptance tests use synthetic replicates, geometry and tensor
values. One `compile` request for the supplement builds both targets and
passes the main citation map to the supplement. The direct comparison stages
resolved Markdown and figure exports, runs `md2docx` twice, and passes the
first assembly manifest to the second run with `--citation-base`. The tests
compare Word paragraph text, bound table cells, image pixels and citation
maps from both executions and check the citation labels in compiled HTML.
An external consumer migration and the amount of consumer-side code removed
have yet to be measured. Advanced caption and pagination budgets and the
interactive workbench are separate increments.

## API

| Call | Behavior |
| --- | --- |
| `docforge.md2docx` | Unchanged command. Implementation lives in `docforge.adapters.legacy`. |
| `docforge.tex2docx` | Unchanged command. Same legacy builder. |
| `convert(md, docx)` / `convert(tex, docx)` | Calls those builders. Optional `style=` restyles the result. |
| `convert(docx, docx)` | `EXACT_REUSE` when no style is requested. With a profile, `SOURCE_PATCH`. |
| `convert(md, tex)` and `convert(tex, md)` | Supported subset through `SemanticDocument`. |
| `convert(docx, md)` and `convert(docx, tex)` | Existing Pandoc exporters. `fidelity=preserve` refuses the pair. |
| `restyle` | Edits styles in the DOCX package and checks that paragraph text is unchanged. `StyleProfile.template`, when set, is the style source for the named styles. |
| `write(..., fidelity="preserve")` on an edited DOCX | `SOURCE_PATCH` for a supported body paragraph or heading replace, insert, or delete. Any other edit is refused and the destination is left untouched. |
| `audit` | ZIP integrity and relationship targets, including header and footer references. |
| `export` / `build` | `preserve` wraps `md-export` / `md-build`. `semantic` writes or reads one Markdown file. |

`read()` always returns a `SemanticDocument`. Absolute paths are not part of `to_dict()` or the semantic hash.

`loss_policy=error` rejects a diagnostic when its severity is `error` or its category is `loss`, and it does so before an output file is replaced. Informational warnings are not losses. `fidelity=preserve` escalates loss warnings to errors. A preserve-mode write of an unchanged DOCX still checks that the file on disk matches `SourceContext.sha256`. A preserve-mode write of an edited DOCX patches the package or refuses the edit. It does not rebuild.

`restyle` audits the staged package and replaces the destination only when that audit passes. `StyleProfile.template` is a DOCX whose named styles, including their `basedOn` chain, are copied in before role font and paragraph overrides. A missing, non-DOCX, or styles-less template raises `STYLE_TEMPLATE` and does not replace the destination. A relative template path is resolved next to the profile file. A role with `select` assigns its Word style to paragraphs that already use the named style. A role that matches no paragraph is returned as unused.

Supported `SOURCE_PATCH` content edits are confined to simple body paragraphs and headings: replace their text (plain, emphasis, or strong), insert a plain paragraph, or delete one. The zip delta is `word/document.xml` only. Tables, figures, fields, math, revisions, drawings, bookmarks, and story parts are refused with `UNSUPPORTED_PATCH`. Anchors are `word/document.xml:child:N` on body blocks. Keeping that anchor replaces the paragraph in place. Dropping it is an insert plus a deletion of the old block.

## Style authority

`md2docx --template` inherits fonts, sizes, and colors from named template styles. Explicit typography flags override them. Standalone Markdown and TeX rendering retain their defaults. See [template roles and layout](template-layout.md).

`assemble_markdown_template(..., style_authority=profile)` applies the profile after assembly; the CLI accepts the same v1 schema through `--style`. `convert(..., style=profile)` and `write(..., style=profile)` drop the same direct defaults from the freshly rebuilt DOCX before restyle. For existing documents, `preserve` retains direct formatting. `clear_all` removes run presentation and paragraph spacing, indents, tabs, and alignment while retaining bold, italic, scripts, character styles, and structural properties. `clear_conflicting` clears properties supplied by the target style, its base styles, document defaults, or explicit role overrides; emphasis remains unless the role explicitly overrides it. Nested hyperlink runs are included.

## Cover and caption prototypes (#65, #69)

Named styles stay authoritative unless the caller opts in. `--preserve-metadata-prototypes` keeps detected cover samples, including Normal paragraphs with direct formatting and paragraphs that already use a named role style. `--preserve-caption-prototypes` keeps discovered figure and table caption samples independently, including paragraph formatting and the longest neutral run. The two flags do not change each other. `--standalone-style manuscript` is the neutral preset for a conversion without a template. `legacy` remains the default, so a Markdown level-one heading still becomes Heading 2 unless that preset is selected.

When a detected cover sample uses a different paragraph style, and the selected style is unused or the sample carries direct alignment, size, emphasis, or color, the conflict is recorded in `rendering.metadata_style_conflicts` (and copied under `verification`) and emitted as a `UserWarning`. The DOCX still uses the named style, so existing documents stay stable. Clear the conflict with `--preserve-metadata-prototypes` or by assigning that role a paragraph style in `--style`. `rendering.caption_prototype_roles` lists the caption roles that adopted a sample. See [template roles and layout](template-layout.md).

## Table numbers (#66)

`Table: Measurements.` is still numbered automatically. To keep an authored number, put `Table 5. Measurements.` on the line immediately before the table. That caption keeps its number and the `table_caption` role in the DOCX and in the assembly manifest (`tables[].numbering` is `authored` or `generated`). `--numbering-prefix` is concatenated with the generated number exactly as supplied.

`Table: Table 5. Measurements.` no longer renders as `Table 1. Table 5. Measurements.`. It fails with `table.caption_ambiguous` before an output file is published. Use the bare numbered line, or remove the authored number. If an automatic number would reuse an authored label, the generator skips that label and warns `table.number_collision`. Duplicate authored labels still fail.

The Markdown semantic adapter writes an automatic caption back as `Table: ...` and an authored caption back as `Table 5. ...`, so reading that Markdown again restores the caption role.

## Image alt text (#68)

Standalone `md2docx` used to print image alt text as a caption paragraph and also print a following caption. The following caption is now the only visible caption, as in template assembly. The alt text is stored on the drawing description (`wp:docPr/@descr` and `pic:cNvPr/@descr`).

An image with no following caption still uses a descriptive alt as its visible caption. Standalone conversion prints that alt text. Template assembly uses it as the caption body and applies the next figure number, which is unchanged. An empty alt does not create a caption. An alt that is only a filename is not printed; add an explicit caption paragraph when that text should be visible. `add_image(doc, path, caption)` still prints `caption`. Pass `alt=` when the accessibility text differs from the visible caption. `figures[].alt` in the assembly manifest is the authored alt text.

## Table layout (#67, #70, #71)

Pipe-table alignment markers (`:---`, `:---:`, `---:`) are written on header and body cells. An unmarked separator does not replace a template style's alignment. Standalone documents still default an unmarked column to left. The Markdown semantic adapter and a DOCX read both keep explicit left, center, and right alignment; a cell without direct `w:jc` stays unmarked.

`--table-span` defaults to `column`. Tables keep fitting the active column, however many columns they contain. `page`, or a per-table `Table span: page` / `|span=page` marker, uses the printable page width. In a multi-column section the caption, table, and its associated notes share one continuous full-width section and the previous column count is restored. A one-column section does not gain extra breaks. `--table-span` requires `--template`. `widths=fixed` (default) and `widths=proportional` both fill that target width.

`--table-grouping` defaults to `auto`. Repeated labels under the documented grouping headers still merge, and repeated values in other columns do not. `off`, or a per-table `grouping=off` marker, leaves every Markdown cell as its own DOCX cell. Existing callers that omit the option keep automatic grouping. TeX conversion stays on that automatic policy.

## Table notes (#63)

`--table-notes` defaults to `legacy` so existing manuscripts keep historical recognition: `Table note:` / `Table foot:` lines and post-table `[a]` heuristics. Opt into `--table-notes explicit` for declaration-only notes that stay scoped to the preceding table. Escape a literal directive with a leading backslash. Table notes remain body paragraphs; they are not Word page footnotes. See [template roles and layout](template-layout.md).

## Assembly sidecars (#72)

`md2docx --template` now puts `<stem>.manifest.json` and `<stem>.sha256` in `_manifests/` within the DOCX output directory when no destination flag is set. Update paths in build scripts and in `--citation-base` references. To use the previous adjacent layout, pass `--sidecar-dir` with the DOCX's output directory. An explicit `--manifest-dir DIR` or `--checksum-path FILE` can still override just one path. The Python equivalents are `manifest_dir`, `sidecar_dir`, and `checksum_path` on `write_assembly_sidecars`.

The checksum records the hash of the finished DOCX. With the default layout its filename is relative to the checksum and starts with `../`. After an external rewrite, `refresh_assembly_sidecars` looks in `_manifests/` first and falls back to existing adjacent sidecars. The `contract` and `deliver` bundle layouts continue to use adjacent per-document sidecars. [Template roles and layout](template-layout.md)

## Template splice markers and form verifiers (breaking)

The package no longer ships section labels, field names, or institution names from any consumer's application form.

- `docforge.markdown.launcher.replace_report_and_resume` now requires `start_marker` and `end_markers` as keyword arguments. It has no default markers. A call that omits them raises `TypeError`. An empty `start_marker`, an empty `end_markers`, or any empty or whitespace-only entry in `end_markers` raises `ValueError`, because an empty marker would match a blank paragraph and truncate the template there; passing a bare string as `end_markers` raises `TypeError`. Pass the paragraph texts of your own template, for example `replace_report_and_resume(template, generated, start_marker="Body", end_markers=("Appendix",))`. The splice behavior is unchanged, except that hyperlinks in the spliced blocks now keep working: their relationships are re-created in the template package.
- `docforge.markdown.launcher.verify_retained_metadata`, `verify_english_abstract_font`, and `find_abstract_value_cell` are removed. They checked fixed fields and fonts of one application form and had no callers in the package. Keep such checks in the consumer repository, and supply the field labels and expected fonts there.

None of these names were exported from `docforge.markdown` or listed in `__all__`.

## Verify before publish

Generated files are built at a staging path beside the destination, checked there, and moved into place with `os.replace`. `docforge.publish.publish_file(staged, dest, verify=..., overwrite=...)` is the shared primitive. A failed build or check leaves no partial or unverified file at the destination, and an existing destination is unchanged. A staged file that is, or aliases, the destination (same path, a symlink or hard link to it, or a case-only spelling on Windows) raises `ValueError` before anything is moved or deleted.

`publish_files` replaces several files one after another with best-effort rollback. If a later replacement fails it tries to restore the previous files and reports any restore that failed. It is not a multi-file atomic transaction: a crash during the loop, or a concurrent reader, can see a mix of previous and new files. Staged files that alias a destination in the set, and destinations that alias each other, raise `ValueError` before anything changes.

- `Package.write` (used by `redline`, `md-build`, and `apply-delta`) writes the ZIP to a staging file, checks member CRCs, and then replaces the destination. `overwrite` keeps its meaning.
- `md2docx --template` / `assemble_markdown_template` save, post-process, restyle, and run `verify_template_output` on the staged DOCX. A failed verification raises and the destination is not created or replaced. The assembly sidecars are written afterwards and hash the published bytes.
- Standalone `md2docx` checks the staged DOCX (ZIP CRCs, heading outline levels, image and hyperlink relationships) before publishing it.
- `roundtrip` publishes the DOCX, its audit receipt, and an optional redline with `publish_files` after every check passes (sequential replace, best-effort rollback).
- `convert`, `write`, and `restyle` build every DOCX at a staging path, run `audit()` on the staged file, and publish only when the status is not `fail`. This covers `EXACT_REUSE`, `REBUILD` (with or without `style=`), and preserve-mode `SOURCE_PATCH`. A failed audit raises `docforge.adapters.protocol.AuditFailedError` and the destination is not created or replaced. The error is a `ConversionError` with code `AUDIT_FAILED` and also a `docforge.publish.VerificationError`; its `report` is the failing `ValidationReport` and `diagnostics` its findings. `warn` and `unavailable` are published and returned in `result.validation`. Previously a `REBUILD` wrote the final file first and returned a failed audit in `result.validation`, and `restyle` raised a plain `ConversionError` (`AUDIT_FAILED`); code that catches `ConversionError` keeps working. The semantic Markdown and LaTeX writers, which already audited before writing, raise the same error type.
- `docforge convert` and `docforge restyle` exit 1 when the staged output fails verification, print the diagnostics to stderr, and publish nothing. They also exit 1 when the returned validation status is `fail` (a DOCX to Markdown or LaTeX export, which is checked after it is written).
- `convert(docx, md)` and `convert(docx, tex)` now report a real validation of the written file instead of a fixed `pass`: a missing or non-UTF-8 export is `fail`, a blank export is `warn`.

Mode labels now name what ran. `convert(md|tex, docx, style=...)` and `write(..., style=...)` on a semantic document report `REBUILD` (they previously reported the restyle step's `SOURCE_PATCH`). An edited `roundtrip` bundle reports `source-patch` in the returned `mode` and in the public receipt (previously `rebuild`); `legacy_mode` stays `source-package-patch`.

## Intentionally unchanged

Legacy `md2docx` and `tex2docx` stay, including when no StyleProfile is passed.

Comment ids in a reversible bundle still keep `cN` as Word id `N`. A non-numeric id now skips every `cN` already present in the Markdown, including when that note appears first. The previous scanner looked for backspace characters, so it never saw those numbers.

## Checks

`pytest` is the executable check. It does not render pages.

`tests/test_contract.py::test_contract_accepts_dotx_and_publishes_final_output_descriptor` checks the package and manifest with rendering turned off, so it runs without Word or LibreOffice.

`tests/test_contract.py::test_contract_runs_redline_render_and_consistent_manifest` is the LibreOffice render gate inside contract publication. When `soffice` is absent the test is skipped. A skip is not a pass.

`tests/test_render_gates.py` calls `docforge.gates.render.layout_gate`. `status=skipped` does not count as a pass (`counts_as_pass` is false). Word visual parity is `passed` only when the resolved engine is Word and Word wrote a PDF. LibreOffice can pass its own render gate while `visual_parity` stays `not-passed`. On this runner Word and `soffice` were both absent, so both gates were skipped and Word visual parity is not passed.

Run them where the engines exist:

```bash
pytest tests/test_render_gates.py -q
pytest tests/test_contract.py::test_contract_runs_redline_render_and_consistent_manifest -q
```

`python -m docforge.bench --iterations 3` is the controlled bench. Numbers from this runner are in `docs/bench.md`. No measured operation rose by 25% in wall time or peak RSS. Package sizes were unchanged.

Pandoc is required for display-math OMML and for DOCX export tests that invoke it. PyMuPDF is required only for the PDF-figure regression; without it that test is skipped and a PDF figure raises instead of becoming a missing-figure placeholder.

Optional dependencies are declared as extras: `pdf` and `tex` (PyMuPDF), `pipeline` (PyYAML), `word` (pywin32, Windows only), and `tests` (which now includes PyMuPDF). The `tex` extra no longer installs `bibtexparser` or `numpy`, and `plot` no longer lists `numpy` directly; nothing in `src/` imports them. `.github/workflows/tests.yml` runs the suite with Pandoc 3.1.11.1 and sets `DOCFORGE_REQUIRE_PANDOC`, so a missing or different Pandoc fails CI instead of skipping. Its render job sets `DOCFORGE_REQUIRE_LIBREOFFICE=1` for the LibreOffice gates above.

## Pair corpus

Slice toward epic #50. This note does not close the epic.

Synthetic fixtures live in `tests/fixtures/pairs/`. `pytest tests/test_pair_corpus.py` runs the six-pair matrix. `pytest` runs that file with the rest of the suite. Constructing and validating a `SemanticDocument` still does not import Pandoc, Word, or LibreOffice.

| Pair | What this slice locks |
| --- | --- |
| MD → DOCX | API and CLI on `layout.md`. Heading text, emphasis, subscript, inline math text, table grid, figure SHA-256, and list item text. `body-style.yaml` keeps paragraph text and sets the body size. |
| DOCX → MD | Semantic read of `native.docx`, plus `export --fidelity preserve` for the reversible bundle. Readable Pandoc Markdown when Pandoc is installed. |
| TeX → DOCX | API and CLI on `layout.tex` with `refs.bib`. Section, emphasis, table, figure bytes, and legacy citation and cross-reference numbers. |
| DOCX → TeX | Pandoc LaTeX for `native.docx` when Pandoc is installed. Text-box geometry stays on the loss report; Pandoc may project its text into the document flow. |
| MD → TeX | `semantic.md` matches checked-in `semantic.tex` and the shared semantic view, including math, citations, and cross-references. |
| TeX → MD | That same view, then back to TeX. |

`loss_policy=error` refuses a missing image (`resource.missing`), an unknown TeX command or environment (`latex.unsupported_command`, `latex.unsupported_environment`), and a DOCX text box (`docx.textboxes`). The destination is left untouched and the CLI exits 2. Sources are not modified.

Citation commands come from one table shared by every path (see [the round-trip contract](roundtrip-contract.md#citation-commands)). Legacy `tex2docx` now numbers `\citep` like `\cite`; before, it printed the bare key. It also emits a `tex.unrendered_command` `UserWarning` for each text-mode command it drops to plain text, such as `\citet` or `\footnote`. Template-backed Markdown now also numbers `\mainref`. The semantic LaTeX reader reports unknown commands in headings, list items, quotes, captions, table cells, and the title, not only in paragraphs.

Citation numbering with a citation base changed for template-backed Markdown (`--citation-base` / `citation_base_path`). It now matches `tex2docx`: only `\mainref{key}` takes the inherited number from the base manifest. `\cite{key}` and `\citep{key}` always get the document's own number (`S1`, `S2`, ...), even when the key is in the base, and the key then appears in the local reference list. Before, every command took the inherited number. To keep a main-text number in a supplement, write `\mainref{key}`. Template-backed Markdown also refuses an unsupported citation command (`\citet`, `\citep[p.~5]{k}`) with a `ValueError` instead of printing it verbatim.

The semantic `citation` inline now records its `command` (`cite`, `citep`, `mainref`), and the Markdown and LaTeX writers emit it instead of always writing `\cite`. The generated LaTeX preamble adds `\providecommand` fallbacks for `\citep` and `\mainref`. `convert` and `write` to DOCX now put `citation.unresolved` losses on the returned report: every citation on the no-template Markdown path, and every key missing from `bib` on the LaTeX path. The semantic Markdown reader reports unsupported citation commands as `citation.unsupported_command` losses. With `loss_policy=error` these conversions now refuse to publish. A conversion that applies a `style` profile now also keeps the reader's diagnostics on the returned report.

A TeX `tabular` column specification is not a cell. The `l`, `c`, and `r` letters are stored on each semantic cell as `alignment` (`left` / `center` / `right`), matching Markdown pipe markers, and the LaTeX writer emits the same colspec. Vertical rules and other non-alignment preamble tokens are ignored when extracting those letters. Legacy `tex2docx` maps the same letters to direct `w:jc` on cell paragraphs (keeping the existing colspan / `\quad` left exceptions). A bare `tabular` (no `table` wrapper) also becomes a Word table on that legacy path. A table caption on the semantic tree writes back as `\caption{...}` inside `\begin{table}...\end{table}`. Display `align` is written as `align` with `amsmath`, not nested inside `equation`. `pdflatex` or `latexmk` compiles that fixture when one is installed; a missing engine skips the compile check, and that skip is not a pass. `\label` and `\ref` round-trip in the semantic inline codec. A `\label` inside `figure` or `table` is reported as `latex.float_label` and is not a semantic node. The legacy TeX renderer still resolves those labels when the loss policy is `warn`.

Legacy Markdown `#` is Word Heading 2. A TeX `\section` is Heading 1. Legacy lists are paragraphs. The DOCX reader does not declare list or citation nodes. OMML is `docx.omml`, not TeX.

Pandoc goldens are `tests/fixtures/pairs/goldens/`. Exact normalized text is compared when the installed Pandoc matches `pandoc-version.txt` (3.1.11.1). Another installed version skips that byte comparison after the structural checks. No Pandoc skips the golden tests. Display-math DOCX cases skip unless Pandoc is 2.9.2.1, 3.1.11.1, or 3.9.0.1. A skip is not a pass.

Markdown ↔ TeX round-trips compare the semantic projection. Round-trips through DOCX compare heading text, emphasis, and table cells. They do not require DOCX byte identity.

## This slice and what remains

Slice toward epic #50. This note is not the acceptance gate for that epic.

Matrix boxes exercised here:

| Box | Evidence |
| --- | --- |
| B. SOURCE_PATCH content edits | Paragraph and heading replace, insert, and delete. `word/document.xml` is the only changed part. Media bytes stay equal. |
| B. No silent reconstruction | `fidelity=preserve` on an unsupported edit raises `UNSUPPORTED_PATCH` and leaves the destination untouched. Semantic mode can still rebuild. |
| StyleEngine template source | `StyleProfile.template` copies named styles. An invalid template fails closed. Role font overrides still win. |
| StyleEngine authority | Template-backed Markdown inherits typography; explicit flags and profile overlays can override it. |
| D. Render evidence | LibreOffice and Word gates report `skipped` or `passed`. Word visual parity is not passed on this runner. |
| D. Bench | `docs/bench.md`. No measured case rose by 25%. |
| RT-CONTENT | Patched paragraph text changes; sibling paragraph properties stay. |
| RT-STYLE | Template definitions and role overlays; profile authority over historical stamps. |
| RT-REL / RT-MEDIA | Patch leaves relationships and media parts byte-identical. |
| RT-UNSUPPORTED | Tables, figures, opaque blocks, and other unsupported edits are refused. |
| RT-EXACT | Unchanged DOCX copy is still byte-identical. |

Still open for the epic ledger:

- Word visual parity. Word was unavailable here, so it is not passed.
- A LibreOffice page render on a machine with `soffice`. The skip on this runner is not a pass.
- `SOURCE_PATCH` for tables, figures, fields, math, revisions, comments, headers, and footers.
- Legacy `md2docx` and `tex2docx` remain the DOCX builders until a deliberate deprecation.
- A `\label` inside `figure` or `table` is still the diagnostic `latex.float_label`. It is not a semantic node.
- Pixel-identical pagination across Word, LibreOffice, and LaTeX.

### Inspect evidence before technical identifiers

The native HTML inspector now opens with the selection and available evidence
connections. Full reference strings, selectors and digests are still present
under **Verification details**, which starts closed. No change to existing
bindings, lockfiles, source syntax, or the `df-metadata` handle contract is
needed. Recompile old offline pages to opt into the new presentation: their
bundled script and content-security policy remain version-specific.
