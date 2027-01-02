# Evidence, figure and caption gates

`docforge gate evidence` and `docforge gate figures` are source checks for
CI. Like the other gates, each finding is one line on stderr, and the exit
code is the result:

| Exit | Meaning |
| --- | --- |
| 0 | No findings |
| 1 | At least one finding |
| 2 | Usage or input error: a bad option combination, a missing or unreadable input, or an invalid config |

## `gate evidence`

```bash
docforge gate evidence DRAFT --sources PATH [--sources PATH ...] [--config gates.json]
docforge gate evidence DRAFT --sources PATH --repair -o REPAIRED
```

The gate reports each number and DOI in `DRAFT` that the source pack does
not contain. A finding looks like this:

```text
draft.md:12: evidence.unattested-number: value 'p < 0.05' does not appear in the sources
draft.md:30: evidence.unattested-doi: DOI 10.1000/example does not appear in the sources
```

The detection is regex based and deliberately simple. It shows where a
draft needs a source. It does not prove that a value is correct.

The gate is a numeric and DOI occurrence check, not a check of scientific
claims. It does not read what a value is said about. If a source says
`Compound A melts at 350 K`, then `Compound B decomposes at 350 K` in the
draft is attested. A pass means only that every checked value occurs in the
sources.

### Sources

`--sources` takes a file or a directory and can be repeated.

- A directory is read recursively. Only files with a text suffix are read:
  `.txt`, `.md`, `.csv`, `.tsv`, `.json`, and `.tex`. Other files in a
  directory, such as PDF, images, or office files, are skipped. A directory
  with no text file is an error.
- A file named directly must have one of those suffixes. Any other suffix is
  an error.
- A missing path is an error.
- Files are decoded as UTF-8. A byte-order mark is allowed. Invalid UTF-8 is
  an error that names the file.
- The draft is never read as a source, so it can't attest its own values.
  This also holds for a link to the draft, a hard link, or a case variant of
  its path on a case-insensitive file system. When a source directory holds
  the draft, as in `--sources .`, the gate skips it and prints a `note:`
  line on stderr. A note is not a finding. Naming the draft itself in
  `--sources` is a usage error (exit 2). The `--repair` output path is never
  read as a source either.

From Python, pass the draft to `read_sources(paths, exclude=[draft])`.
`select_source_files(paths, exclude=[draft])` returns the files it would
read and the files it skips.

The draft is decoded the same way.

### What counts as a value

A value is a number with its optional sign, thousands separators,
uncertainty, exponent, unit, and comparator. These are single values:
`12.345(6) Å`, `1.2e-3 Pa`, `1.2×10^-3 Pa`, `-5 °C`, `1,234`, `p < 0.05`,
and `n = 30`.

A value is checked when it has a unit, a comparator, or a label, or when it
has a decimal point, a thousands separator, an exponent, an uncertainty, or
at least three digits. A bare one- or two-digit integer is not checked.

A number that runs into a word or a file extension is not a value: `3D`,
`2nd`, `fig_0012`, `v1.2`, and `0012.png` are ignored.

The built-in units are SI-style units and prefixes (`mg`, `mL`, `nm`, `K`,
`°C`, `eV`, `MPa`, `mol`, `M`, and so on), `%`, `‰`, `ppm`, `ppb`, `wt%`,
`Da`, `dB`, and `rpm`. Single letters that often label things in prose
(`A`, `S`, `d`, `l`) are not built-in units. Add units with the `units`
config key.

### Canonical form and matching

Each value becomes `(label, comparator, number, unit)`.

- The number is compared as a decimal. Thousands separators, trailing zeros,
  and the exponent spelling do not matter: `1,234` equals `1234`, `0.250`
  equals `0.25`, and `1.2×10^-3` equals `1.2e-3` and `0.0012`. A value with
  an uncertainty keeps its digits as written, so `12.345(6)` matches only
  `12.345(6)`.
- The unit is compared after Unicode NFKC normalisation and with spacing
  removed. So `℃` equals `°C`, `％` equals `%`, `cm³` equals `cm3`, and
  `µ` equals `μ`. `ml` is read as `mL`, and `u` is read as `μ` in `ug`,
  `uL`, `um`, `us`, and `uM`. Other units are case-sensitive.
