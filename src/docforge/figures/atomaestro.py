"""Optional offline MatterVis provider for already-authorized Cartesian data."""

from __future__ import annotations

from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from typing import Any


# Runtime selection belongs to the application. A scene cannot provide
# executable resources, filenames, URLs, Plotly config or arbitrary traces.
_TRUSTED = {
    "crystal_gl.js": "76c25310c9f81bcaa085837106d2097b26bfc06d8eb67839a5004f957ac3f141",
}
_FIELDS = {"symbols", "positions", "labels", "atom_indices", "cell", "bonds", "eye"}


def prepare(root: Path, scene: dict[str, Any]) -> dict[str, Any]:
    """Build data only. The caller controls disclosure before providing sites."""
    if (
        not isinstance(scene, dict)
        or not {"symbols", "positions"} <= scene.keys() <= _FIELDS
    ):
        raise ValueError(
            "provide Cartesian symbols and positions with optional site metadata"
        )
    from mat_viewer.render.point_export import point_payload

    return point_payload(**scene)


def _trusted(name: str, script: str) -> bytes:
    payload = script.encode("utf-8")
    if sha256(payload).hexdigest() != _TRUSTED.get(name):
        raise ValueError(
            f"unrecognized offline runtime {name}, check the provider dependency lock"
        )
    return payload


def assets() -> dict[str, bytes]:
    """Expose the pinned AtomAestro GPU core without its standalone viewer chrome."""
    source = (
        files("mat_viewer.render")
        .joinpath("assets", "crystal_gl.js")
        .read_text(encoding="utf-8")
    )
    _trusted("crystal_gl.js", source)
    # The upstream custom element closes over these helpers. Pin the full
    # file and take the verbatim geometry / shader block, never user input.
    core = source[
        source.index("const add=") : source.index("class CrystalGL extends HTMLElement")
    ]
    api = "Object.freeze({basis,add,mul,sub,dot,axes,vec,mesh,shaderProgram,upload,prepare})"
    asset = (
        '(() => { "use strict";\n'
        + core
        + "window.DocForgeCrystal="
        + api
        + ";\n})();\n"
    )
    license_text = (
        files("docforge.html")
        .joinpath("static", "atomaestro-LICENSE.txt")
        .read_text(encoding="utf8")
    )
    return {
        "crystal-core.js": ("/*" + license_text + "*/\n" + asset).encode("utf8"),
        "atomaestro.js": files("docforge.html")
        .joinpath("static", "atomaestro.js")
        .read_bytes(),
    }
