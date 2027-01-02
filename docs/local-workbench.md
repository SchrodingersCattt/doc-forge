# Local workbench

`docforge workbench` opens an existing workspace in a browser page on your own computer. It is optional: the
compiler and every other command work without it.

```bash
docforge workbench --root . --port 0
```

The command prints an address such as `http://127.0.0.1:41873/#token=...`. The token is new for every run and gives
full access to the workbench, so treat the address as private. `--spec` names a pipeline spec when the root does not
hold exactly one `docforge.pipeline.{json,yaml,yml}`.

The older `docforge preview --draft-dir` reader is read-only and is described in [workbench.md](workbench.md).

## Surfaces

| Surface | What it does |
| --- | --- |
| Documents | Lists targets and their declared sources. Saves one anchored block or a whole file. |
| Figures | Opens a saved figure on its own, previews and exports it as HTML, SVG, PNG or PDF, and saves visual settings. |
| Data | Shows lock state, one value, its upstream trace, and the claims, figures and text that use it. |
| Audit | Shows the strict gate state and the plan of missing requirements. |
| Claims | Shows evidence and review state and anchor checks. Records a review of the revision on screen. |
| Configs | Shows a form made from the compiler's typed config classes. Submits a `BuildRequest`. |
| Builds | Compiles and publishes to `dist`. Shows snapshot, diagnostics, losses and gate state, and opens the real PDF. |
| Changes | Lists stored proposals, or reports `unavailable` when the installation has no change store. |

## Python service

The page only calls these methods, so a script or an agent can use the same operations without HTTP.

```python
import json
from pathlib import Path

from docforge.workbench import Conflict, Workbench

root = Path("study")
root.mkdir()
(root / "paper.md").write_text("# Study\n\n<!-- #finding -->\nThe signal rises.\n", encoding="utf-8")
(root / "docforge.pipeline.json").write_text(json.dumps({
    "schema": "docforge.pipeline.v1",
    "documents": [{"id": "paper", "source": {"format": "markdown", "inputs": ["paper.md"]}, "outputs": ["docx"]}],
}), encoding="utf-8")

workbench = Workbench(root)
block = workbench.read_source("paper.md")["blocks"][1]
edit = {"anchor": "#finding", "block_digest": block["digest"], "text": "<!-- #finding -->\nThe signal climbs."}
workbench.patch_block("paper.md", **edit)
try:
    workbench.patch_block("paper.md", **edit)
except Conflict as conflict:
    assert conflict.code == "anchor.changed"
else:
    raise AssertionError("a stale edit was accepted")

result = workbench.build({"targets": ["paper"]})
assert result["success"]
assert result["snapshot"] == workbench.check_config({"targets": ["paper"]})["snapshot"]
```

## Conflicts and anchors

- A whole-file save needs the digest of the file as it was opened. If the file changed, the save is refused with
  status 409 and returns both versions. Nothing is written.
- A block is a run of nonblank source lines. Its anchor is a label when it has one, otherwise the SHA-256 digest of
  its text. In Markdown, `<!-- #name -->` on the line above a block labels it without appearing in the output.
  `{#name}` is also recognized, but the DOCX renderer prints it. In LaTeX, `\label{name}` is the label.
- A block save works after edits elsewhere in the file. A deleted, changed or repeated block is refused. The service
  never selects a similar block.
- An edit that would remove a label or a `{{df ...}}` or `\dfbind` binding is refused unless you allow it.
- Figure edits may change size, resolution, columns, panel titles and plot style. An edit to data references, columns
  plotted, panel kind, inputs or scene settings is refused.
- A claim review needs the revision shown on the page. That covers the claims and the version of every evidence item.

## Security

The server listens on `127.0.0.1` only. Each API call needs the token in a request header. The `Host` header must name
the server, and a write also needs the page's own `Origin`. This refuses cross-site requests and rebound DNS names.
Request bodies are limited to 4 MiB. URLs never map to files: only declared sources, saved figures and artifacts in the
release manifest can be read, and links are refused. Artifacts are checked against the manifest digest before they open.
Rendered HTML runs in a sandboxed opaque origin with no network connections.

Opening or previewing runs no scientific script, audit check or figure provider. The page has no action that does.
A failed build leaves the previous release unchanged.

## Limitations

- This is a tool for one person on one computer. The token is not user authentication, and a reviewer's name is
  recorded as typed. Any program running under your account may be able to read the address.
- The page shows all registered data, including items that publication policy withholds.
- Source editing is plain text. There is no rich-text editor and no real-time collaboration.
- Scene settings cannot be edited, and scene panels are not rendered because the page does not load provider code.
- Claim anchors are checked only for documents with one source file. The build checks every document.
- Configuration values apply to one build. Edit the pipeline spec to keep them.
- A build runs inside its request, without progress or cancellation, and only one runs at a time.
- Saving checks the digest immediately before an atomic replacement. Another program writing in the moment between
  these two steps can still be overwritten, because the file system offers no portable compare-and-replace.
- Scientific PDF output needs LibreOffice, or Word on Windows, as for `docforge compile`.