- The comparator is one of `<`, `>`, `≤` (or `<=`), `≥` (or `>=`), `=`,
  `≈` (or `~`), and `±` (or `+/-`).
- The label is the single letter, with an optional digit or `_` subscript,
  before a comparator: `p`, `n`, `T`, `R2`, `T_c`. Labels are
  case-sensitive. An `=` with no label is dropped, so `= 5 mg` is the same
  as `5 mg`.

A draft value is attested when a source value has the same number and unit.
A comparator or label in the draft must also be in that source value. The
draft can drop a label or comparator that the source states, but it cannot
add or change one. A bare draft number with no unit, comparator, or label is
attested by the same number anywhere in the sources.

| Draft | Source | Result |
| --- | --- | --- |
| `p < 0.05` | `p = 0.05` | reported |
| `0.25 mg` | `0.25 g/cm3` | reported |
| `85 K` | `85%` | reported |
| `n = 30` | `30 samples` | reported |
| `n = 30` | `n=30` | attested |
| `298 K` | `T = 298 K` | attested |
| `0.25` | `0.25 g/cm3` | attested |
| `0.250 g/cm³` | `0.25 g/cm3` | attested |

A DOI (`10.NNNN/...`) is compared case-insensitively. Trailing punctuation
and an unbalanced closing parenthesis are not part of it.

### What is not checked

Numbers in these places are ignored:

- fenced code blocks and inline code
- link and image targets, link reference definitions, and bare URLs
- the section number of a Markdown heading, as in `## 2.1 Methods`
- citation brackets such as `[123]`, `[1-3]`, and `[1, 4]`, Pandoc
  citations and footnotes (`[@key]`, `[^note]`), and TeX `\cite`, `\ref`,
  `\label`, `\url`, `\href`, `\includegraphics`, and `\input` arguments
- cross-reference labels: `Figure 3`, `Fig. 3`, `Table 2`, `Eq. 4`,
  `Equation 4`, `Section 2.1`, `Scheme 1`, `Chart`, `Chapter`, `Appendix`,
  `Algorithm`, `§`, with an optional `Supplementary` or `Extended Data`
  prefix, an `S` prefix on the number, and lists such as `Figs. 2-4` or
  `Tables 1 and 2`. Add other words with the `reference_labels` config key.
  A list goes on after `and`, `to`, `,`, `&`, or a dash only with another
  label number. A number with a unit, an uncertainty, an exponent, or a
  comparator after it ends the list and is checked. So is a decimal number
  after a label without a decimal point. In `Figure 2 and 85 K`,
  `Figure 2, 350 K`, and `Table 1 and 12.345(6) Å`, the value is checked. A
  single letter right after a list number counts as a panel letter only if
  the first label has one, as in `Figures 3g and 3h`
- by default, a bare four-digit integer from 1900 to 2099, which is read as
  a year. With a unit or comparator it is checked as usual

DOIs in code are ignored. A DOI in a link target or URL is still reported,
but `--repair` does not rewrite it.

### Config

`--config` reads a JSON object. The keys can be at the top level, or under
`evidence` when the file is shared with other gates. An unknown key is an
error.

```json
{
  "evidence": {
    "placeholder": "[not provided]",
    "units": ["cases", "cells"],
    "years": "skip",
    "reference_labels": ["Box", "Panel"]
  }
}
```

| Key | Default | Meaning |
| --- | --- | --- |
| `placeholder` | `[未提供]` | Text that `--repair` puts in place of a value. It must be one non-empty line. |
| `units` | `[]` | Extra unit strings, added to the built-in list. |
| `years` | `"skip"` | `"skip"` ignores bare integers from 1900 to 2099. `"check"` checks them like any other three-digit-or-longer integer. |
| `reference_labels` | `[]` | Extra cross-reference words. A number right after one is ignored. |

### Repair

By default the gate only reads. It never changes the draft.

`--repair` also writes a copy of the draft to `-o/--output`. In the copy,
each reported value or DOI is replaced with the placeholder, except a DOI in
a link target or URL. These cases are usage errors (exit 2), and nothing is
written:

