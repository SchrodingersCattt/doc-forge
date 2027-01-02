# Scientific workspace compilation

A pipeline can opt into the scientific build service by adding
`policy.scientific` to its existing spec. Documents, source paths,
dependencies and output formats still come from `documents`.
Backend profiles and overrides still come from `policy.compile`.

For example, this declaration builds a Markdown document from an accepted
data lock, a saved figure, an argument graph and an audit policy.

```json
{
  "schema": "docforge.pipeline.v1",
  "documents": [
    {"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]},
     "outputs": ["docx", "html", "pdf"]}
  ],
  "policy": {
    "compile": {"backends": {"scientific-pdf": {"engine": "libreoffice"}}},
    "scientific": {
      "registry": "docforge.data.json",
      "lock": "docforge.data.lock.json",
      "arguments": "docforge.arguments.json",
      "audit": {"policy": "audit.json", "artifacts": "artifacts.json", "receipts": "audit/receipts"},
      "targets": {
        "main": {
          "figures": {"trend": "figures/trend.json"},
          "public_evidence": ["data:summary#/mean", "data:points", "figure:trend/curve"],
          "required": ["reported-mean"]
        }
      }
    }
  }
}
```

Registry and lock paths default to those shown. Omit the audit or argument
entry when the project does not use it. Declare target-specific inspection
permissions as exact versionless reference texts, including a selector when
the document binds one. A selected value is read only after authorization.
Figure rows are interactive when the caller authorizes the figure's declared
data uses. This permission covers the plotted keys and columns of the saved
rows. A producing receipt's upstream references require their own entries in
`public_evidence`. The inspector applies the same permissions to binding and
argument metadata and shows the state and verdict of a recorded claim review.
Scene capabilities show their identifiers and status. Provider diagnostic text
stays local.
Withheld figure data uses the exported raster image. Put any required occurrences
and paths to exemption receipts in the corresponding target settings. See
[Data binding](bindings.md), [Saved figures](figures.md), and [Audit obligations](audit-obligations.md).

In Markdown, write `{{df reported-mean data:summary#/mean decimals=2}}`
to display the locked mean. A figure appears where you write
`![Observed points](docforge-figures/trend.png)`. The `docforge-figures/`
paths are reserved for images generated in staging. TeX uses its native binding
command and `\includegraphics{docforge-figures/trend.png}` inside a figure.
Each TeX figure environment in a scientific release takes one graphic. To
share a caption across panels, use one mixed-panel saved figure. To give each
graphic a caption, use separate figure environments. A draft preview of a
multi-graphic environment displays its first image and reports a warning.
A scientific target uses one canonical source. For a TeX supplement, declare
its primary TeX file as its own document source. Literal local `\input{file}`
and `\include{file}` commands expand relative to the containing TeX file before
bindings and figures are resolved. Graphics keep the primary source's native
search paths. Use workspace-relative paths and literal filenames. Missing files,
include cycles and unsupported include syntax block publication and produce
draft diagnostics. The manifest and HTML distinguish the canonical file digest
from the source revision that also binds all included file bytes.
For a binding authored in one source range, HTML identifies that file by its
basename and digest and reports the authored line. Bindings composed across
include boundaries keep their occurrence IDs and omit the authored locator.

The local CLI resolves saved
plots and raster assets. Python callers may pass explicit scene providers with
`figure_providers` to `compile_targets` or `preview`, using the same provider
objects as standalone figure export.

```sh
docforge preview main --workspace .
docforge compile main --workspace . --strict
```

`preview` builds local HTML with draft diagnostics and leaves the publication and
canonical inputs untouched. The JSON result gives the manifest location. Open
the corresponding HTML file next to it. Use `docforge.compile.compile_targets`
with the same declaration and a `BuildRequest` from Python. Strict compilation
requires current bound evidence and a valid argument graph for the selected
documents and the claims they rely on. Select another document in the same
build if it supplies a required claim anchor. A published scientific build
requires satisfied audit obligations when declared. Advisory audit findings
are warnings, which `--strict` treats as failures along with other warnings.
Draft preview reports unmet obligations without replacing a release.

When an audit map uses the same `data:` identity as the scientific registry,
its bytes and decoding must agree with the materialized data. These audit
versions bind the accepted scientific version and the file evidence's bytes,
format and key. A new accepted producer code, parameter or input version can
invalidate a receipt even when the result file is byte-identical. Audit
selectors still follow the [audit file-evidence contract](audit-obligations.md).
Use distinct identities for independent evidence, such as an expected population list or
an archive whose bytes differ from the accepted observations. The pipeline
retains the prior publication if a required stage, gate or validator fails.

Use the pipeline spec when issuing or checking receipts for a scientific build.
The same spec supplies custom registry, lock, policy, artifact map and receipt
paths.

```sh
docforge obligations plan --workspace . --spec docforge.pipeline.json
docforge obligations run --workspace . --spec docforge.pipeline.json
docforge obligations gate --workspace . --spec docforge.pipeline.json
```

Python callers use `docforge.workspace.load_workspace_audit(workspace, spec)`.
Pass its `policy` and `resolver` to the normal audit functions, and its
`store` to `run_checks` or to write an attributable review, view or exception.
Omit `spec` to discover the pipeline spec in the workspace root. Load again
after accepting a new data version. If a registered artifact's receipt was
issued with a standalone file resolver, rerun the check or record new evidence
for the accepted version. Compilation and preview never refresh those receipts.

