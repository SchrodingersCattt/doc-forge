# Offline research review

Run `python examples/provenance.py` for a standalone example. The public
`docforge.provenance` namespace reuses the data registry, lock semantics,
receipt parser, usage records and recorder. It imports no document backend.
`ProvenanceStore.open(root, usage=[...])` takes a local snapshot. Supply paths
relative to the root or usage objects. Reopen after changing data.

```sh
python -m docforge.provenance trace data:result --root .
python -m docforge.provenance impact data:raw --root . --usage uses.json
```

Both commands write a local `docforge.provenance.v1` JSON object. The same
object is available from `store.trace(ref).to_dict()` and
`store.impact(ref).to_dict()`. The root is the requested reference, nodes
are keyed by snapshot-local identity and edges are directed from source
to consumer. An entity carries its version and digest in verification.
A receipt identifies an activity. Each used input keeps its selector, role
and digest. Unavailable versions and unregistered inputs remain explicit.
Occurrences come from usage records. An impact query follows the existing
artifact-level dependency and selector overlap rules. The local object
can include private receipt parameters. Restrict it before distribution.

## Reader integration

`docforge.html.workbench.compile_workbench` stages the explicit Markdown
lists for main and si, checks both strict scientific HTML projections and
packages a separate offline review directory. The original single-page
contract remains enforced before packaging. The bundle has a different
contract, `docforge.workbench.v1`. It needs its sibling assets directory.
Open index.html directly. Keep generated assets together and compare their
SHA-256 digests against manifest.json when copying. Never add scripts to
a bundle. The exact executable list comes from the package and the pinned
[scene adapter](atomaestro.md). CSP blocks network loads and inline
JavaScript. Plotly needs inline styles. Load only trusted local bundles.

The application supplies the authorized evidence index (an EvidenceGraph
with file, panel and occurrence hooks), a binder (TOKEN expression, value
and cell methods), and a figure map keyed by published number. A binder
returns the selection metadata or skips a token. Use explicit versioned
files for imported results. Keep unavailable inputs visible and limit
previews to selected records. The package performs no access control for
private imports. The standard workspace projection continues to enforce
target-specific grants and indexes every reachable permitted input.

The optional ProviderRender.interactive mapping is validated and pinned
alongside the raster capture. It is accessible on the resolved panel.
Use this same mapping in a bundle. Each panel declares id, title, kind,
source and selector. The projection resolves the authorized resource.
The plot kinds line, scatter, bar and heatmap take named series with x/y
points, optional error or z, and a selector or list of contributing
selectors. Custom plots can supply series with independent kinds. Image
panels use embedded raster bytes and scene panels use Cartesian data.
Keep static submission assets for print.

Load static/provenance.css and static/provenance.js in an external page.
Call `new window.ProvenanceInspector(container, graph).inspect(key)`.
Load static/figures.js to use `window.DocForgeFigure.mount(element, figure, panel)`.
Listen for the bubbling `resource.select` CustomEvent. Its detail carries
resource, selector, figure, panel and optional record. Call dispose before
discarding an instance. The reader only builds a local neighborhood and
pages wide branches. Full verification is folded by default.

## Versioned files and interactive charts

Pass successful capture_files receipts to
`docforge.provenance.lineage.Lineage(graph).observe(receipt, summary)` in
execution order on the same Lineage instance. The graph connects a later read
to the most recent matching path and digest. Rewrites produce distinct outputs.
This records observed dependencies, not causal explanations or hidden subprocess I/O.

`lineage.series(root, name, x, y, digest)` verifies the CSV snapshot and emits
one mark per record with a source key, CSV record number and column selector.
The header is record 1. Duplicate coordinates retain independent identities.
Use `renderer="echarts"` on line or scatter panels. Optional initialEnd sets
the first visible x window. Optional reference specifies a numeric value and label.
The series picker, zoom and sample control preserve the original index.
Panels use only structured data. No external runtime or arbitrary JS option
objects are loaded. Offline dependency: Apache ECharts 6.1.0, npm package
echarts/dist/echarts.min.js, with upstream LICENSE, NOTICE and d3 license.

## Compact reading mode

Use `compile_workbench(..., compact=True)` when the viewer limits HTML size.
Ship the entire directory. Each article keeps the text, stylesheet and WebP
thumbnails. Shared local scripts load data from one escaped JSON assignment
per panel when the panel enters the viewport, including when opened from disk.
The standalone pages use the same assets. A viewer that disables scripts can
show the manuscript and thumbnails but cannot inspect provenance. Keep the
manifest with the release. Rebuild in a fresh directory to avoid obsolete files.