- `--repair` without `--output`
- `--output` without `--repair`
- an `--output` path that is the draft, a file named in `--sources`, a text
  file inside a `--sources` directory, or the `--config` file. A link, a
  hard link, or a case variant of one of these paths on a case-insensitive
  file system counts as the same file. A copy from an earlier run inside a
  source directory is a source file too, so write the copy elsewhere.
- an `--output` path that is a directory, or whose parent can't be created
  because an existing ancestor is a file

The output checks are those of `docforge.output.validate_output_path`. The
copy is staged beside the output path, checked against the repaired text,
and moved into place with `os.replace` by `docforge.publish.publish_file`. A
failed write leaves no partial file, and an existing copy stays as it was. A
missing output directory is created. Line endings are
kept, and the copy is written as UTF-8 without a BOM. The
findings are still printed, and the exit code is still 1 if there is any
finding, so a repair never makes the gate pass. Review the copy before you
use it.

The number is replaced together with its unit. A label and comparator stay,
so `p < 0.05` becomes `p < [未提供]`. When the placeholder ends with `]` and
the next character is `(`, `[`, or `:`, a space is added after the
placeholder. The result can't become a Markdown link, a reference link, or a
link definition.

## `gate figures`

```bash
docforge gate figures MANIFEST [--root DIR]
```

The manifest is JSON:

```json
{
  "files": [
    {"path": "fig1.svg", "sha256": "3a7bd3e2360a3d29eea436fcfb7e44c735d117c42d1c1835420b6b9942dd4f1b"}
  ]
}
```

Each `path` is relative to `--root`. The default root is the directory that
holds the manifest. Each listed file is hashed and compared with its
`sha256`. The comparison ignores case. The gate prints one line on stderr for
each problem:

| Message | Cause |
| --- | --- |
| `stale PATH` | The file's sha256 differs from the manifest. |
| `missing PATH` | The file does not exist. |
| `missing sha256 for PATH` | The entry has no `sha256`, or it is empty. |
| `absolute path not allowed: PATH` | The path is absolute or has a drive letter. |
| `path escapes root: PATH` | The path leaves the root through `..`, or through a link whose target is outside the root. |
| `manifest entry has no path` | An entry has no `path` string. |
| `manifest entry must be an object` | An entry is not a JSON object. |
| `manifest files must be a list` | The manifest has no `files` list. |

A manifest that is not valid JSON, or a missing manifest file, is an input
error (exit 2).

## `gate captions`

An opt-in delivery rule for figure and table captions. Without a policy,
nothing is checked and builds do not change.

```bash
docforge gate captions manuscript.docx --policy policy.json [--engine auto|word|libreoffice] [--report captions.json]
```

```json
{
  "caption_policy": {
    "figure_max_lines": 5,
    "table_max_lines": 5,
    "keep_with_figure": true,
    "allow_caption_page_split": false,
    "allow_font_shrink": false,
    "min_figure_scale": 1.0,
    "near_empty_page_fraction": 0.1
  }
}
```

The numbers are an example for one delivery profile, not a journal rule. An
omitted budget is not checked. `allow_font_shrink` accepts only `false`: the
gate never shrinks fonts, truncates text or changes the page. An unknown key
is an error. `min_figure_scale` (default 1.0, never resize) and
`near_empty_page_fraction` (default off) are described below.

The gate renders the DOCX and counts the lines of each caption in that PDF,
including the visible label. It does not estimate from character counts. It
needs Word or LibreOffice, and PyMuPDF (`docforge[pdf]`). The result holds for
the renderer that ran; LibreOffice results are not Word results.

### Captions and mapping

A caption is a top-level body paragraph with a caption style, or one that
starts with a `Figure 1.` / `Table 1.` style label next to its figure or
table. Captions may sit above or below; a run of caption paragraphs and
objects is read as "above" when it starts with a caption and ends with an
object, and as "below" in the reverse case. A caption paragraph directly after
another (a translation, a panel explanation) continues it. All drawings in one
group (panels) must be on the caption's page.

