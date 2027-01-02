"""Boundary checks for the optional, offline structural provider."""

from __future__ import annotations

import json

import pytest

from docforge.figures.atomaestro import _trusted, assets, prepare


def test_scene_disallows_script_and_trace_overrides(tmp_path):
    for key in ("src", "script", "figure", "layout", "assets", "renderer"):
        with pytest.raises(ValueError, match="Cartesian"):
            prepare(
                tmp_path, {"symbols": ["C"], "positions": [[0, 0, 0]], key: "forbidden"}
            )
    with pytest.raises(ValueError, match="unrecognized"):
        _trusted("mattervis.js", "unreviewed code")


def test_optional_structural_runtime(tmp_path):
    pytest.importorskip("mat_viewer.render.point_export")
    pytest.importorskip("mat_viewer.render.webgl")
    scene = prepare(
        tmp_path,
        {
            "symbols": ["C"],
            "positions": [[0, 0, 0]],
            "atom_indices": [7],
            "labels": ["</script>"],
        },
    )
    assert scene["schema"] == "mattervis.interactive-export/v1"
    assert scene["figure"]["data"][0]["customdata"][0][7] == 7
    assert "</script>" not in json.dumps(scene, allow_nan=False)
    scripts = assets()
    assert list(scripts) == ["crystal-core.js", "atomaestro.js"]
    assert b"drawElementsInstanced" in scripts["crystal-core.js"]
    assert b"Plotly" not in scripts["atomaestro.js"]
    assert b"marker.size" not in scripts["atomaestro.js"]
    assert b"pxPerAngstrom" in scripts["atomaestro.js"]
    assert b"createShader" not in scripts["atomaestro.js"]
