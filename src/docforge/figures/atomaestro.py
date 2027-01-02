"""Optional offline MatterVis provider for already-authorized Cartesian data."""

from __future__ import annotations

from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from typing import Any


# Runtime selection belongs to the application. A scene cannot provide
# executable resources, filenames, URLs, Plotly config or arbitrary traces.
_TRUSTED = {
    "plotly.min.js": "8ef4c6ab1369f0019611cbcd2d5b8aafef23e5d19ef58c39d4b4249831fe2180",
    "mattervis.js": "d417b945863daebe770df9188305ce8db9b4012569ae33069faddb4458b5311a",
}
_FIELDS = {"symbols", "positions", "labels", "atom_indices", "cell", "bonds", "eye"}


def prepare(root: Path, scene: dict[str, Any]) -> dict[str, Any]:
    """Build data only. The caller controls disclosure before providing sites."""
    if not isinstance(scene, dict) or not {"symbols", "positions"} <= scene.keys() <= _FIELDS:
        raise ValueError("provide Cartesian symbols and positions with optional site metadata")
    from mat_viewer.render.point_export import point_payload

    return point_payload(**scene)


def _trusted(name: str, script: str) -> bytes:
    payload = script.encode("utf-8")
    if sha256(payload).hexdigest() != _TRUSTED[name]:
        raise ValueError(f"unrecognized offline runtime {name}, check the provider dependency lock")
    return payload


def assets() -> dict[str, bytes]:
    """Return the shared, ordered runtime once for all structural panels."""
    from mat_viewer.render.html_export import interactive_helper_script
    from plotly.offline import get_plotlyjs

    return {
        "plotly.min.js": _trusted("plotly.min.js", get_plotlyjs()),
        "mattervis.js": _trusted("mattervis.js", interactive_helper_script()),
        "atomaestro.js": files("docforge.html").joinpath("static", "atomaestro.js").read_bytes(),
    }
