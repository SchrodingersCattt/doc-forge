"""Describe a step without executing annotations or widening disclosure."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from lxml import html

from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.contracts import digest_file, read_receipt
from docforge.data import (
    DataError,
    OperationDescription,
    candidate_lock,
    read_registry,
    recorded_run,
    write_lock,
)
from docforge.workspace.policy import TargetPolicy


def _seed(root: Path) -> None:
    code = root / "routines" / "reduce.py"
    code.parent.mkdir()
    code.write_text(
        '"""Reduce the input observations.\n\nThis second paragraph is not exported.\n"""\n'
        'raise AssertionError("description must not execute or import code")\n',
        encoding="utf-8",
    )
    with recorded_run(root, id="observe") as run:
        run.write_json("source", "source.json", {"value": 2.0})
    with recorded_run(
        root,
        id="reduce",
        parameters={"local-note": "keep-this-private"},
        code=["routines/reduce.py"],
        description=OperationDescription(
            "Summarize observations", "analysis", docstring_from="routines/reduce.py"
        ),
    ) as run:
        run.input("data:source")
        run.write_json("result", "result.json", {"value": 2.0})


def test_docstring_is_read_without_import_and_pinned_with_the_run(
    tmp_path: Path,
) -> None:
    _seed(tmp_path)
    receipt = read_receipt(tmp_path, "result.json.receipt.json")
    assert receipt.parameters["operation_description"] == {
        "title": "Summarize observations",
        "stage": "analysis",
        "summary": "Reduce the input observations.",
    }
    assert receipt.parameters["code"] == {
        "routines/reduce.py": digest_file(tmp_path / "routines/reduce.py")
    }
    assert [ref.ref.split("@")[0] for ref in receipt.inputs] == ["data:source"]
    assert not (tmp_path / "routines" / "__pycache__").exists()


def test_docstring_must_come_from_pinned_code(tmp_path: Path) -> None:
    (tmp_path / "compute.py").write_text(
        '"""An unused annotation."""', encoding="utf-8"
    )
    desc = OperationDescription("Compute", "analysis", docstring_from="compute.py")
    with pytest.raises(DataError, match="declared code"):
        with recorded_run(tmp_path, id="not-started", description=desc):
            pytest.fail("the run must not start")
    with pytest.raises(ValueError, match="not both"):
        OperationDescription(
            "Compute", "analysis", "Provided", docstring_from="compute.py"
        )


@pytest.mark.parametrize(
    "evidence,operations,expected",
    [
        (["data:result#/value", "data:source"], [], False),
        (["data:source"], ["data:result"], None),
        (["data:result#/value", "data:source"], ["data:result"], True),
    ],
)
def test_disclosure_requires_a_separate_grant(
    tmp_path: Path, evidence, operations, expected
) -> None:
    _seed(tmp_path)
    write_lock(tmp_path, candidate_lock(tmp_path, read_registry(tmp_path)))
    (tmp_path / "main.md").write_text(
        "Value: {{df shown data:result#/value}}.", encoding="utf-8"
    )
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [
            {
                "id": "main",
                "source": {"format": "markdown", "inputs": ["main.md"]},
                "outputs": ["html"],
            }
        ],
        "policy": {
            "scientific": {
                "targets": {
                    "main": {
                        "public_evidence": evidence,
                        "public_operations": operations,
                    }
                }
            }
        },
    }
    (tmp_path / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    result = compile_targets(
        tmp_path, load_spec(tmp_path), BuildRequest(formats=("html",), strict=True)
    )
    if expected is None:
        assert not result.success
        assert "binding.unauthorized" in result.pipeline.report
        return
    assert result.success, result.pipeline.report
    page = html.fromstring((result.manifest.parent / "main.html").read_bytes())
    serialized = page.get_element_by_id("df-metadata").text
    assert "keep-this-private" not in serialized
    assert "routines/reduce.py" not in serialized
    assert "This second paragraph" not in serialized
    assert "description must not execute" not in serialized
    entries = json.loads(serialized)["resources"]
    annotations = [
        record["producer"]
        for ref, record in entries.items()
        if ref.startswith("data:result@") and "producer" in record
    ]
    if expected:
        assert annotations
        assert all(item["id"].startswith("activity:sha256:") for item in annotations)
        assert all(
            {k: v for k, v in item.items() if k != "id"}
            == {
                "title": "Summarize observations",
                "stage": "analysis",
                "summary": "Reduce the input observations.",
                "code": ["reduce.py"],
            }
            for item in annotations
        )
    else:
        assert not annotations
        assert "reduce.py" not in serialized
        assert "Summarize observations" not in serialized


@pytest.mark.parametrize(
    "ref", ["data:result#/value", "figure:plot", "data:result@sha256:" + "e" * 64]
)
def test_operation_policy_uses_whole_versionless_data_ids(ref: str) -> None:
    with pytest.raises(ValueError):
        TargetPolicy.parse("main", {"public_operations": [ref]})


def test_literal_declaration_is_local_intent_only(tmp_path):
    from docforge.provenance import describe_script, ProvenanceStore

    src = tmp_path / "calculate.py"
    src.write_text(
        '"""Build a profile."""\nOPERATION = {"inputs":["not-observed"], "stage":"plot-data",'
        '"outputs":["profile"],"parameters":{"alpha":"coefficient"}}\nraise RuntimeError\n'
    )
    desc = describe_script(src)
    assert desc.to_dict()["schema"] == "docforge.operation.v1"
    with recorded_run(tmp_path, id="calculate", code=["calculate.py"]) as run:
        run.write_json("profile", "profile.json", {"n": 4})
    receipt = read_receipt(tmp_path, "profile.json.receipt.json")
    assert receipt.parameters["operation_declaration"] == desc.to_dict()
    graph = ProvenanceStore.open(tmp_path).trace("data:profile")
    assert "data:not-observed" not in graph.nodes
    assert any(
        n["kind"] == "activity" and n["summary"] == "Build a profile."
        for n in graph.nodes.values()
    )
    src.write_text("OPERATION = dict(title='dynamic')\n")
    with pytest.raises(ValueError):
        describe_script(src)
