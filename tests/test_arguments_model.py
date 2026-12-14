"""Argument graph model: every validation rejection, serialization and the sidecar store."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from docforge.arguments import (
    SCHEMA,
    Anchor,
    ArgumentGraph,
    Claim,
    Evidence,
    Relation,
    RelationAnchor,
    dumps_graph,
    load_evidence_versions,
    load_graph,
    write_graph,
)
from docforge.contracts import digest_bytes

V1 = digest_bytes(b"version one")


def base() -> dict:
    return {
        "schema": SCHEMA,
        "claims": [
            {
                "id": "obs",
                "kind": "observation",
                "statement": "The signal rises with temperature.",
                "scope": "between 280 K and 320 K",
                "assumptions": ["the sensor is linear"],
                "limitations": ["one sample"],
                "anchors": [{"document": "main", "block": "b2", "quote": "signal rises"}],
                "evidence": [{"ref": "data:series.signal#/rows/3", "role": "supports", "version": V1}],
            },
            {
                "id": "interp",
                "kind": "interpretation",
                "statement": "The rate is thermally activated.",
                "evidence": [{"ref": "figure:arrhenius/panel-a", "role": "supports", "version": None}],
            },
        ],
        "relations": [
            {
                "id": "r1",
                "type": "inference",
                "source": "obs",
                "target": "interp",
                "anchor": {"document": "main", "block": "b2", "connective": "therefore"},
                "note": "declared by the author",
            },
        ],
    }


def rejected(mutate) -> str:
    payload = base()
    mutate(payload)
    with pytest.raises(ValueError) as caught:
        ArgumentGraph.from_dict(payload)
    return str(caught.value)


def test_valid_graph_round_trips() -> None:
    graph = ArgumentGraph.from_dict(base())
    assert ArgumentGraph.from_dict(graph.to_dict()) == graph
    assert graph.claim("obs").evidence[0].version == V1
    assert graph.claim("interp").evidence[0].version == ""
    assert graph.relation("r1").carries_dependence


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (lambda g: g["claims"].append(copy.deepcopy(g["claims"][0])), "duplicate claim id: obs"),
        (lambda g: g["relations"].append(dict(g["relations"][0], type="support")), "duplicate relation id: r1"),
        (lambda g: g["relations"][0].update(source="ghost"), "relation r1: source names an unknown claim: ghost"),
        (lambda g: g["relations"][0].update(target="ghost"), "relation r1: target names an unknown claim: ghost"),
        (
            lambda g: g["claims"][1]["evidence"].append({"ref": "claim:ghost", "role": "supports"}),
            "claim interp: evidence claim:ghost names an unknown claim",
        ),
        (lambda g: g["claims"][0]["evidence"][0].update(ref="not a ref"), "claim 'obs'"),
        (lambda g: g["claims"][0]["evidence"][0].update(ref="data:Bad"), "malformed evidence reference"),
        (lambda g: g["claims"][0]["evidence"][0].update(ref="obligation:x"), "has kind 'obligation'"),
        (lambda g: g["claims"][0]["evidence"][0].update(ref=f"data:x@{V1}"), "must not carry '@version'"),
        (lambda g: g["claims"][1]["evidence"].append({"ref": "claim:obs/part", "role": "supports"}), "cited whole"),
        (lambda g: g["claims"][0]["evidence"][0].update(role="proves"), "unknown role 'proves'"),
        (lambda g: g["claims"][0]["evidence"][0].update(version="sha256:short"), "assessed version"),
        (lambda g: g["claims"][0]["evidence"].append(dict(g["claims"][0]["evidence"][0])), "cited twice"),
        (
            lambda g: g["claims"][0]["evidence"].append({"ref": "claim:obs", "role": "supports"}),
            "claim obs: a claim cannot cite itself",
        ),
        (lambda g: g["relations"][0].update(target="obs"), "relation r1: source and target are the same claim"),
        (lambda g: g["relations"][0].update(type="proves"), "relation r1: unknown relation type 'proves'"),
        (lambda g: g["claims"][0]["anchors"][0].update(document=""), "anchor document id"),
        (lambda g: g["claims"][0]["anchors"][0].update(block=""), "needs exactly one of 'block'"),
        (lambda g: g["claims"][0]["anchors"][0].update(label="fig"), "needs exactly one of 'block'"),
        (lambda g: g["claims"][0]["anchors"][0].update(block=" b2"), "one line without surrounding whitespace"),
        (lambda g: g["claims"][0]["anchors"].append({"document": "main", "block": "b2"}), "anchored twice"),
        (lambda g: g["relations"][0]["anchor"].update(document=""), "anchor document id"),
        (lambda g: g["relations"][0]["anchor"].update(block=""), "needs exactly one of 'block'"),
        (lambda g: g["relations"][0]["anchor"].update(connective=""), "connective"),
        (lambda g: g["relations"][0]["anchor"].update(occurrence=1), "'occurrence' and 'of' are given together"),
        (lambda g: g["relations"][0]["anchor"].update(occurrence=3, of=2), "occurrence 3 is larger than 'of' 2"),
        (lambda g: g["relations"][0]["anchor"].update(occurrence=0, of=2), "must be a positive integer"),
        (lambda g: g["relations"][0]["anchor"].update(occurrence=True, of=2), "must be a positive integer"),
        (lambda g: g["claims"][0].update(id="Obs"), "claim id is not a valid id"),
        (lambda g: g["claims"][0].update(kind="Big Claim"), "claim obs: kind"),
        (lambda g: g["claims"][0].update(statement="  "), "claim obs: statement must not be empty"),
        (lambda g: g["claims"][0].update(assumptions="one"), "assumptions must be a list"),
        (lambda g: g["claims"][0].update(limitations=[""]), "entry of limitations must not be empty"),
        (lambda g: g["claims"][0].update(review={"path": "r.json", "digest": "x"}), "digest of review receipt"),
        (lambda g: g["claims"][0].update(review={"path": "/abs/r.json", "digest": V1}), "review receipt path"),
        (lambda g: g["claims"][0].update(colour="red"), "unknown field(s): colour"),
        (lambda g: g["claims"][0].pop("statement"), "missing field(s): statement"),
        (lambda g: g["relations"][0].update(weight=1), "unknown field(s): weight"),
        (lambda g: g.update(schema="docforge.arguments.v0"), "unsupported argument graph schema"),
        (lambda g: g.update(extra=1), "unknown field(s): extra"),
        (lambda g: g.update(claims={}), "claims must be a list"),
    ],
)
def test_validation_rejections_name_the_offender(mutate, needle: str) -> None:
    assert needle in rejected(mutate)


def _pair(first_type: str, second_type: str, *, reverse: bool) -> str:
    def mutate(g: dict) -> None:
        g["relations"] = [
            {"id": "p1", "type": first_type, "source": "obs", "target": "interp"},
            {
                "id": "p2", "type": second_type,
                "source": "interp" if reverse else "obs", "target": "obs" if reverse else "interp",
            },
        ]

    return rejected(mutate)


def test_contrast_and_contradiction_pairs_declared_twice_are_rejected() -> None:
    message = _pair("contrast", "contradiction", reverse=True)
    assert "relation p2" in message and "relation p1" in message and "keep one" in message
    assert "already declared by relation p1" in _pair("contrast", "contrast", reverse=True)
    assert "already declared by relation p1" in _pair("contradiction", "contradiction", reverse=False)
    assert "relation p2: repeats relation p1" in _pair("support", "support", reverse=False)
    # Opposite directions of a directed relation, and different symmetric types other
    # than contrast/contradiction, are distinct declarations.
    payload = base()
    payload["relations"] = [
        {"id": "p1", "type": "association", "source": "obs", "target": "interp"},
        {"id": "p2", "type": "contrast", "source": "interp", "target": "obs"},
    ]
    ArgumentGraph.from_dict(payload)


def test_condition_and_assumption_take_a_claim_or_free_text() -> None:
    graph = ArgumentGraph.from_dict(dict(base(), relations=[
        {"id": "c1", "type": "condition", "text": "at constant pressure", "target": "interp"},
        {"id": "a1", "type": "assumption", "source": "obs", "target": "interp"},
    ]))
    assert graph.relation("c1").source == ""
    with pytest.raises(ValueError, match="relation c1: a condition relation needs exactly one of"):
        Relation("c1", "condition", "interp", source="obs", text="also text")
    with pytest.raises(ValueError, match="relation c1: a condition relation needs exactly one of"):
        Relation("c1", "condition", "interp", text="   ")
    with pytest.raises(ValueError, match="relation s1: 'text' is only allowed"):
        Relation("s1", "support", "interp", source="obs", text="free")
    with pytest.raises(ValueError, match="relation s1: a support relation needs a 'source'"):
        Relation("s1", "support", "interp")


def test_claims_citing_each_other_in_a_cycle_are_rejected() -> None:
    def mutate(g: dict) -> None:
        g["claims"][0]["evidence"].append({"ref": "claim:interp", "role": "context"})
        g["claims"][1]["evidence"].append({"ref": "claim:obs", "role": "supports"})

    assert "cycle: obs -> interp -> obs" in rejected(mutate)


def test_constructors_refuse_wrong_types() -> None:
    with pytest.raises(ValueError, match="anchors must be Anchor objects"):
        Claim("a", "statement", "result", anchors=({"document": "main", "block": "b1"},))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="relation anchor in document 'main'"):
        RelationAnchor("main", "therefore", block="b1", occurrence=1)
    with pytest.raises(ValueError, match="evidence must be Evidence objects"):
        Claim("a", "statement", "result", evidence=("data:x",))  # type: ignore[arg-type]
    assert Anchor("main", label="sec:intro").target == "label sec:intro"
    assert Evidence("data:x", "context", None).version == ""  # type: ignore[arg-type]


def test_serialization_is_deterministic(tmp_path: Path) -> None:
    graph = ArgumentGraph.from_dict(base())
    text = dumps_graph(graph)
    assert text == dumps_graph(ArgumentGraph.from_dict(json.loads(text)))
    assert text.endswith("\n") and json.loads(text)["schema"] == SCHEMA
    assert graph.digest == ArgumentGraph.from_dict(json.loads(text)).digest
    write_graph(graph, tmp_path, "a.json")
    write_graph(graph, tmp_path, "b.json")
    assert (tmp_path / "a.json").read_bytes() == (tmp_path / "b.json").read_bytes() == text.encode("utf-8")
    assert load_graph(tmp_path, "a.json") == graph


def test_write_graph_keeps_an_existing_file_and_confines_paths(tmp_path: Path) -> None:
    graph = ArgumentGraph.from_dict(base())
    write_graph(graph, tmp_path)
    with pytest.raises(FileExistsError):
        write_graph(graph, tmp_path)
    write_graph(graph, tmp_path, overwrite=True)
    with pytest.raises(ValueError):
        write_graph(graph, tmp_path, "../outside.json")
    with pytest.raises(ValueError):
        load_graph(tmp_path, "../outside.json")


def test_load_graph_reports_the_file_and_the_offender(tmp_path: Path) -> None:
    payload = base()
    payload["relations"][0]["target"] = "ghost"
    (tmp_path / "bad.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="argument graph bad.json: relation r1: target names an unknown claim"):
        load_graph(tmp_path, "bad.json")
    (tmp_path / "dup.json").write_text('{"schema": "x", "schema": "y"}', encoding="utf-8")
    with pytest.raises(ValueError, match="repeated key 'schema'"):
        load_graph(tmp_path, "dup.json")
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="argument graph broken.json is not valid JSON"):
        load_graph(tmp_path, "broken.json")
    with pytest.raises(FileNotFoundError):
        load_graph(tmp_path, "missing.json")


def test_yaml_graph_round_trips_when_pyyaml_is_present(tmp_path: Path) -> None:
    yaml = pytest.importorskip("yaml")
    graph = ArgumentGraph.from_dict(base())
    path = write_graph(graph, tmp_path, "docforge.arguments.yaml")
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["schema"] == SCHEMA
    assert load_graph(tmp_path, "docforge.arguments.yaml") == graph
    assert dumps_graph(graph, as_yaml=True) == path.read_text(encoding="utf-8")
    (tmp_path / "dup.yml").write_text("schema: a\nschema: b\n", encoding="utf-8")
    with pytest.raises(ValueError, match="repeated key 'schema'"):
        load_graph(tmp_path, "dup.yml")
    (tmp_path / "code.yml").write_text("!!python/object/apply:os.system ['echo']\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid YAML"):
        load_graph(tmp_path, "code.yml")


def test_evidence_versions_file(tmp_path: Path) -> None:
    (tmp_path / "v.json").write_text(json.dumps({"data:series.signal": V1}), encoding="utf-8")
    assert load_evidence_versions(tmp_path, "v.json") == {"data:series.signal": V1}
    (tmp_path / "bad.json").write_text(json.dumps({"data:x": "abc"}), encoding="utf-8")
    with pytest.raises(ValueError, match="version of entry 1"):
        load_evidence_versions(tmp_path, "bad.json")
    (tmp_path / "list.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="must hold a JSON object"):
        load_evidence_versions(tmp_path, "list.json")