A caption maps to the PDF only when exactly one run of rendered lines spells
its text (spacing and hyphens are ignored). A figure maps to a PDF image by
displayed size and reading order. A table row maps when each of its cells is
spelled exactly. A caption with stacked math (fractions, matrices, n-ary
operators) is `unverified`, because its lines cannot be counted reliably.

Any other paragraph that looks like a caption (a caption style, or a label such
as `Fig 3` or `图2`), including one inside a table or content control, is
reported as `caption.unchecked`.

### Findings

| Code | Status | Cause |
| --- | --- | --- |
| `caption.line_budget` | failed | More rendered lines than the budget. |
| `caption.page_split` | failed | One caption on two pages. |
| `caption.figure_detached` | failed | With `keep_with_figure`, the caption is not next to its figure. |
| `caption.table_detached` | failed | The two table rows next to the caption are not on its page. |
| `caption.one_row_continuation` | failed | The last page of a captioned table holds one data row. Repeated header rows do not count. |
| `caption.near_empty_page` | failed | With `near_empty_page_fraction`, a later page uses less of the text height than that, and no forced page break starts it. |
| `caption.cannot_fit` | failed | Fixing only: figure and caption are taller than the text area even at `min_figure_scale`. |
| `caption.mapping`, `caption.figure_mapping`, `caption.table_mapping` | unverified | Missing or ambiguous mapping. |
| `caption.unchecked` | unverified | A caption-like paragraph that was not measured. |
| `caption.unidentified` | unverified | Figures or tables exist but no caption was identified. |
| `caption.renderer_unavailable`, `caption.render_failed`, `caption.measurement_unavailable` | unverified | No measurement was made. |

Exit 0 means `passed`; exit 1 means `failed` or `unverified`; exit 2 is an
input error.

Not covered: captions in text boxes, headers or table cells; vector (EMF/WMF)
figures and equation-only captions that do not map (they are `unverified`);
wide tables and figure width; and floating (anchored) figures.

Known limits of the measurements:

- Blank lines with line spacing of 1.5 or more between a figure and its caption
  can put them over 48 pt apart, which is reported as detached.
- Tables in the right column of a two-column page, and table rows that break
  across pages, are reported `unverified`.
- The near-empty check uses the margins of the last section for every page.

The near-empty check is a height threshold: it does not prove that a better
break exists. Table row checks match the cells of each row, so tables with math or generated numbering in cells are `unverified`.
Each caption record also has the section's `columns` and `column_span` (`full`
or a column number).

### Fixing the layout

```bash
docforge gate captions paper.docx --policy policy.json --fix-output fixed.docx
```

The copy gets keep-lines on captions (unless page splits are allowed),
keep-with-next between a figure and its caption and between a table caption and
its first rows, unsplittable first two rows, and the last two rows kept
together. Long tables still break between other rows. When figure and caption
are taller than the text area, the figure is scaled down, never below
`min_figure_scale`. Only a figure that the first render shows as detached from,
or splitting, its caption is resized. Text and fonts are not changed, and a line budget overflow
is left for the author. The input file is not modified.

In a pipeline, the stage kind `caption-layout` does the same. It consumes one
DOCX artifact and takes `caption_policy`, `output`, `artifact_id` and
optionally `role`, `engine` and `required` (default true). A failed result
fails the stage, so nothing is published; an unverified result does too when
`required`.

### In a pipeline

`docforge pipeline`, `docforge compile` and `run_plan` register the kind
`caption-policy` for `gates` and `validators`:

```json
{
  "id": "captions",
  "kind": "caption-policy",
  "required": true,
  "parameters": {
    "artifact": "paper.docx",
    "engine": "libreoffice",
    "caption_policy": {"figure_max_lines": 5}
  }
}
```

`artifact` is the id or role of a DOCX artifact. A `failed` result blocks
publication. An `unverified` result blocks it when the gate is `required`
(the default) or the release sets `warnings_as_errors`; otherwise it is a
warning. The manifest records the renderer, policy and per-caption lines,
pages, boxes and adjacency in a `caption.measured` diagnostic.

From Python, use `docforge.gates.caption_gate(docx, CaptionPolicy(...))`.