During scientific planning the service prepares document projections in private
scratch space. The accepted lock, registry, source files and receipts remain
read-only. Keep project inputs outside the publication directory and its
`.previous` backup. The compiler also checks existing Markdown images, TeX
includes, graphics and listings, and input paths named in Markdown and TeX
backend profiles for documents outside the requested build. It also reads saved
figure specs and registered receipts to protect panel assets, provider inputs,
producer code and unregistered inputs, including files declared by upstream
producers. This preflight reads declarations without running other targets or
requiring their data payloads to be available. Use
`source.resources` to declare additional inputs consumed by project-specific
stages. A publication directory may share a parent with project inputs. Each
output reports the same snapshot digest along with its own capabilities and
the figures, source revision and usage it shares with the
other outputs. HTML adds the authorized inspection metadata. For each permitted data
reference the page also walks that artifact's receipt inputs. A permitted
input is another inspection record, so the existing inspector can open it.
An input the target's `public_evidence` does not grant is unavailable, and an
input that is not in the registry is unknown. Either way the page records
only that status: the identifier is not an upstream reference or a resource
key. Receipt parameters and limitations are not copied into the page; a
resource grant does not publish receipt metadata. A target may also set
`public_operations` to whole, versionless data IDs (e.g.,
`["data:result.summary"]`). If that target separately allows the exact data
reference through `public_evidence`, this adds the producer's explicitly
recorded title, stage, summary, and code basenames to the inspector.
Directory paths, hashes, script contents, and other run parameters are not
included in this description. Review the summary and basenames before
granting it; leave the list empty to keep them private. Selecting a derived
value does not publish the rest of an upstream table or an unplotted sibling
column. The walk is deduplicated. Values the document itself binds stay in
the page. Newly expanded upstream evidence stops at 24 nodes or depth 8.
A repeated visit of a node already recorded, including a shared ancestor,
is not truncation. When an unvisited upstream node is past the limit, the
inspection record sets `lineage_limited`, and the inspector says the chain
may be incomplete. A required
occurrence with no current binding is named on the draft page; strict mode
refuses the release and leaves the previous publication unchanged, including
when a producer or its inputs change while the displayed rounding does not. The DOCX renderer
reads the exact resolved source bytes and figure PNGs in staging. A Markdown target may list several author files in `source.inputs`. Scientific
compilation joins them in that order for one projection. The snapshot binds
each file's path and byte digest, so reordering the files or moving a boundary
changes the input identity even when the joined text does not. The join reads
those files from the materialized input snapshot, the same bytes the build
pins, parses and digests. Image destinations and `\label` anchors are taken
from the existing Markdown parser, including image paths that contain spaces.
An image destination is replaced at its character span in the original file,
so a multiline HTML comment does not move that span onto another line.
A binding is reported with that file's path, digest and line. A missing file,
a path that leaves the workspace, or the same `\label` in more than one of
those files is an error. One Markdown file, and TeX, keep their previous
behavior. There is no include directive. HTML and
DOCX share the pinned authored raster files for Markdown and TeX. TeX graphics
follow the native converter's lookup in the source's `figures/` subdirectory
and then by their relative path in the source directory. A
scientific Word release clears core comments inherited from its template. Markdown pipe
tables retain native Word cells and their first row supplies column headers in
HTML. Saved figure dimensions are used in Word when they fit the available
layout area. Larger figures are scaled proportionally to fit. PDF reads that
staged DOCX and reports its verified page count. Request DOCX and PDF together.
An HTML release with numbered citations reads the citation map and resolved
style from its template-backed Markdown DOCX build when that build is in the
same request. That DOCX build is the only producer of `<target>.citations`;
the HTML build consumes it and does not write a second map. An HTML-only
request can number citations without Word: set
`scientific-html.bibliography` and, for the title and byline,
`scientific-html.metadata`. Those fields are not copied into the body. The
shared plan groups adjacent citation commands, sorts their labels and collapses
consecutive numbers into ranges. Each number is a link to the bibliography
entry in this document, or in the companion document when the entry is not
repeated locally. The default `shared` policy reuses matching main numbers and assigns S1 onward to new keys. `citation_inheritance` `command` is the historical rule: in
a supplement with a citation base, `\mainref` uses inherited numbers where
available, and `\cite` and `\citep` use the supplement's local `S` numbers,
including when the same key is written with both commands. `continue` gives ordinary
supplement citations the main-text number and continues that sequence for
keys the main text did not use. A missing key is an error in strict mode and
a diagnostic in a draft; a failed strict release leaves the previous
publication in place. Author a figure or table label explicitly when the same printed label
must also appear in HTML.
Choose `auto`, `libreoffice` or `word` under `scientific-pdf.engine`. The
planner resolves `auto` to the installed LibreOffice renderer first, then
Word. It pins the engine name, version and executable digest in the toolchain
for each requested PDF. The producing stage rechecks this identity and
records it alongside the source DOCX digest and measured page count. Native
PDF requires the named render engine and `docforge[pdf]` for readback. Headless
LibreOffice uses a temporary profile for each rendered document.

Incremental scientific compilation does not accept changes to documents,
advance the lock or execute analysis. HTML uses a continuous layout. DOCX and
its derived PDF use the pagination of the selected renderer. Native Word and
LibreOffice can lay out the same DOCX differently.
