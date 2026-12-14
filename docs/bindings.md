# Data bindings in manuscripts

A binding names one author-supplied occurrence and one scalar datum. Its
occurrence stays the same when the datum's version or the surrounding prose
changes. Use a different occurrence id for each use in the same document.
The enclosing document id distinguishes identical local ids in the main
manuscript and supplement.

## Native source syntax

Markdown uses an inline marker in prose or a table cell.

```markdown
The measured mean was {{df mean-text data:summary#/mean decimals=2}}.

| Case | Measurement |
| --- | --- |
| a | {{df cell-a data:values#row[case=a]/value decimals=2}} |
```

The prose marker in real source is written without backticks. The Markdown
adapter treats code spans, fenced and indented code, math, and comments as
literal contexts. Quote a reference with spaces using single or double quotes. Markdown image files must be confined to the authoring workspace.

LaTeX uses a command with optional formatting arguments.

```latex
The measured mean was \dfbind[decimals=2]{mean-text}{data:summary#/mean}.

\begin{tabular}{ll}
Case & Measurement \\
a & \dfbind[decimals=2]{cell-a}{data:values#row[case=a]/value} \\
\end{tabular}
```

The LaTeX adapter projects the body using the semantic LaTeX reader.
It ignores markers in comments, math, verbatim and listing environments,
and inline verbatim or listing arguments. Use the staged resolved TeX file as the native
compiler input. The staging pass replaces supported source markers with
escaped plain-text values, keeping comments, math and the preamble. Compile
with the original resource paths available, for example by placing the
staged file next to the source. The native engine remains responsible for
the author's fonts, preamble, layout and Unicode text support.

Use `data:<id>` for a scalar artifact, a JSON Pointer after `#` for a JSON
member, or `#row[key=value]/column` for a keyed table cell. An explicit
```text
data:summary@sha256:<64 hex digits>#/mean
```
requires that exact version. An unversioned reference uses the resolver's
accepted snapshot. Data can appear with the same rounded presentation while
the version and provenance change.

| Option | Behavior |
| --- | --- |
| `decimals=2` | Round to this many decimal places. |
| `sig_figs=3` | Round to this many significant figures. |
| `uncertainty=plus-minus` | Display uncertainty as ±. Also accepts `parenthesis` or `none`. |
| `unit=K` | Use the declared conversion to K. `unit=false` suppresses the unit. |
| `span="-1.25"` | Do not replace the marker with the value. The slice must occur once in the nearest preceding formula and must equal the value after unit conversion, rounding and formatting (`1.20` is not `1.2`; a Unicode minus matches `-`). It must also be one visible scalar in the MathML, such as a number or a minus sign beside that number. A fraction, script, root, or phantom is not flattened into that scalar. A second span that overlaps one already bound, such as ``1.25`` inside ``-1.25``, is not a handle. A mismatch or a span that is not rendered is an error in a strict build. A mismatch is marked in a draft and is not a current handle. The formula text is not rewritten. |

`span` is for a measured or fitted constant inside math. The marker stays outside the math delimiters, because the marker scan does not read formulas and a marker is not TeX. Arbitrary numbers in a formula are not data. Put a word after the marker when it would otherwise be the end of the line, so removing it does not change the paragraph.

Formatting options apply to quantities. Text and Boolean values display as
plain text. Select a scalar member or cell when the artifact contains a
record or array.

## Python API

Create the resolver from the accepted lock. Paths in a caller's registry
and evidence receipts are workspace-relative. For a historical replay,
use a workspace with the original files and the accepted lock from that build.

