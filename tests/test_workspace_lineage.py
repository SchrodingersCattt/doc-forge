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


def test_receipt_metadata_is_not_published(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    with recorded_run(root, id="read", parameters={
        "source": "private/unpublished.csv",
        "comment": "Internal experimental results",
    }) as run:
        run.write_json("leaf", "leaf.json", {"value": 1.5, "unit": "eV"})
    write_lock(root, candidate_lock(root, read_registry(root)))
    (root / "main.md").write_text("Value {{df reading data:leaf#/value decimals=1}}.\n", encoding="utf-8")
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]}],
        "policy": {"scientific": {"targets": {"main": {"public_evidence": ["data:leaf", "data:leaf#/value"]}}},
                   "compile": {"backends": {}}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    result = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert result.success, result.pipeline.report
    page = (result.manifest.parent / "main.html").read_text(encoding="utf-8")
    assert "private/unpublished.csv" not in page
    assert "Internal experimental results" not in page


def test_unregistered_authorized_input_is_an_anonymous_gap(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    with recorded_run(root, id="read") as run:
        run.write_json("leaf", "leaf.json", {"value": 1})
    registry = read_registry(root)
    write_lock(root, candidate_lock(root, registry))
    from docforge.data import DataResolver, load_lock
    from docforge.workspace.lineage import expand_lineage

    receipt = read_receipt(root, "leaf.json.receipt.json")
    unknown = "sha256:" + "cd" * 32
    write_receipt(replace(receipt, inputs=(
        *receipt.inputs, Binding("input", f"data:unlisted@{unknown}", unknown),
    )), root, "leaf.json.receipt.json", overwrite=True)
    resolver = DataResolver(root, read_registry(root), load_lock(root), mode="draft")
    metadata = {"resources": {"data:leaf": {"state": "current", "upstream": []}}}
    expand_lineage(metadata, resolver, lambda ref: ref.kind == "data")
    assert "unlisted" not in json.dumps(metadata)
    gaps = [item for entry in metadata["resources"].values() if isinstance(entry, dict) for item in entry.get("gaps", [])]
    assert {"state": "unknown", "evidence": "unknown"} in gaps


def test_shared_ancestor_and_depth_limit(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    with recorded_run(root, id="shared") as run:
        run.write_json("ancestor", "ancestor.json", {"value": 1})
    with recorded_run(root, id="left") as run:
        run.input("data:ancestor")
        run.write_json("left", "left.json", {"value": 2})
    with recorded_run(root, id="right") as run:
        run.input("data:ancestor")
        run.write_json("right", "right.json", {"value": 3})
    previous = "right"
    for index in range(9):
        artifact = f"deep-{index}"
        with recorded_run(root, id=f"deep-{index}") as run:
            run.input(f"data:{previous}")
            run.write_json(artifact, f"{artifact}.json", {"value": index})
        previous = artifact
    write_lock(root, candidate_lock(root, read_registry(root)))
    public = [
        "data:ancestor", "data:left", "data:left#/value", "data:right", "data:deep-8#/value",
    ]
    public.extend(f"data:deep-{index}" for index in range(9))
    (root / "main.md").write_text(
        "Left {{df left data:left#/value}} and right {{df deep data:deep-8#/value}}.\n",
        encoding="utf-8",
    )
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]}],
        "policy": {"scientific": {"targets": {"main": {"public_evidence": public}}}, "compile": {"backends": {}}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    result = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert result.success, result.pipeline.report
    meta, _page = _metadata(result.manifest.parent / "main.html")
    assert meta["lineage_limited"] is True
    ancestor = [key for key in meta["resources"] if key.startswith("data:ancestor@")]
    assert len(ancestor) == 1
    left = next(key for key in meta["resources"] if key.startswith("data:left@"))
    assert any(item.startswith("data:ancestor@") for item in meta["resources"][left]["upstream"])
    text = (result.manifest.parent / "main.html").read_text(encoding="utf-8")
    assert "meta.lineage_limited" in text
    assert "Lineage truncated:" in text
    assert "data:right@" not in text
    assert not any(key.startswith("data:right@") for key in meta["resources"])


def test_direct_bindings_stay_when_the_upstream_budget_is_exceeded(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    leaves = [f"v{index}" for index in range(25)]
    for index, artifact in enumerate(leaves):
        with recorded_run(root, id=artifact) as run:
            run.write_json(artifact, f"{artifact}.json", {"value": index})
    write_lock(root, candidate_lock(root, read_registry(root)))
    (root / "main.md").write_text(
        "\n\n".join(f"{artifact} {{{{df {artifact} data:{artifact}#/value}}}}." for artifact in leaves) + "\n",
        encoding="utf-8",
    )
    public = [f"data:{artifact}" for artifact in leaves] + [f"data:{artifact}#/value" for artifact in leaves]
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]}],
        "policy": {"scientific": {"targets": {"main": {"public_evidence": public}}}, "compile": {"backends": {}}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    result = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert result.success, result.pipeline.report
    meta, _page = _metadata(result.manifest.parent / "main.html")
    assert meta.get("lineage_limited") is not True
    for index, artifact in enumerate(leaves):
        ref = meta["occurrences"][f"occurrence:main/{artifact}"]["ref"]
        assert ref in meta["resources"]
        assert str(meta["resources"][ref]["value"]["value"]) == str(index)


def test_shared_ancestor_at_the_node_boundary_is_kept_once(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    others = [f"o{index}" for index in range(23)]
    with recorded_run(root, id="ancestor") as run:
        run.write_json("ancestor", "ancestor.json", {"value": 0})
    for artifact in others:
        with recorded_run(root, id=artifact) as run:
            run.write_json(artifact, f"{artifact}.json", {"value": 1})
    with recorded_run(root, id="hub") as run:
        run.input("data:ancestor")
        for artifact in others:
            run.input(f"data:{artifact}")
        run.write_json("hub", "hub.json", {"value": 1})
    with recorded_run(root, id="side") as run:
        run.input("data:ancestor")
        run.write_json("side", "side.json", {"value": 2})
    write_lock(root, candidate_lock(root, read_registry(root)))
    public = ["data:hub", "data:hub#/value", "data:side", "data:side#/value", "data:ancestor"]
    public.extend(f"data:{artifact}" for artifact in others)
    (root / "main.md").write_text(
        "Hub {{df hub data:hub#/value}} and side {{df side data:side#/value}}.\n",
        encoding="utf-8",
    )
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]}],
        "policy": {"scientific": {"targets": {"main": {"public_evidence": public}}}, "compile": {"backends": {}}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    result = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert result.success, result.pipeline.report
    meta, _page = _metadata(result.manifest.parent / "main.html")
    assert meta.get("lineage_limited") is not True
    assert len([key for key in meta["resources"] if key.startswith("data:ancestor@")]) == 1
    assert len([key for key in meta["resources"] if key.startswith("data:o")]) == len(others)
    assert meta["occurrences"]["occurrence:main/hub"]["ref"] in meta["resources"]
    assert meta["occurrences"]["occurrence:main/side"]["ref"] in meta["resources"]


def test_node_limit_marks_the_walk_truncated(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    leaves = [f"s{index}" for index in range(26)]
    for artifact in leaves:
        with recorded_run(root, id=artifact) as run:
            run.write_json(artifact, f"{artifact}.json", {"value": 1})
    with recorded_run(root, id="hub") as run:
        for artifact in leaves:
            run.input(f"data:{artifact}")
        run.write_json("hub", "hub.json", {"value": 1})
    write_lock(root, candidate_lock(root, read_registry(root)))
    public = ["data:hub", "data:hub#/value", *[f"data:{artifact}" for artifact in leaves]]
    (root / "main.md").write_text("Hub {{df reading data:hub#/value}}.\n", encoding="utf-8")
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]}],
        "policy": {"scientific": {"targets": {"main": {"public_evidence": public}}}, "compile": {"backends": {}}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    result = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert result.success, result.pipeline.report
    meta, _page = _metadata(result.manifest.parent / "main.html")
    assert meta["lineage_limited"] is True
    assert any(key.startswith("data:hub@") for key in meta["resources"])
    visited = [key for key in meta["resources"] if key.startswith("data:s")]
    assert len(visited) < len(leaves)
    gaps = [
        item for entry in meta["resources"].values() if isinstance(entry, dict) for item in entry.get("gaps", [])
    ]
    assert {"state": "unavailable", "evidence": "truncated"} in gaps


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
