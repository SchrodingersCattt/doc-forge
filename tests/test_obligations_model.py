"""Policy validation, coverage, the evidence resolver and the validator registry."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from docforge.contracts import ResourceRef
from docforge.obligations import (
    AuditPolicy,
    CheckRegistry,
    CheckResult,
    EvidenceError,
    FileEvidenceResolver,
    compute_coverage,
    load_policy,
)
from docforge.obligations.checks import run_check, CheckExecutionError


BASE: dict[str, Any] = {
    "schema": "docforge.audit.policy.v1",
    "id": "p",
    "version": "1",
    "roles": {"reviewer": ["human:a"]},
    "obligations": [{
        "id": "o",
        "target": "data:summary",
        "requires": [{"coverage": {
            "population": {"ids": ["c1", "c2"]},
            "observations": {"ref": "data:obs", "key": "case"},
        }}],
    }],
}


def _policy(edit=None) -> AuditPolicy:
    document = copy.deepcopy(BASE)
    if edit is not None:
        edit(document)
    return AuditPolicy.from_dict(document)


def _obligation(document: dict) -> dict:
    return document["obligations"][0]


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (lambda d: d.update(extra=1), "unknown key"),
        (lambda d: _obligation(d).update(colour="red"), "obligation 'o' has unknown key"),
        (lambda d: _obligation(d)["requires"].append({"plot": {}}), "unknown requirement kind 'plot'"),
        (lambda d: _obligation(d).update(target="summary"), "obligation 'o' target"),
        (lambda d: _obligation(d)["requires"][0]["coverage"]["observations"].update(ref="data:Obs"), "observations ref"),
        (lambda d: _obligation(d)["requires"][0]["coverage"]["population"].update(ids=["c1", "c1"]), "more than once"),
        (lambda d: _obligation(d)["requires"][0]["coverage"].update(population={"ref": "data:obs"}), "observations themselves"),
        (lambda d: _obligation(d)["requires"][0]["coverage"].update(allow_excluded=True), "exclusions"),
        (lambda d: _obligation(d)["requires"].append({"review": {"roles": ["editor"]}}), "does not define"),
        (lambda d: _obligation(d).update(exceptions={"allowed": True, "roles": []}), "at least one role"),
        (lambda d: _obligation(d).update(severity="blocking"), "severity"),
        (lambda d: _obligation(d)["requires"].append({"check": {"kind": "x", "inputs": {"target": "data:obs"}}}), "reserved"),
        (lambda d: _obligation(d)["requires"].append({"check": {"kind": "x", "inputs": {"a": "data:obs"}, "must": "fail"}}), "must"),
        (lambda d: _obligation(d)["requires"].append({"check": {"kind": "x", "inputs": {"a": "data:obs"}, "parameters": {"p": "/etc/x"}}}), "absolute path"),
        (lambda d: d["roles"].update(bot=["tool:x"]), "a tool cannot hold a role"),
        (lambda d: d.update(obligations=[]), "declares no obligations"),
        (lambda d: d["obligations"].append(copy.deepcopy(d["obligations"][0])), "more than once"),
    ],
)
def test_policy_validation_names_the_problem(edit, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _policy(edit)


def test_policy_digest_follows_content_not_formatting(tmp_path: Path) -> None:
    compact = tmp_path / "compact.json"
    compact.write_text(json.dumps(BASE), encoding="utf-8")
    pretty = tmp_path / "pretty.json"
    pretty.write_text(json.dumps(BASE, indent=4), encoding="utf-8")
    assert load_policy(compact).digest == load_policy(pretty).digest
    assert _policy(lambda d: _obligation(d).update(description="changed")).digest != load_policy(compact).digest
    repeated = tmp_path / "repeated.json"
    repeated.write_text('{"schema": "docforge.audit.policy.v1", "id": "p", "id": "q"}', encoding="utf-8")
    with pytest.raises(ValueError, match="appears twice"):
        load_policy(repeated)


def test_policy_yaml_when_pyyaml_is_present(tmp_path: Path) -> None:
    yaml = pytest.importorskip("yaml")
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(BASE), encoding="utf-8")
    assert load_policy(path).digest == _policy().digest


def test_policy_round_trips_through_to_dict() -> None:
    policy = _policy(lambda d: _obligation(d)["requires"].append({"review": {"roles": ["reviewer"], "inputs": ["data:obs"]}}))
    assert AuditPolicy.from_dict(policy.to_dict()) == policy


def test_coverage_reports_every_category_by_identity() -> None:
    report = compute_coverage(
        ["a", "b", "c", "d", "e", 7],
        [{"id": "a"}, {"id": "a"}, {"id": "b"}, {"id": "x"}, {"id": "7"}, {"other": 1}, {"id": "d"}],
        key="id",
        exclusions=[{"id": "c", "reason": "failed run"}, {"id": "d", "reason": " "}],
        exclusion_key="id",
        allow_excluded=True,
    )
    assert not report.passed
    assert report.listed["missing"] == ("e",)
    assert report.listed["unexpected"] == ("x",)
    assert report.listed["duplicates"] == ("a",)
    assert report.listed["excluded"] == (("c", "failed run"),)
    assert report.listed["excluded_without_reason"] == ("d",)
    assert report.counts["invalid_observation_ids"] == 1
    assert report.counts["included"] == 3  # a, b and 7; d is excluded (without a reason)


def test_coverage_is_not_a_row_count_and_truncation_is_disclosed() -> None:
    population = [f"c{index:04d}" for index in range(500)]
    observations = [{"id": item} for item in population[:100]] * 5  # 500 rows, 100 cases
    report = compute_coverage(population, observations, key="id", max_listed=10)
    assert not report.passed
    assert report.counts["missing"] == 400 and len(report.listed["missing"]) == 10
    assert "missing" in report.truncated and "duplicates" in report.truncated
    assert any("(first 10 of 400 listed)" in line for line in report.problems())
    other = compute_coverage(population, [{"id": item} for item in population[100:200]] * 5, key="id", max_listed=10)
    assert other.counts == report.counts and other.identity_digest != report.identity_digest


def test_coverage_reports_duplicate_exclusion_rows() -> None:
    report = compute_coverage(
        ["a", "b"], [{"id": "a"}], key="id", allow_excluded=True,
        exclusions=[{"id": "b", "reason": "poor signal"}, {"id": "b", "reason": "measurement failed"}],
    )
    assert not report.passed
    assert report.counts["exclusion_duplicates"] == 1
    assert report.listed["exclusion_duplicates"] == ("b",)
    assert any("more than one exclusion record" in line for line in report.problems())


def _resolver(tmp_path: Path, artifacts: dict) -> FileEvidenceResolver:
    return FileEvidenceResolver(tmp_path, artifacts)


def test_resolver_reads_json_and_csv_with_selectors(tmp_path: Path) -> None:
    (tmp_path / "p.json").write_text(json.dumps({"cases": ["a", "b"], "rows": [{"id": "a"}]}), encoding="utf-8")
    (tmp_path / "t.csv").write_text("id,value\na,1\nb,2\n", encoding="utf-8")
    resolver = _resolver(tmp_path, {"data:p": {"path": "p.json", "key": "id"}, "data:t": {"path": "t.csv"}})
    assert resolver.values(ResourceRef.parse("data:p#/cases")) == ["a", "b"]
    assert resolver.values(ResourceRef.parse("data:p#/rows")) == ["a"]
    assert resolver.values(ResourceRef.parse("data:t#value")) == ["1", "2"]
    assert resolver.records(ResourceRef.parse("data:t")) == [{"id": "a", "value": "1"}, {"id": "b", "value": "2"}]
    assert resolver.digest(ResourceRef.parse("data:t#value")) == resolver.digest(ResourceRef.parse("data:t"))
    with pytest.raises(EvidenceError, match="does not exist"):
        resolver.values(ResourceRef.parse("data:p#/missing"))
    with pytest.raises(EvidenceError, match="not in the artifact map"):
        resolver.digest(ResourceRef.parse("data:q"))
    assert not resolver.exists(ResourceRef.parse("data:q"))


def test_resolver_distinguishes_missing_json_members_and_nulls(tmp_path: Path) -> None:
    (tmp_path / "cases.json").write_text('{"cases": [{"id": null}], "missing_ids": [{"value": 1}]}', encoding="utf-8")
    resolver = _resolver(tmp_path, {"data:cases": {"path": "cases.json", "key": "id"}})
    assert resolver.values(ResourceRef.parse("data:cases#/cases")) == [None]
    assert resolver.exists(ResourceRef.parse("data:cases#/cases/0/id"))
    assert not resolver.exists(ResourceRef.parse("data:cases#/cases/0/unknown"))
    with pytest.raises(EvidenceError, match="has no field"):
        resolver.values(ResourceRef.parse("data:cases#/missing_ids"))
    with pytest.raises(EvidenceError, match="does not exist"):
        resolver.digest(ResourceRef.parse("data:cases#/cases/0/unknown"))


@pytest.mark.parametrize("path", ["../outside.json", "/abs/file.json", "C:/abs/file.json"])
def test_resolver_refuses_paths_outside_the_workspace(tmp_path: Path, path: str) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (tmp_path / "outside.json").write_text("[]", encoding="utf-8")
    try:
        resolver = _resolver(workspace, {"data:x": {"path": path}})
    except ValueError:
        return
    with pytest.raises(EvidenceError):
        resolver.digest(ResourceRef.parse("data:x"))


def test_resolver_refuses_malformed_evidence(tmp_path: Path) -> None:
    (tmp_path / "dup.json").write_text('{"a": 1, "a": 2}', encoding="utf-8")
    (tmp_path / "ragged.csv").write_text("id,value\na\n", encoding="utf-8")
    resolver = _resolver(tmp_path, {"data:dup": {"path": "dup.json"}, "data:ragged": {"path": "ragged.csv"}})
    with pytest.raises(EvidenceError, match="appears twice"):
        resolver.digest(ResourceRef.parse("data:dup"))
    with pytest.raises(EvidenceError, match="field"):
        resolver.records(ResourceRef.parse("data:ragged"))
    with pytest.raises(ValueError, match="version or a selector"):
        _resolver(tmp_path, {"data:dup#/a": {"path": "dup.json"}})


def test_registry_refuses_replacing_builtins_and_bad_results() -> None:
    registry = CheckRegistry()
    with pytest.raises(ValueError, match="built in"):
        registry.register("coverage", lambda inputs, parameters: CheckResult(True), version="9")
    with pytest.raises(ValueError, match="needs a version"):
        registry.register("mine", lambda inputs, parameters: CheckResult(True), version="")
    registered = registry.register("mine", lambda inputs, parameters: {"passed": True}, version="1")
    with pytest.raises(ValueError, match="already registered"):
        registry.register("mine", lambda inputs, parameters: CheckResult(True), version="2")
    with pytest.raises(CheckExecutionError, match="must return a CheckResult"):
        run_check(registered, {}, {})
    with pytest.raises(TypeError, match="must be a bool"):
        CheckResult("yes")  # type: ignore[arg-type]