```python
from pathlib import Path

from docforge.bindings import read_bound_source
from docforge.data import DataResolver, candidate_lock, read_registry, recorded_run
from docforge.html import check_html_contract, render_document

workspace = Path("binding-example")
workspace.mkdir()
with recorded_run(workspace, id="measure") as run:
    run.write_json("summary", "summary.json", {"mean": {"value": 1.237, "unit": "K"}})

registry = read_registry(workspace)
accepted = candidate_lock(workspace, registry)
resolver = DataResolver(workspace, registry, accepted)
source = workspace / "main.md"
source.write_text("The mean was {{df mean-text data:summary#/mean decimals=2}}.\n", encoding="utf-8")

result = read_bound_source(source, document_id="main", resolver=resolver, required=("mean-text",))
assert result.ok
assert result.occurrences[0].display == "1.24 K"
assert result.usage[0]["consumer"] == "occurrence:main/mean-text"

page = render_document(result.document, document_id="main", inspection=result.inspection,
                       source_revision=result.source_revision, asset_root=source.parent)
assert check_html_contract(page.html).ok
```

`read_bound_source(source, *, document_id, resolver, strict=True, required=(), exemptions=(), authorize=None)`
returns a `BindingResult`.
Use `document` for the projected tree, `inspection` for HTML metadata,
`source_revision` for the digest of the original bytes, and `resolved_source`
for staged native Markdown or LaTeX text. Each resolved occurrence has its
exact resource ref and displayed value. `usage` contains `docforge.usage.v1`
records of the versions actually used, suitable for data impact queries.
The projected tree is generated for rendering. Keep editing the native source.

Strict callers require `result.ok` before any publication. Draft callers
can display the projection and `diagnostics` together. A draft resolver can
show an available stale value with a stale handle. Unreadable or unauthorized
evidence produces a placeholder. Restrict publication with
`authorize(ResourceRef) -> bool`. The function is called on the requested and
resolved versions before the value appears in the projection. Unauthorized
upstream refs are omitted. Producer parameters are withheld when a custom
authorization filter is active.

Pass local ids such as `("mean-text",)` or fully scoped ids such as
`("occurrence:main/mean-text",)` in `required`. These are the scientific
occurrences the caller requires for release. Review exemptions explicitly
with `review_exemption(occurrence, source_revision=..., reviewer=..., reason=...)`.
It makes a `binding.exemption` receipt with an attributed human or agent
reviewer and a source-revision input binding. Supply that receipt in
`exemptions` to waive a missing required occurrence in that exact revision.
Keep the receipt through the ordinary `docforge.contracts.write_receipt`
path when it should survive the build. The gate checks the receipt's
scope, source revision and attribution. Authentication belongs to the
review process. A present invalid marker still needs correction.

## CLI and staged output

Staged Markdown is written for the native `docforge.api.read` adapter.
It uses inline code spans where needed to protect literal punctuation,
boundary spaces, and a categorical value's first token at the start of a
line. For example, `Table: model notes` and `- recorded remark` stay in their
authored paragraph, and a pipe in a value stays in its table cell. Native
readback checks the document structure and visible text against the binding
projection. The protective spans may render in a monospace font in staged
Markdown. The projected tree displays values as text with inspection handles.
Other Markdown readers may handle literal spans and table syntax differently.

Markdown reports `binding.markdown_literal` when exact readback fails.
For example, the reader normalizes em dashes before inline parsing. Multiple
literal backticks have no supported encoding, and a closing bracket inside a
bound link label can conflict with the authored link syntax. Use ordinary
prose or a table cell when surrounding syntax conflicts. Strict binding
blocks publication for these values. Draft binding shows a placeholder
when it can preserve the source structure. Staged TeX uses its own escaping
and follows the native compiler guidance above.

```sh
docforge bind main.tex --workspace . --document-id main --required mean-text \
  --output main.resolved.tex --usage main.usage.json
```

Use `--registry` or `--lock` to name a workspace-relative alternative.
`--draft` enables draft resolution and `--json` prints diagnostics and
inspection data. Repeat `--allow` to limit the scope of references, and
`--exemption` to load attributed workspace-relative receipts. With no
output flags the command checks the source without writing a deliverable.
A requested native output gets a SHA-256 sidecar. A strict failure leaves
all existing outputs intact. The accepted data lock stays unchanged.

`write_binding_outputs(result, source=..., output=..., usage=..., force=False)`
provides the same staged publication in Python. It verifies the source
revision and refuses to write to the authoring file. Choose output paths
beside the source when native relative resources must continue to resolve.
