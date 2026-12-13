"""Authorized multi-hop evidence in the existing HTML inspector."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from lxml import html

import pytest

from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.contracts import Binding, read_receipt, write_receipt
from docforge.data import DataError, candidate_lock, read_registry, recorded_run, write_lock


def _study(root: Path) -> str:
    with recorded_run(root, id="read-temperature") as run:
        run.write_json("raw-a", "raw-a.json", {"value": 298.15, "unit": "K", "uncertainty": 0.05})
    with recorded_run(root, id="read-pressure") as run:
        run.write_json("raw-b", "raw-b.json", {"value": 1.013, "unit": "bar", "uncertainty": 0.001})
    with recorded_run(root, id="combine") as run:
        run.input("data:raw-a")
        run.input("data:raw-b")
        run.write_json("parts", "parts.json", {"temperature": 298.15, "pressure": 1.013})
    with recorded_run(root, id="derive") as run:
        run.input("data:parts")
        run.write_table(
            "results", "results.csv",
            [{"sample": "energy", "x": 1, "y": 1.25, "secret": "hidden-sibling"}],
            key=["sample"],
        )
    registry = read_registry(root)
    write_lock(root, candidate_lock(root, registry))
    version = None
    from docforge.data import DataResolver, load_lock

    resolved = DataResolver(root, registry, load_lock(root)).resolve("data:results#row[sample=energy]/y")
    version = resolved.version
    (root / "trend.json").write_text(json.dumps({
        "schema": "docforge.figure.v1", "id": "trend", "width_mm": 80, "height_mm": 40,
        "dpi": 100, "columns": 1,
        "panels": [{"id": "curve", "kind": "scatter", "dataset": "data:results", "x": "x", "y": "y"}],
    }), encoding="utf-8")
    prose = "The value is {{df reading data:results#row[sample=energy]/y decimals=2}}.\n\n"
    table = (
        "| Quantity | Value |\n| --- | --- |\n"
        "| Energy | {{df cell data:results#row[sample=energy]/y decimals=2}} |\n\n"
    )
    figure = "![Trend](docforge-figures/trend.png)\n"
    (root / "main.md").write_text("# Main\n\n" + prose + table + figure, encoding="utf-8")
    (root / "si.md").write_text("# Supplement\n\n" + prose, encoding="utf-8")
    public = [
        "data:results#row[sample=energy]/y",
        "data:results#row[sample=energy]",
        "data:parts",
        "data:parts#/temperature",
        "data:parts#/pressure",
        "data:raw-a",
        "data:raw-b",
        "figure:trend",
        "figure:trend/curve",
    ]
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [
            {"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]},
            {"id": "si", "source": {"format": "markdown", "inputs": ["si.md"]}, "outputs": ["html"], "depends_on": ["main"]},
        ],
        "policy": {
            "scientific": {"targets": {
                "main": {
                    "figures": {"trend": "trend.json"},
                    "public_evidence": public,
                    "required": ["reading", "cell", "omitted"],
                },
                "si": {"public_evidence": public, "required": ["reading"]},
            }},
            "compile": {"backends": {}},
        },
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    return version


def _metadata(page: Path) -> dict:
    root = html.fromstring(page.read_bytes())
    return json.loads(root.get_element_by_id("df-metadata").text), root


def test_four_occurrences_share_a_version_and_two_hops(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    version = _study(root)
    # Drop the deliberately omitted required occurrence for the success path.
    spec = json.loads((root / "docforge.pipeline.json").read_text(encoding="utf-8"))
    spec["policy"]["scientific"]["targets"]["main"]["required"] = ["reading", "cell"]
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    result = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert result.success, result.pipeline.report
    output = result.manifest.parent
    main_meta, main = _metadata(output / "main.html")
    si_meta, _si = _metadata(output / "si.html")
    handles = [node.get("data-df-ref") for node in main.xpath("//*[@data-df-occurrence]")]
    assert any(ref.endswith(version) or f"@{version}" in ref for ref in handles)
    cell = main_meta["occurrences"]["occurrence:main/cell"]["ref"]
    prose = main_meta["occurrences"]["occurrence:main/reading"]["ref"]
    supplement = si_meta["occurrences"]["occurrence:si/reading"]["ref"]
    marks = [ref for ref in main_meta["resources"] if "row[sample=energy]" in ref and ref.startswith("data:results@")]
    assert marks
    versions = {ref.split("@", 1)[1].split("#", 1)[0] for ref in (cell, prose, supplement, marks[0])}
    assert versions == {version}
    resources = main_meta["resources"]
    parts = next(key for key in resources if key.startswith("data:parts@"))
    raws = [item for item in resources[parts]["upstream"] if isinstance(item, str)]
    assert any(item.startswith("data:raw-a@") for item in raws)
    assert any(item.startswith("data:raw-b@") for item in raws)
    temperature = next(key for key in resources if key.startswith("data:raw-a@"))
    pressure = next(key for key in resources if key.startswith("data:raw-b@"))
    assert resources[temperature]["value"]["unit"] == "K"
    assert resources[pressure]["uncertainty"] == "0.001" or resources[pressure]["value"]["uncertainty"] == "0.001"
    assert resources[temperature]["evidence"] == "recorded"
    assert "hidden-sibling" not in json.dumps(main_meta)
    page = (output / "main.html").read_text(encoding="utf-8")
    assert "hidden-sibling" not in page


def test_missing_required_occurrence_is_visible_and_stale_evidence_keeps_the_release(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _study(root)
    spec = json.loads((root / "docforge.pipeline.json").read_text(encoding="utf-8"))
    spec["policy"]["scientific"]["targets"]["main"]["required"] = ["reading", "cell"]
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    out = tmp_path / "dist"
    first = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True), output_dir=out)
    assert first.success, first.pipeline.report
    published = (out / "main.html").read_bytes()
    receipt = read_receipt(root, "results.csv.receipt.json")
    write_receipt(replace(receipt, parameters={**receipt.parameters, "producer": "replaced"}), root, "results.csv.receipt.json", overwrite=True)
    parts = read_receipt(root, "parts.json.receipt.json")
    unknown = "sha256:" + "ab" * 32
    write_receipt(replace(parts, inputs=(
        *parts.inputs, Binding("input", f"data:unlisted-observation@{unknown}", unknown),
    )), root, "parts.json.receipt.json", overwrite=True)
    with pytest.raises(DataError, match="pinned resolution refuses"):
        compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True), output_dir=out)
    assert (out / "main.html").read_bytes() == published
    spec["policy"]["scientific"]["targets"]["main"]["required"] = ["reading", "cell", "omitted"]
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    write_receipt(receipt, root, "results.csv.receipt.json", overwrite=True)
    write_receipt(parts, root, "parts.json.receipt.json", overwrite=True)
    draft = compile_targets(
        root, load_spec(root), BuildRequest(formats=("html",), strict=False, publish=False),
        output_dir=tmp_path / "draft",
    )
    assert draft.success, draft.pipeline.report
    text = (draft.manifest.parent / "main.html").read_text(encoding="utf-8")
    assert "Missing required scientific data" in text
    assert "omitted" in text
