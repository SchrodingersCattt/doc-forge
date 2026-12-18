# Offline Cartesian panels

The optional provider in `docforge.figures.atomaestro` loads the reviewed
[AtomAestro WebGL core](https://github.com/SchrodingersCattt/Atomaestro/blob/63e9d86714318035464993e46755eb03ce326b39/mat_viewer/render/assets/crystal_gl.js).
The adapter verifies the full source digest before exposing the original mesh,
shader and instanced ball-and-stick preparation functions in crystal-core.js.
The upstream standalone UI stays outside the reader. The point payload remains
a data interchange format. Marker size and line width in that payload are
never used to size rendered geometry. Both the inspector and figure panels use
the same orthographic WebGL 2 host. No Plotly JavaScript is loaded.

```python
from pathlib import Path
from docforge.figures.atomaestro import prepare, assets

payload = prepare(Path("."), {
    "symbols": ["C", "O"],
    "positions": [[0, 0, 0], [1.3, 0, 0]],
    "atom_indices": [9, 3],
    "bonds": [[0, 1]],
})
runtime = assets()
```

Authorize each supplied site and its label before calling `prepare`.
Coordinates are Cartesian Å and optional `cell` vectors are rows.
`labels` and `atom_indices` follow the displayed array.
Pass the zero-based source indices for selected or reordered atoms. They
default to positions in the displayed array. Bond endpoints always
index the displayed array. Only supplied bonds are shown. Optional
`eye` sets the initial camera. The interactive representation is a second
view of the structure and leaves the static publication asset unchanged.

Load crystal-core.js and atomaestro.js in order once per page. Give each container
its own width and height. Pass the JSON payload as data.

```js
const viewer = window.DocForgeScene.mount(container, payload, (selector, site) => {
  console.log(selector, site.element, site.x, site.y, site.z, site.unit);
});
await viewer.reset();
await viewer.dispose();
```

Selections expose `atom[index]` and the corresponding Cartesian site.
The containing figure supplies the resource and panel identity.
The viewer requires WebGL 2, releases offscreen contexts on long pages,
and shares the runtime across mounted panels.
Keep script authorization scoped to the trusted runtime assets.

Panels inside the same .wb-grid share a fit scale and linked zoom, measured
in CSS pixels per ångström. Zooming changes all model dimensions together.
Use Shift-drag to pan, drag to rotate, or double-click to reset. Off-screen
panels release their GPU context. A newly loaded larger panel can reduce the
common fit scale. Without WebGL 2 the reader reports an unavailable view.

A panel can specify structureKey in place of Cartesian data. It must identify
a registered structure attachment; panels and the inspector reuse its payload.
For symmetry-expanded data, siteResources keys are displayed image indices.
Keep the source index, symmetry operation and lattice shift in the associated
evidence node. Set showCell to false on an explicitly isolated selection.

Run `python tests/webgl_scale/run.py PATH_TO_CHROME` explicitly with the
structure provider, Pillow, NumPy and Node 22+. The synthetic two-panel
regression measures projected sphere diameter, bond thickness and separation
from the actual framebuffer. It checks group zoom, 2× device pixel ratio,
a narrower layout, and selection of a noncontiguous source index.
