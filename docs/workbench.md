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
