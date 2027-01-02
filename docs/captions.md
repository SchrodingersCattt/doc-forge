# Structured captions (`docforge.captions.v1`)

Optional. Ordinary inline Markdown captions keep working, and no project has
to adopt the JSON file. `md2docx` and `contract` read the sidecar directly;
`docforge captions` only writes the resolved Markdown for review or other tools.

```text
docforge md2docx main.md -o main.docx --captions captions.json --figure-manifest figures/response.json
docforge captions main.md --captions captions.json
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
| `metadata` | object for methods or provenance; recorded in the manifest, never printed |

Text fields are single-line inline Markdown and are copied unchanged, so math,
emphasis, superscripts, links and citations keep their meaning. Alt text stays
in the image's `![...]` and is not printed. Table footnotes stay in Markdown as
`Table note:` lines. Unknown fields are rejected.

## Markdown

`{{caption:ID}}` stands on its own line: after the image for a figure, before
the table for a table. `{{ref:ID}}` prints `Figure 1` or `Table 1`, and
`{{ref:ID.a}}` prints `Figure 1a`. References also work inside caption text.
Inline code, fenced code and comments are left alone.
Anywhere else, any other spelling (`{{ref: a}}`, `{{Ref:a}}`, a
`{{caption:...}}` inside a sentence) is an error. Caption fields must be
single-line, without HTML comments, and JSON keys may not repeat.

The command fails, writing nothing, on a second caption source for the same
target (including `图 1`, `表 1`, `Supplementary Table 1.` and a caption below
the table), an id placed twice, duplicate panel labels or ids, or an unresolved
caption or panel reference. Build commands reject a source that still holds a
`{{caption:...}}` line.

## Numbering and panel checks

Numbers follow the renderers' document-order counters. Pass the sources in
build order with the same `--numbering-prefix` as the build. With
`--end-matter-placement end`, moved figures are numbered where they are
printed. `--skip-images` keeps the numbers of the full document. A figure that
is not placed has no number, so a reference to it fails.

Main and SI are separate builds. Give the other document's sources with
`--companion` (repeatable), its prefix with `--companion-prefix`, and
`--companion-end-matter-placement end` if its build uses that. Equal numbers in
both documents are an error, and so is a figure inside `# Abstract` when
captions are structured:

```text
docforge md2docx si.md -o si.docx --captions captions.json --numbering-prefix S --companion main.md
docforge md2docx main.md -o main.docx --captions captions.json --companion si.md --companion-prefix S
```

With a matching `--figure-manifest` file, panel ids must equal the declared panels in
order, and a mismatch fails. Without one the manifest records
`"panel_check": "unverified"`. No pixels or OCR are inspected.

## Reversible bundles

A `docxmd` document in `bundle.json` may name its sidecar, and `md-build`
reads it. Paths are bundle-relative.

```json
{"id": "si", "captions": "captions.json", "caption_prefix": "S", "caption_companion": "main"}
```

`caption_figures` lists figure declarations. Bundle captions are literal text,
so a structured caption takes the number after the previous caption of its
kind. A bundle whose hand-written captions would then duplicate or skip a
number, or are not in the `Figure N.` form, is rejected. The directive keeps the attribute line below it:

```text
{{caption:fig-response}}
{: .CaptionClass}
```

Caption text in a bundle follows the
[bundle inline syntax](docxmd-syntax.md), which has no `$...$` math.
`md-build` writes `<output>.captions-manifest.json`. The directive and sidecar
stay the editable source; `md-export` of a built DOCX gives literal captions.

## Delivery profiles

A `deliver` artifact (or `shared`) takes `captions` and `caption_figures`.
`caption_companion` names the other artifact, and its inputs and
`numbering_prefix` are used for references.

```json
{"article": {"inputs": ["main.md"], "template": "t.docx", "captions": "captions.json",
             "caption_companion": "supplement"}}
```

## What is recorded

The record holds SHA-256 digests of the sources, resolved text, sidecar, figure
declarations and companions, plus each target's number, source line and
sidecar JSON pointer. A template build stores it in the assembly manifest
(`structured_captions`, with file descriptors under `inputs`). A standalone
`md2docx` writes `<output>.captions-manifest.json`. `docforge captions` writes
`<name>.resolved.md` beside each source and
`<first>.captions-manifest.json`. Edit the sources and the sidecar, never the
resolved files.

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
