# Structured captions (`docforge.captions.v1`)

Optional. Ordinary inline Markdown captions keep working, and no project has
to adopt the JSON file. `docforge captions` resolves a JSON sidecar into plain
Markdown, which the existing build commands then read.

```text
docforge captions main.md --captions captions.json --figure figures/response.json
docforge md2docx main.resolved.md -o main.docx
```

## Sidecar

```json
{
  "schema": "docforge.captions.v1",
  "captions": [
    {
      "id": "fig-response",
      "kind": "figure",
      "figure": "response",
      "lead": "Response of the model system.",
      "panels": [
        {"id": "curve", "label": "a", "text": "Signal against $t$."},
        {"id": "overview", "label": "b", "text": "Schematic, *not to scale*."}
      ],
      "references": "Adapted from \\citep{key1}.",
      "note": "Error bars show one standard deviation."
    },
    {"id": "tab-values", "kind": "table", "lead": "Fitted values."}
  ]
}
```

| Field | Meaning |
| --- | --- |
| `id` | stable target id, independent of the displayed number |
| `kind` | `figure` or `table` |
| `lead` | concise title (required) |
| `panels` | ordered `label` and `text`; `id` defaults to `label` |
| `references`, `note` | further visible caption text |
| `label` | tables only: authored number such as `Table S5` |
| `figure` | id of a `docforge.figure.v1` declaration; defaults to `id` |

Text fields are single-line inline Markdown and are copied unchanged, so math,
emphasis, superscripts, links and citations keep their meaning. Alt text stays
in the image's `![...]` and is not printed. Table footnotes stay in Markdown as
`Table note:` lines. Unknown fields are rejected.

## Markdown

`{{caption:ID}}` stands on its own line: after the image for a figure, before
the table for a table. `{{ref:ID}}` prints `Figure 1` or `Table 1`, and
`{{ref:ID.a}}` prints `Figure 1a`. References also work inside caption text.
Inline code, fenced code and comments are left alone.

The command fails, writing nothing, on a second caption source for the same
target, an id placed twice, duplicate panel labels or ids, or an unresolved
caption or panel reference. Build commands reject a source that still holds a
`{{caption:...}}` line.

## Numbering and panel checks

Numbers follow the renderers' document-order counters. Pass the sources in
build order with the same `--numbering-prefix` as the build (main and SI are
separate runs). References across separate runs are not resolved, and builds
that reorder or drop figures (`--end-matter-placement end`, `--skip-images`)
can number differently.

With a matching `--figure` file, panel ids must equal the declared panels in
order, and a mismatch fails. Without one the manifest records
`"panel_check": "unverified"`. No pixels or OCR are inspected.

## Outputs

Each source gets `<name>.resolved.md` beside it, so relative image paths still
work. `<first>.captions-manifest.json` records SHA-256 digests of the sources,
outputs, caption file and figure declarations, and each target's number and
source line. Edit the sources and the sidecar, never the resolved files. The
DOCX assembly manifest and the reversible `docxmd` bundle do not read this
sidecar.

## Migrating a caption

Before:

```markdown
![Plot of the response](figure.png)

Figure 1. Response of the model system. (a) Signal. (b) Schematic.
```

After, with the text moved into `captions.json`:

```markdown
![Plot of the response](figure.png)

{{caption:fig-response}}
```