Set publicationFirst on the first panel to preserve the source image on first
read, and columns to 1, 2 or 3. Set compare for multi-series line, bar, scatter
or flow plots. A compact numeric series has resource, field and samples
`[x, y, firstRecord, low?, high?, lastRecord?]`. Include both bounds or neither.
Point contributors specify resource, selector and label for each contributing
record. Scene siteResources and siteLabels map source indices to evidence
keys and labels. An image crop is a left, top, right, bottom rectangle in source
pixels. Raster selection alone establishes no underlying numeric observation.

## Draft directory preview

Run `docforge preview --draft-dir drafts` to serve the native reader on
127.0.0.1:8765. Use --port 0 to allocate a port, --watch to refresh after
source changes, or --export NEW_DIRECTORY to publish offline and exit.
Only the release manifest and its listed files are served. No directory
listing, write endpoint, shell execution or raw workspace route is exposed.
Watch keeps the previous publication if rebuilding fails. Stop with Ctrl+C.

The default reader looks for numbered sections, main.md, article.md or a
single Markdown file. Optional inputs are si.md, metadata.md, refs.json
and numbered equivalents. A numbered image such as
`![Figure 1](curve.png)` with a two-column numeric curve.csv produces an
interactive chart. A missing data binding remains a publication image.
Keep inputs beneath the draft root. Set manuscript.main and manuscript.si
to ordered filename lists in docforge.json or docforge.yaml for explicit
selection. The YAML option requires the pipeline extra. Example:

```json
{"manuscript":{"title":"Observations","main":["results.md"]},
 "figures":{"1":{"csv":"table.csv","x":"time","y":"value"}}}
```

Domain-specific code lives in installed packages. Register a callable under
docforge.preview and select it with --provider NAME. It receives the draft
path, a fresh working directory and config mapping and returns a Publication.
A provider may opt in to docforge.preview.auto with a matches(draft) predicate.
Explicit configuration disables implicit provider matching. No Python module
path or shell command is loaded from manuscript metadata. Providers must
declare extra watch dependencies and decide what content may be published.
Existing workspace preview syntax remains available without --draft-dir.

## Structure evidence in the inspector

The optional structure provider uses the AtomAestro format registry,
canonical loader and read-only point representation. Install the structures
extra with the matching AtomAestro checkout at revision
`63e9d86714318035464993e46755eb03ce326b39` and Plotly 6.9.0.
Older distributions without mat_viewer.formats cannot provide this feature.
The reader still works without the extra for ordinary drafts.

Link a local file in Markdown or use a declarative structure attachment:

```json
{"evidence":{"structures":[{"path":"cell.cif"},{"path":"frame.dump","frame":0,"type_map":["Si","O"]}]}}
```

An optional figure key links the attachment to a numbered figure.
Providers can call ReviewGraph.attach_structure with a previously bound
node, authorized path, optional frame, format and element map. Do not
substitute a nearby file for an unavailable input. The loader rejects
numeric LAMMPS types without an explicit element mapping.
The local server renders only registered content-addressed requests.
Preview URLs never accept paths or arbitrary frame queries. The offline
export precomputes the selected structure views. Previews contain coordinates.
Consider disclosure requirements before distributing them. Set
DOCFORGE_STRUCTURE_CACHE to a private, trusted local directory to reuse
prepared views. Remove old cache entries after changing local style defaults.

The inspector retains the original selection, every traversed intermediate
record, the current upstream or downstream direction and a forward history.
Expand the path and change a fork to compare another input. Selecting the
origin returns to the source occurrence. A structure view can be inspected
without leaving the current node. Displayed indices refer to scene images;
source labels, symmetry operator, periodic shift and occupancy are shown
separately.

## Explain processing and source locations

The evidence inspector orders its visible graph from source to result in
both directions. Upstream / downstream selects the neighborhood. The selected
node may therefore be the last or first tier respectively. Explicit relation
labels distinguish generation and inputs from inventory references. A visited
path is navigation history, not another set of scientific dependencies.

A node can carry a flow list of stage, title and detail strings for a
reader-facing explanation, plus links with label and HTTPS url. Link text
uses textContent and links with credentials or non-HTTPS schemes are ignored. The multi-file reader
shows these links. The single-page inspector does not. A page that embeds
provenance.js can also load source-links.js and set
inspector.onReferences=window.DocForgeSourceLinks.
ReviewGraph occurrences inherit these fields from their first applicable
source. A binder can expose table(document_id, number) to attach table-level
sources, verification, flow and source references independently of cell bindings.
An unknown table-level reference fails compilation. Panel explanations can be
supplied on the corresponding panel record. A flow summarizes provider claims
and does not establish execution on its own.
