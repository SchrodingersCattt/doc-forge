# Saved scientific figures

A figure is a versioned resource with an ordered grid of independently
addressable panels. A document owns the caption and displayed number. The
figure owns its saved composition, dimensions, settings and input pins.

## Start with a materialized plot table

Create a keyed CSV, register it and accept the data lock. This example writes
only disposable project-neutral material:

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from docforge.data import DataArtifact, DataRegistry, candidate_lock, write_lock, write_registry
from docforge.figures import FigureSpec, PanelSpec, inspect_figure, render_figure, resolve_figure, write_figure

with TemporaryDirectory() as directory:
    workspace = Path(directory)
    (workspace / "points.csv").write_text(
        "sample,x,y\na,0,12.6\nb,5,13.8\n", encoding="utf-8",
    )
    registry = DataRegistry((
        DataArtifact("points", "points.csv", "table", key=("sample",), units={"x": "s", "y": "m"}),
    ))
    write_registry(workspace, registry)
    write_lock(workspace, candidate_lock(workspace, registry))

    spec = FigureSpec("trend", 100, 70, (
        PanelSpec("curve", "scatter", title="Response", dataset="data:points", x="x", y="y"),
    ))
    figure = resolve_figure(spec, workspace=workspace)
    view = inspect_figure(figure)
    assert figure.panel_ref("curve").version == figure.version
    assert "row[sample=a]" in view.fragment

    png = render_figure(figure, format="png")
    assert png.size_px == (591, 413)
    export = write_figure(png, workspace / "trend.png")
    assert export.digest == png.receipt.outputs[0].digest
    assert export.usage.is_file()
```

A whole data reference may explicitly pin its version. Otherwise the data
lock selects it. Resolution requires current locked bytes and rejects a
mismatched version, missing required evidence, or stale registered input.
Each point records its versioned row selector. Only key and plotted columns
enter the public plot table and inspection record. Numeric records use
decimal text in inspection so browser parsing preserves their precision.
Line plots connect rows in file order and provide a selectable point for
each plotted row. Each native series has its own handle within the panel
and lists all its plotted records. Both publication and HTML use the same coordinate mapping.
The axis increases label precision when its endpoints would otherwise display alike.

## Saved declaration

`FigureSpec.to_dict()` produces this JSON schema. `load_figure(path)` reads
it. The CLI also accepts a logical id and looks for `figures/<id>.json`.

```json
{
  "schema": "docforge.figure.v1",
  "id": "trend",
  "width_mm": 100,
  "height_mm": 70,
  "dpi": 150,
  "columns": 2,
  "panels": [
    {"id": "curve", "kind": "scatter", "dataset": "data:points", "x": "x", "y": "y"},
    {"id": "overview", "kind": "asset", "path": "assets/overview.png"}
  ]
}
```

- `width_mm`, `height_mm`, and `dpi` are positive. `dpi` defaults to 150.
  `columns` defaults to 1. Panels fill the grid in declaration order.
- Panel ids are unique within a figure. Every panel accepts a short `title`.
- `scatter` and `line` use a keyed table and numeric `x` and `y` columns.
  Optional `style` values include a hex RGB `color`, `marker_size`, and
  `line_width`. Sizes are in logical points.
- An `asset` panel names a workspace-relative PNG, JPEG or single-frame
  GIF. Docforge normalizes it to an embedded PNG and fits it into the panel.
- A `scene` panel names a `provider`, a nonempty `inputs` mapping of
  logical names to workspace-relative files, and optional JSON `settings`.

The resolved figure has the reference `figure:trend@sha256:…`. Its panel
`curve` has `figure:trend/curve@sha256:…` with the same digest. The shared
snapshot combines the normalized figure settings, actual materialized input
digests, locked plot versions and any provider identity and captured render.
Changing style leaves the data references and their versions alone. The
figure keeps its logical id and receives a new version. Document renumbering
does not affect these inputs.

## Standalone and embedded HTML

Use `render_figure(figure, format="html")` for a standalone offline page.
For document embedding, give its semantic figure block
`attrs={"df-ref": str(figure.ref)}`. Pass
`fragments={str(figure.ref): view.fragment}` and
`inspection=view.inspection` to `docforge.html.render_document`. Two uses
of the same figure retain the same panel and row references and get separate
DOM ids. The document continues to supply its own caption.

Published lineage checks recognized selectors after decoding their fields.
It checks externally defined selectors for machine paths in their original text.
Native marks and the table select the exact plotted records. Scene and asset
panels expose panel-level inspection. Zoom and live scene interaction are
reported as unsupported. The HTML adapts to the page while publication
formats encode the saved physical dimensions.

## External scene providers

The `table-heatmap` provider ships with the package and needs no registration;
see [interoperability.md](interoperability.md#heatmap-provider). A provider can
also return `marks`, which link boxes in its capture to the records drawn there.

Register a `FigureProvider(id, version, render)` explicitly in Python and
pass `providers={id: provider}` to `resolve_figure`. The version is a
digest identifying that renderer. Its callable receives a
`ProviderContext` with the figure and panel ids, the bytes of the declared
materialized inputs, saved settings and a panel pixel-size hint. It returns
a `ProviderRender(payload, capabilities)`. Return a supported raster and
describe only observed features with `CapabilityReport`. Two panel
instances can use the same provider with different settings. Resolution
captures each separately and includes the captures in the figure version.

A provider runs as ordinary trusted Python code in the caller's process.
The package passes the declared bytes and uses the returned capture for
all exports. A saved spec cannot import a module or launch an analysis job.
The CLI resolves native plots and external raster assets. Use Python to
supply custom providers. Importing the figure package requires neither
RDKit, ASE nor matplotlib.

## Export and audit

```text
docforge figure inspect trend --workspace project
docforge figure export trend --workspace project -o dist/trend.png
docforge figure export trend --workspace project -o dist/trend.svg
docforge figure export trend --workspace project -o dist/trend.html
```

`--registry` and `--lock` name workspace-relative data files. The extension
selects the export format unless `--format` is supplied. `--force` replaces
an existing export only after verification. PNG records pixel dimensions
and density, SVG keeps native marks and axes as vectors, and PDF is a raster
representation. Raster formats round physical dimensions to their pixel
grid. Embedded assets and scene captures remain raster in all formats.

`render_figure` returns the rendered bytes, SHA-256 digest, a
`docforge.receipt.v1` render record, and capability statements. Its receipt
binds the actual input and output digests, physical settings and losses.
`write_figure` requires a passing recorded render receipt and verifies the staged bytes
before publishing them alongside
`<output>.receipt.json` and `<output>.usage.json`. The
`docforge.usage.v1` sidecar records the exact pinned row references used by
each panel for reverse impact inspection. Original data and scene files
stay in the workspace.
