"""Review receipts (valid, stale, invalid) and staleness carried through dependence relations."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from docforge.arguments import (
    REVIEW_KIND,
    ArgumentGraph,
    Claim,
    Evidence,
    Relation,
    ReviewRef,
    assess_claims,
    check_arguments,
    record_review,
)
from docforge.contracts import Actor, Binding, Receipt, digest_bytes, digest_json, read_receipt, write_receipt

V1 = digest_bytes(b"version one")
V2 = digest_bytes(b"version two")
F1 = digest_bytes(b"figure one")
REVIEWER = Actor("human", "reviewer-a")


def graph_with(relation_type: str = "inference") -> ArgumentGraph:
    return ArgumentGraph(
        (
            Claim(
                "rise", "The signal rises with temperature.", "observation",
                evidence=(Evidence("data:series.signal", "supports"),),
            ),
            Claim(
                "active", "The rate is thermally activated.", "interpretation",
                evidence=(Evidence("figure:fit/panel-a", "supports"),),
            ),
        ),
        (Relation("r1", relation_type, "active", source="rise"),),
    )


VERSIONS = {"data:series.signal": V1, "figure:fit/panel-a": F1}


def reviewed(tmp_path: Path, relation_type: str = "inference", versions=VERSIONS) -> ArgumentGraph:
    graph = graph_with(relation_type)
    graph = record_review(
        graph, "rise", actor=REVIEWER, verdict="accepted", evidence_versions=versions,
        root=tmp_path, relative_path="reviews/rise.json", note="checked the raw series",
    )
    return record_review(
        graph, "active", actor=Actor("agent", "checker"), verdict="accepted", evidence_versions=versions,
        root=tmp_path, relative_path="reviews/active.json",
    )


def review_of(graph: ArgumentGraph, tmp_path: Path, claim_id: str, versions=VERSIONS):
    return assess_claims(graph, evidence_versions=versions, receipts_root=tmp_path)[claim_id]


def test_recorded_review_is_current_and_attributed(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    rise = graph.claim("rise")
    assert rise.evidence[0].version == V1 and rise.review.path == "reviews/rise.json"
    receipt = read_receipt(tmp_path, "reviews/rise.json")
    assert receipt.kind == REVIEW_KIND and receipt.subject == "claim:rise" and receipt.evidence == "imported"
    assert receipt.status == "pass" and receipt.parameters["verdict"] == "accepted"
    assert receipt.digest == rise.review.digest
    # The downstream review binds the claim it rests on.
    active = read_receipt(tmp_path, "reviews/active.json")
    assert [item.role for item in active.inputs] == ["supports", "premise"]
    assert active.inputs[0].digest == F1  # version observed for this specific panel

    report = check_arguments(graph, evidence_versions=VERSIONS, receipts_root=tmp_path)
    assert report.status == "pass", [item.message for item in report.diagnostics]
    state = review_of(graph, tmp_path, "rise").review
    assert (state.state, state.actor_type, state.actor_id, state.verdict) == ("current", "human", "reviewer-a", "accepted")


def test_review_goes_stale_after_an_evidence_version_change(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    changed = {"data:series.signal": V2, "figure:fit/panel-a": F1}
    state = review_of(graph, tmp_path, "rise", changed).review
    assert state.state == "stale" and "data:series.signal" in state.reason
    report = check_arguments(graph, evidence_versions=changed, receipts_root=tmp_path)
    assert {item.code for item in report.diagnostics} >= {"argument.evidence.stale", "argument.review.stale"}
    assert report.status == "warn"
    assert check_arguments(graph, evidence_versions=changed, receipts_root=tmp_path, strict=True).status == "fail"


def test_review_goes_stale_when_the_statement_changes(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    rise = graph.claim("rise")
    edited = graph.replace_claim(replace(rise, statement="The signal rises steeply."))
    state = review_of(edited, tmp_path, "rise").review
    assert state.state == "stale" and "statement" in state.reason


def test_review_without_receipts_root_is_unknown_and_absent_review_is_missing(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    assert assess_claims(graph, evidence_versions=VERSIONS)["rise"].review.state == "unknown"
    assert review_of(graph_with(), tmp_path, "rise").review.state == "missing"


def _invalid(graph: ArgumentGraph, tmp_path: Path) -> str:
    state = review_of(graph, tmp_path, "rise").review
    assert state.state == "invalid"
    report = check_arguments(graph, evidence_versions=VERSIONS, receipts_root=tmp_path)
    assert report.status == "fail"
    assert any(item.code == "argument.review.invalid" and item.severity == "error" for item in report.diagnostics)
    return state.reason


def test_tampered_receipt_is_invalid(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    path = tmp_path / "reviews" / "rise.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["parameters"]["verdict"] = "rejected"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert "does not match its digest" in _invalid(graph, tmp_path)


def test_tampered_and_redigested_receipt_is_invalid(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    path = tmp_path / "reviews" / "rise.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["inputs"][0]["digest"] = V2
    payload.pop("digest")
    payload.pop("created_at", None)
    payload["digest"] = digest_json(payload)
    path.write_text(json.dumps(payload), encoding="utf-8")
    read_receipt(tmp_path, "reviews/rise.json")  # verifies on its own
    assert "not the digest" in _invalid(graph, tmp_path)


def test_replaced_receipt_is_invalid(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    # A valid receipt for the same claim, recorded later with another verdict, copied over the first.
    record_review(
        graph, "rise", actor=Actor("human", "someone-else"), verdict="needs-revision", evidence_versions=VERSIONS,
        root=tmp_path, relative_path="reviews/other.json",
    )
    (tmp_path / "reviews" / "rise.json").write_bytes((tmp_path / "reviews" / "other.json").read_bytes())
    assert "not the digest" in _invalid(graph, tmp_path)


def test_deleted_receipt_is_invalid(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    (tmp_path / "reviews" / "rise.json").unlink()
    assert "does not exist" in _invalid(graph, tmp_path)


def _point_at(graph: ArgumentGraph, tmp_path: Path, receipt: Receipt) -> ArgumentGraph:
    write_receipt(receipt, tmp_path, "reviews/forged.json")
    rise = graph.claim("rise")
    return graph.replace_claim(replace(rise, review=ReviewRef("reviews/forged.json", receipt.digest)))


@pytest.mark.parametrize(
    ("changes", "needle"),
    [
        ({"kind": "data.transform"}, "of kind 'data.transform'"),
        ({"subject": "claim:active"}, "is about claim:active"),
        ({"actor": Actor("tool", "script")}, "actor is a tool"),
        ({"evidence": "recorded"}, "evidence level is 'recorded'"),
        ({"parameters": {"verdict": "maybe"}}, "verdict is 'maybe'"),
        ({"status": "fail"}, "does not fit its status"),
        ({"outputs": (Binding("output", "data:x", V1),)}, "binds outputs"),
    ],
)
def test_receipt_that_is_not_a_review_of_the_claim_is_invalid(tmp_path: Path, changes, needle: str) -> None:
    graph = reviewed(tmp_path)
    original = read_receipt(tmp_path, "reviews/rise.json")
    if "parameters" in changes:
        changes = {"parameters": dict(original.parameters, **changes["parameters"])}
    forged = _point_at(graph, tmp_path, replace(original, **changes))
    assert needle in _invalid(forged, tmp_path)


def test_rejected_review_is_current_but_reported(tmp_path: Path) -> None:
    graph = record_review(
        graph_with(), "rise", actor=REVIEWER, verdict="rejected", evidence_versions=VERSIONS,
        root=tmp_path, relative_path="r.json",
    )
    assert read_receipt(tmp_path, "r.json").status == "fail"
    report = check_arguments(graph, evidence_versions=VERSIONS, receipts_root=tmp_path)
    rejected = [item for item in report.diagnostics if item.code == "argument.review.rejected"]
    assert len(rejected) == 1 and rejected[0].details["claim"] == "rise"


def test_record_review_refusals(tmp_path: Path) -> None:
    graph = graph_with()
    with pytest.raises(ValueError, match="no current version for evidence data:series.signal"):
        record_review(graph, "rise", actor=REVIEWER, verdict="accepted", evidence_versions={}, root=tmp_path,
                      relative_path="r.json")
    with pytest.raises(ValueError, match="human or agent"):
        record_review(graph, "rise", actor=Actor("tool", "x"), verdict="accepted", evidence_versions=VERSIONS,
                      root=tmp_path, relative_path="r.json")
    with pytest.raises(ValueError, match="unknown verdict"):
        record_review(graph, "rise", actor=REVIEWER, verdict="fine", evidence_versions=VERSIONS, root=tmp_path,
                      relative_path="r.json")
    with pytest.raises(ValueError, match="unknown claim id: ghost"):
        record_review(graph, "ghost", actor=REVIEWER, verdict="accepted", evidence_versions=VERSIONS,
                      root=tmp_path, relative_path="r.json")
    assert not (tmp_path / "r.json").exists()
    record_review(graph, "rise", actor=REVIEWER, verdict="accepted", evidence_versions=VERSIONS, root=tmp_path,
                  relative_path="r.json")
    with pytest.raises(FileExistsError):
        record_review(graph, "rise", actor=REVIEWER, verdict="accepted", evidence_versions=VERSIONS,
                      root=tmp_path, relative_path="r.json")
    with pytest.raises(ValueError):
        record_review(graph, "rise", actor=REVIEWER, verdict="accepted", evidence_versions=VERSIONS,
                      root=tmp_path, relative_path="../escape.json")


# --- staleness carried through relations -------------------------------------------------------


def test_upstream_stale_evidence_flags_the_dependent_claim(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    changed = {"data:series.signal": V2, "figure:fit/panel-a": F1}
    active = review_of(graph, tmp_path, "active", changed)
    # Its own evidence is current, but the claim it rests on is not.
    assert [item.state for item in active.evidence] == ["current"]
    assert active.reassess and active.review.state == "stale"
    (issue,) = active.upstream
    assert (issue.claim, issue.via, issue.type, issue.stale) == ("rise", "r1", "inference", True)
    report = check_arguments(graph, evidence_versions=changed, receipts_root=tmp_path)
    upstream = [item for item in report.diagnostics if item.code == "argument.upstream.reassess"]
    assert len(upstream) == 1 and upstream[0].details["claim"] == "active" and upstream[0].severity == "warning"
    assert report.metrics["reassess"] == ["rise", "active"]
    assert graph.claim("active").statement == "The rate is thermally activated."


def test_upstream_review_not_current_flags_the_dependent_claim(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    (tmp_path / "reviews" / "rise.json").unlink()
    active = review_of(graph, tmp_path, "active")
    assert active.review.state == "stale"
    (issue,) = active.upstream
    assert issue.stale is False and "review is invalid" in issue.reason


def test_contrast_does_not_carry_staleness(tmp_path: Path) -> None:
    graph = reviewed(tmp_path, relation_type="contrast")
    changed = {"data:series.signal": V2, "figure:fit/panel-a": F1}
    active = review_of(graph, tmp_path, "active", changed)
    assert active.upstream == () and active.review.state == "current" and not active.reassess


def test_reassessed_upstream_claim_makes_the_downstream_review_stale(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    changed = {"data:series.signal": V2, "figure:fit/panel-a": F1}
    # The upstream claim is reviewed again against the new data and is settled ...
    graph = record_review(
        graph, "rise", actor=REVIEWER, verdict="accepted", evidence_versions=changed,
        root=tmp_path, relative_path="reviews/rise-2.json",
    )
    rise = review_of(graph, tmp_path, "rise", changed)
    assert rise.review.state == "current" and not rise.reassess
    # ... but the downstream review was given while it rested on the old assessment.
    active = review_of(graph, tmp_path, "active", changed)
    assert active.upstream == () and active.review.state == "stale"
    assert "rests on through relations changed" in active.review.reason
    graph = record_review(
        graph, "active", actor=REVIEWER, verdict="accepted", evidence_versions=changed,
        root=tmp_path, relative_path="reviews/active-2.json",
    )
    assert check_arguments(graph, evidence_versions=changed, receipts_root=tmp_path).status == "pass"


def test_staleness_follows_chains_and_cited_claims(tmp_path: Path) -> None:
    graph = reviewed(tmp_path)
    mechanism = Claim(
        "mech", "A single barrier controls the rate.", "mechanism",
        evidence=(Evidence("claim:active", "supports"),),
    )
    other = Claim("note", "An unrelated remark.", "result")
    graph = ArgumentGraph(graph.claims + (mechanism, other), graph.relations + (
        Relation("r2", "support", "note", source="mech"),
        Relation("r3", "condition", "mech", text="in the dilute limit"),
    ))
    graph = record_review(
        graph, "mech", actor=REVIEWER, verdict="accepted", evidence_versions=VERSIONS,
        root=tmp_path, relative_path="reviews/mech.json",
    )
    assert review_of(graph, tmp_path, "mech").review.state == "current"
    changed = {"data:series.signal": V2, "figure:fit/panel-a": F1}
    states = assess_claims(graph, evidence_versions=changed, receipts_root=tmp_path)
    assert [states[name].upstream[0].claim for name in ("active", "mech", "note")] == ["rise", "active", "mech"]
    assert states["mech"].upstream[0].via == "" and states["mech"].upstream[0].type == "supports"
    assert all(states[name].upstream[0].stale for name in ("active", "mech", "note"))
    assert states["mech"].review.state == "stale"


def test_cycle_of_relations_terminates(tmp_path: Path) -> None:
    graph = graph_with()
    graph = ArgumentGraph(graph.claims, graph.relations + (Relation("back", "support", "rise", source="active"),))
    states = assess_claims(graph, evidence_versions=VERSIONS)
    assert states["rise"].upstream[0].claim == "active" and states["active"].upstream[0].claim == "rise"
