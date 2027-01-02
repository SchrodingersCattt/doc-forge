# Packages, data adapters, heatmaps, batches and slides

Each part is an extension of an existing service. None of them adds a second document tree, registry or runner.

## Portable release packages

```bash
docforge package create dist -o release.zip --receipt points.csv.receipt.json
docforge package verify release.zip --digest sha256:...
docforge package open release.zip -o opened --digest sha256:...
```

`create` takes a directory that `docforge compile` or `docforge pipeline` published. It checks the release against its own manifest and checksums, then writes:

| Member | Content |
| --- | --- |
| `docforge-package.json` | Schema `docforge.package.v1`: run id, grants, and a digest and size for every other member. |
| `release/` | Every published file, including the build manifest. |
| `inspection/` | The inspection metadata embedded in each released HTML page. |
| `receipts/` | The receipts named with `--receipt`. |
| `lock.json` | The data lock, cut down to the records the release already names. |

The archive is an uncompressed ZIP with sorted members and fixed dates, so one release gives the same bytes on every platform. `create` prints the package digest.

`verify` refuses changed, missing, undeclared and duplicate members, unsafe names, links, encrypted or compressed members, oversized archives, and any archive that is not in this exact form. `open` verifies first and extracts to a new directory; nothing is written when verification fails.

Creation and verification refuse:

- a machine path in a JSON, text, HTML, SVG or Office member;
- a receipt or manifest that names a `data:` id the released HTML does not expose. `--grant ID` records an explicit permission for that id;
- a lock whose version of a record differs from the one the release used.

## Data adapters

These formats are available to the library and to `docforge data`. Declare them in `docforge.data.json` like any other artifact. Selectors, digests, units and the lock work as in [data.md](data.md).

| Format | Selectors | Refused |
| --- | --- | --- |
| `npy` | `/data/0/2`, `/shape`, `/dtype` | pickled, complex, boolean, text and structured arrays; NaN and infinity; wrong length |
| `npz` | `/name/data/0/2` | the same, and repeated or unexpected members |
| `jsonl` | `row[key=value]/field`, as for `table`; needs `key` | records with different fields, nested values, repeated or non-text keys |
| `cif` | `/items/_cell_length_a`, `/atom_sites/C1/_atom_site_fract_x` | several data blocks, repeated items, repeated or empty atom labels, ragged loops |

A CIF number such as `5.431(2)` resolves to the value 5.431 with the uncertainty 0.002. Names of CIF loops without atom labels are listed in `/unaddressed`. A consumer can still register its own loader under any of these four names.

## Heatmap provider

`table-heatmap` is a scene provider that ships with the package, so a saved figure can use it from the command line:

```json
{"schema": "docforge.figure.v1", "id": "scores", "width_mm": 100, "height_mm": 60, "panels": [
  {"id": "cells", "kind": "scene", "provider": "table-heatmap", "inputs": {"table": "scores.csv"},
   "settings": {"row": "method", "column": "setting", "value": "score"}}]}
```

Each table record becomes one cell. In HTML the cell and its table row link to that record. A compiled document shows these links only when `public_evidence` contains `figure:scores/cells`; otherwise it gets the image alone. Any provider can offer the same links by returning `ProviderMark` records in `ProviderRender.marks`.

## Batches

```json
{"schema": "docforge.batch.v1", "jobs": [
  {"id": "scores", "kind": "figure", "figure": "scores", "output": "out/scores.svg"},
  {"id": "main", "kind": "compile", "targets": ["main"], "formats": ["html"], "output": "dist/main"}]}
```

```bash
docforge batch batch.json -j 4
```

The whole file is checked before anything runs, and two jobs cannot write the same output. A failed job does not stop the others and leaves its earlier output as it was. The command prints one result for each job and exits 1 when any job failed. An existing file is replaced only when it is an unmodified earlier figure export.

## Slides as a compile target

Add `pptx` to the `outputs` of a document in a spec that has `policy.scientific`. Bound values are resolved by the same service as the other outputs.

Headings down to `split_level` (default 2) start a slide. Paragraphs and list items become bullets. The written file is read back and compared with the projected text. Everything else is listed by name, with the affected blocks, under `losses` in the build manifest, and each loss is a warning. A strict build therefore succeeds only when nothing was lost.

## Runnable example

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from docforge.data import DataArtifact, DataRegistry, DataResolver, candidate_lock

with TemporaryDirectory() as directory:
    root = Path(directory)
    (root / "runs.jsonl").write_text('{"run": "a", "energy": 1.25}\n{"run": "b", "energy": 1.5}\n', encoding="utf-8")
    registry = DataRegistry((DataArtifact("runs", "runs.jsonl", "jsonl", key=("run",), units={"energy": "eV"}),))
    resolver = DataResolver(root, registry, candidate_lock(root, registry))
    energy = resolver.resolve("data:runs#row[run=a]/energy").value
    assert (str(energy.value), energy.unit) == ("1.25", "eV")
```

## Limitations

- A package digest shows that the file is the one its sender named. It is not a signature, and someone who rewrites a whole package can rewrite its internal digests. Send the digest separately.
- PDF and raster members are not searched for machine paths. The report lists them under `unscanned`. Visible text that quotes a path such as one under a home directory is refused too.
- The private-record check covers `data:` references. It cannot recognize a private value that an author typed into the text.
- Array readers accept at most 2,000,000 elements. Arrays of text, dates, booleans and complex numbers are not read.
- The CIF reader does not apply symmetry, check a dictionary or read several structures from one file.
- The heatmap is a raster with a linear scale and no color bar. Labels that do not fit, and characters outside Latin-1, are left out or replaced; the capability report says when.
- Figure exports in a batch run in threads, so the gain depends on how much of the work is image encoding. Compile jobs run one at a time.
- Slides use no template. Whether text fits its box is not measured, and the file was not opened in PowerPoint as part of these checks. Images, notes and animation are not written.
