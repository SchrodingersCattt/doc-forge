# Offline Cartesian panels

The optional provider in `docforge.figures.atomaestro` uses
[Atomaestro 82cb015](https://github.com/SchrodingersCattt/Atomaestro/commit/82cb0153d3f6b68a36d4027d298f519fa565f0af)
and Python `plotly==6.9.0` (Plotly.js 3.7.0) at build time. The host
and Plotly scripts have pinned SHA-256 digests. Review and update those
digests with each provider upgrade. No dependency is downloaded at read time.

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
`eye` sets the initial camera. The point representation is a second
view of the structure and leaves the static publication asset unchanged.

Load the three runtime assets in order once per page. Give each container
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
The viewer requires WebGL, releases offscreen contexts on long pages,
and shares the runtime across mounted panels. Plotly uses inline CSS.
Keep script authorization scoped to the trusted runtime assets.
