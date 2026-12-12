"""Acceptance tests for audit obligations: evaluation, the strict/draft gate, plan and run.

The synthetic study: an aggregate result ``data:summary`` is reduced from
per-case observations.  The expected population lists four cases; three are
observed and one is excluded with a reason.  The obligation asks for
coverage, a consumer-registered check, a per-case view and a review.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import pytest

from docforge.cli import main
from docforge.contracts import Actor, Binding, Receipt, ResourceRef, digest_json
from docforge.obligations import (
    AuditGate,
    AuditPolicy,
    CheckRegistry,
    CheckResult,
    EvidenceError,
    FileEvidenceResolver,
    ReceiptStore,
    StoredReceipt,
    evaluate,
    gate_report,
    plan,
    record_exception,
    record_review,
    record_view,
    run_checks,
)
from docforge.pipeline import PipelineRunner, Registry


AUDIT = "summary-audit"
KEYS = "summary-keys"
COVERAGE, CHECK, VIEW, REVIEW = 0, 1, 2, 3

ARTIFACTS = {
    "data:summary": {"path": "data/summary.json"},
    "data:population": {"path": "data/population.json"},
    "data:observations": {"path": "data/observations.csv", "key": "case"},
    "data:exclusions": {"path": "data/exclusions.csv", "key": "case"},
    "figure:per-case": {"path": "figures/per-case.json"},
    "figure:extra-plot": {"path": "figures/extra-plot.json"},
    "figure:style": {"path": "figures/style.json", "format": "file"},
}

POLICY: dict[str, Any] = {
    "schema": "docforge.audit.policy.v1",
    "id": "study-audit",
    "version": "1",
    "roles": {
        "reviewer": ["human:rev-a"],
        "approver": ["human:lead"],
    },
    "obligations": [
        {
            "id": AUDIT,
            "target": "data:summary",
            "requires": [
                {"coverage": {
                    "population": {"ref": "data:population#/cases"},
                    "observations": {"ref": "data:observations", "key": "case"},
                    "allow_excluded": True,
                    "exclusions": {"ref": "data:exclusions", "key": "case", "reason": "reason"},
                    "min_count": 2,
                }},
                {"check": {
                    "kind": "spread-within",
                    "inputs": {"observations": "data:observations"},
                    "parameters": {"column": "value", "limit": 5},
                    "must": "pass",
                }},
                {"view": {"artifact": "figure:per-case", "grain": "per-case", "inputs": ["data:observations"]}},
                {"review": {"roles": ["reviewer"], "inputs": ["data:observations"]}},
            ],
            "severity": "required",
            "exceptions": {"allowed": True, "roles": ["approver"]},
        },
        {
            "id": KEYS,
            "target": "data:summary",
            "severity": "advisory",
            "requires": [{"check": {"kind": "unique-keys", "inputs": {"observations": "data:observations"}, "parameters": {"key": "case"}}}],
        },
    ],
}

OBSERVATIONS = "case,value\nc1,1.0\nc2,2.0\nc3,3.0\n"
EXCLUSIONS = "case,reason\nc4,run did not converge\n"


def spread_within(inputs, parameters):
    """A consumer validator: the spread of one numeric column stays within a limit."""

    values = [float(record[parameters["column"]]) for record in inputs["observations"].records()]
    spread = max(values) - min(values)
    passed = spread <= parameters["limit"]
    problems = () if passed else (f"spread {spread} exceeds limit {parameters['limit']}",)
    return CheckResult(passed, problems, {"spread": spread, "cases": len(values)})


class Bench:
    """A workspace with evidence, a policy, a receipt store and a validator registry."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.policy_doc = copy.deepcopy(POLICY)
        self.calls = 0
        self.registry = self.make_registry("1")
        self.store = ReceiptStore(root)
        self.write("data/summary.json", json.dumps({"mean": 2.0}))
        self.write("data/population.json", json.dumps({"cases": ["c1", "c2", "c3", "c4"]}))
        self.write("data/observations.csv", OBSERVATIONS)
        self.write("data/exclusions.csv", EXCLUSIONS)
        self.write("figures/per-case.json", json.dumps({"points": [[1, 1.0], [2, 2.0], [3, 3.0]]}))
        self.write("figures/style.json", json.dumps({"color": "black"}))

    def make_registry(self, version: str) -> CheckRegistry:
        def counted(inputs, parameters):
            self.calls += 1
            return spread_within(inputs, parameters)

        registry = CheckRegistry()
        registry.register("spread-within", counted, version=version)
        return registry

    def write(self, relative: str, text: str) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    @property
    def policy(self) -> AuditPolicy:
        return AuditPolicy.from_dict(self.policy_doc)

    def resolver(self) -> FileEvidenceResolver:
        return FileEvidenceResolver(self.root, ARTIFACTS)

    def run(self, **kwargs: Any):
        kwargs.setdefault("registry", self.registry)
        return run_checks(self.policy, self.resolver(), store=self.store, **kwargs)

    def review(self, reviewer: Actor = Actor("human", "rev-a"), role: str = "reviewer", decision: str = "approve") -> None:
        self.store.write(record_review(self.policy, AUDIT, REVIEW, self.resolver(), reviewer=reviewer, role=role, decision=decision))

    def produce_view(self, calibration: ResourceRef | None = None) -> Receipt:
        source = ResourceRef.parse("data:observations")
        output = ResourceRef.parse("figure:per-case")
        resolver = self.resolver()
        inputs = [Binding("observations", str(source), resolver.digest(source))]
        offset = 0.0
        if calibration is not None:
            offset = float(resolver.values(calibration)[0])
            inputs.append(Binding("calibration", str(calibration), resolver.digest(calibration)))
        points = [[row["case"], float(row["value"]) + offset] for row in resolver.records(source)]
        self.write("figures/per-case.json", json.dumps({"points": points}))
        evidence = Receipt(
            kind="figure.render", subject=str(output), actor=Actor("tool", "per-case-plot", "1"),
            evidence="recorded", status="pass",
            inputs=tuple(inputs),
            outputs=(Binding("figure", str(output), resolver.digest(output)),),
            parameters={"grain": "per-case"},
        )
        self.store.write(record_view(self.policy, AUDIT, VIEW, resolver, evidence=evidence))
        return evidence

    def satisfy(self) -> None:
        outcomes = self.run()
        assert {item.outcome for item in outcomes} == {"pass"}, outcomes
        self.produce_view()
        self.review()

    def state(self, **kwargs: Any):
        kwargs.setdefault("registry", self.registry)
        return evaluate(self.policy, self.resolver(), self.store, **kwargs)

    def status(self, index: int, obligation: str = AUDIT, **kwargs: Any) -> str:
        state = self.state(**kwargs)
        return next(item for item in state.requirements() if (item.obligation, item.index) == (obligation, index)).status

    def gate(self, mode: str, **kwargs: Any):
        kwargs.setdefault("registry", self.registry)
        return AuditGate(self.policy, self.resolver(), self.store, mode=mode, **kwargs).validate()

    def receipt_file(self, obligation: str, index: int | None) -> Path:
        name = f"o.{obligation}.exception.json" if index is None else f"o.{obligation}.r{index}.json"
        return self.root / "audit" / "receipts" / name

    def forge(self, obligation: str, index: int | None, mutate: Callable[[dict], None], *, redigest: bool = True,
              into: int | None | str = "same") -> None:
        """Edit a stored receipt by hand, optionally recomputing its digest, as an attacker could."""

        payload = json.loads(self.receipt_file(obligation, index).read_text(encoding="utf-8"))
        mutate(payload)
        if redigest:
            payload["digest"] = digest_json({key: value for key, value in payload.items() if key not in ("digest", "created_at")})
        target = self.receipt_file(obligation, index if into == "same" else into)  # type: ignore[arg-type]
        target.write_text(json.dumps(payload, indent=2), encoding="utf-8")


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    return Bench(tmp_path / "ws")


def assert_refused(bench: Bench, code: str, *, obligation: str = AUDIT, requirement: int | None = None, **kwargs: Any):
    """Strict refuses with an actionable *code* diagnostic; draft passes with the same finding as a warning."""

    strict = bench.gate("strict", **kwargs)
    assert strict.status == "fail"
    errors = [item for item in strict.diagnostics if item.severity == "error" and item.code == code]
    assert errors, [(item.severity, item.code, item.message) for item in strict.diagnostics]
    if requirement is not None:
        errors = [item for item in errors if item.details.get("requirement") == requirement]
        assert errors, f"no {code} error for requirement {requirement}"
    finding = errors[0]
    assert finding.details["obligation"] == obligation
    assert obligation in finding.message
    if not code.startswith("audit.exception_"):
        assert "To do:" in finding.message and finding.details["action"]
        assert finding.details["target"] == "data:summary"
    draft = bench.gate("draft", **kwargs)
    assert draft.status == "warn" and draft.ok
    assert not [item for item in draft.diagnostics if item.severity == "error"]
    assert any(item.code == code and item.severity == "warning" for item in draft.diagnostics)
    return finding


# -- the satisfied baseline -------------------------------------------------------------------------


def test_satisfied_policy_passes_strict_gate_and_plan_is_empty(bench: Bench) -> None:
    bench.satisfy()
    state = bench.state()
    assert {item.status for item in state.requirements()} == {"satisfied"}
    report = bench.gate("strict")
    assert report.status == "pass" and not report.diagnostics
    assert plan(bench.policy, state).tasks == ()


def test_evaluation_and_gate_write_nothing_and_never_call_consumer_validators(bench: Bench) -> None:
    bench.satisfy()
    calls = bench.calls

    def snapshot() -> dict[str, int]:
        return {str(path): path.stat().st_mtime_ns for path in bench.root.rglob("*")}

    before = snapshot()
    bench.state()
    bench.gate("strict")
    bench.gate("draft")
    assert snapshot() == before
    assert bench.calls == calls


def test_run_checks_writes_failing_receipt_and_never_writes_for_unregistered_validator(bench: Bench) -> None:
    outcomes = bench.run(registry=CheckRegistry())
    by_index = {(item.obligation, item.requirement): item for item in outcomes}
    assert by_index[(AUDIT, CHECK)].outcome == "unavailable"
    assert not bench.receipt_file(AUDIT, CHECK).exists()
    assert by_index[(AUDIT, COVERAGE)].outcome == "pass"
    assert (AUDIT, REVIEW) not in by_index  # reviews are given by people or agents, not by run_checks
    assert (AUDIT, VIEW) not in by_index
    assert not bench.receipt_file(AUDIT, VIEW).exists()


# -- acceptance 5 failure cases ---------------------------------------------------------------------


def test_removed_receipt_is_missing(bench: Bench) -> None:
    bench.satisfy()
    bench.receipt_file(AUDIT, REVIEW).unlink()
    finding = assert_refused(bench, "audit.missing", requirement=REVIEW)
    assert "reviewer" in finding.details["action"] and "human:rev-a" in finding.details["needs"]


def test_removed_observations_are_unavailable(bench: Bench) -> None:
    bench.satisfy()
    (bench.root / "data" / "observations.csv").unlink()
    finding = assert_refused(bench, "audit.unavailable", requirement=COVERAGE)
    assert "data:observations" in finding.message


def test_removed_view_artifact_is_unavailable(bench: Bench) -> None:
    bench.satisfy()
    (bench.root / "figures" / "per-case.json").unlink()
    assert_refused(bench, "audit.unavailable", requirement=VIEW)


def test_rerunning_checks_cannot_refresh_view_evidence(bench: Bench) -> None:
    bench.run()
    bench.review()
    evidence = bench.produce_view()
    path = bench.receipt_file(AUDIT, VIEW)
    original = path.read_bytes()
    bench.write("data/observations.csv", OBSERVATIONS.replace("c1,1.0", "c1,1.5"))

    bench.run()
    bench.review()
    assert path.read_bytes() == original
    assert_refused(bench, "audit.stale", requirement=VIEW)
    with pytest.raises(ValueError, match="every declared input"):
        record_view(bench.policy, AUDIT, VIEW, bench.resolver(), evidence=evidence)

    bench.produce_view()
    assert bench.gate("strict").status == "pass"


def test_view_accepts_attributable_inspection_and_binds_output(bench: Bench) -> None:
    produced = bench.produce_view()
    inspection = replace(
        produced, kind="view.inspect", actor=Actor("human", "inspector"), evidence="imported",
        parameters={"grain": "per-case", "statement": "Compared the plotted rows with the observations."},
    )
    bench.store.write(record_view(bench.policy, AUDIT, VIEW, bench.resolver(), evidence=inspection))
    assert bench.status(VIEW) == "satisfied"
    bench.write("figures/per-case.json", '{"points": []}')
    with pytest.raises(ValueError, match="current view output"):
        record_view(bench.policy, AUDIT, VIEW, bench.resolver(), evidence=inspection)


def test_view_requires_independent_evidence_in_the_stored_record(bench: Bench) -> None:
    bench.satisfy()
    bench.forge(AUDIT, VIEW, lambda payload: payload["parameters"].pop("view_evidence"))
    assert_refused(bench, "audit.invalid", requirement=VIEW)


def test_view_checks_additional_source_inputs(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    calibration = ResourceRef.parse("data:calibration#/offset")
    artifacts = {**ARTIFACTS, "data:calibration": {"path": "data/calibration.json"}}
    monkeypatch.setattr(Bench, "resolver", lambda self: FileEvidenceResolver(self.root, artifacts))
    bench.write("data/calibration.json", '{"offset": 1.0}')
    bench.run()
    bench.review()
    evidence = bench.produce_view(calibration)
    assert bench.gate("strict").status == "pass"

    bench.write("data/calibration.json", '{"offset": 2.0}')
    finding = assert_refused(bench, "audit.stale", requirement=VIEW)
    assert "data:calibration" in finding.message
    with pytest.raises(ValueError, match="another version of input data:calibration"):
        record_view(bench.policy, AUDIT, VIEW, bench.resolver(), evidence=evidence)

    (bench.root / "data" / "calibration.json").unlink()
    assert_refused(bench, "audit.unavailable", requirement=VIEW)


def test_omitted_excluded_case_fails_coverage_and_names_the_case(bench: Bench) -> None:
    bench.satisfy()
    bench.write("data/exclusions.csv", "case,reason\n")  # c4 neither observed nor excluded
    assert bench.status(COVERAGE) == "stale"  # the old pass no longer binds the current exclusions
    assert_refused(bench, "audit.stale", requirement=COVERAGE)
    bench.run()
    finding = assert_refused(bench, "audit.failed", requirement=COVERAGE)
    assert any('"c4"' in line and "no observation" in line for line in finding.details["findings"])


def test_excluded_case_without_reason_fails(bench: Bench) -> None:
    bench.write("data/exclusions.csv", "case,reason\nc4,\n")
    bench.run()
    finding = assert_refused(bench, "audit.failed", requirement=COVERAGE)
    assert any("give no reason" in line for line in finding.details["findings"])


@pytest.mark.parametrize(
    ("rows", "expected"),
    [("c1,1.5\n", "more than one observation"), ("c9,2.5\n", "not in the expected population")],
    ids=["duplicated-case", "unrelated-case"],
)
def test_duplicated_or_unrelated_evidence_fails_coverage(bench: Bench, rows: str, expected: str) -> None:
    bench.write("data/observations.csv", OBSERVATIONS + rows)
    bench.run()
    bench.review()
    finding = assert_refused(bench, "audit.failed", requirement=COVERAGE)
    assert any(expected in line for line in finding.details["findings"])


def test_more_rows_never_stand_in_for_missing_cases(bench: Bench) -> None:
    # Four rows for four expected cases, but c3 is twice and c4 is not there at all.
    bench.write("data/exclusions.csv", "case,reason\n")
    bench.write("data/observations.csv", OBSERVATIONS + "c3,3.5\n")
    bench.run()
    finding = assert_refused(bench, "audit.failed", requirement=COVERAGE)
    assert any('"c4"' in line for line in finding.details["findings"])
    assert any('"c3"' in line for line in finding.details["findings"])


def test_evidence_for_another_target_version_is_wrong_version(bench: Bench) -> None:
    bench.satisfy()
    bench.write("data/summary.json", json.dumps({"mean": 2.5}))
    state = bench.state()
    assert {item.status for item in state.requirements()} == {"wrong-version"}
    assert_refused(bench, "audit.wrong_version", requirement=COVERAGE)


def test_evidence_not_at_the_version_the_policy_pins_is_wrong_version(bench: Bench) -> None:
    bench.satisfy()
    pinned = "data:observations@sha256:" + "0" * 64
    bench.policy_doc["obligations"][0]["requires"][COVERAGE]["coverage"]["observations"]["ref"] = pinned
    finding = assert_refused(bench, "audit.wrong_version", requirement=COVERAGE)
    assert "policy requires version" in finding.message


def test_receipt_about_another_resource_is_wrong_version(bench: Bench) -> None:
    bench.satisfy()

    def retarget(payload: dict) -> None:
        payload["subject"] = payload["subject"].replace("data:summary", "data:population")

    bench.forge(AUDIT, CHECK, retarget)
    assert_refused(bench, "audit.wrong_version", requirement=CHECK)


def test_failing_required_check_fails(bench: Bench) -> None:
    bench.write("data/observations.csv", "case,value\nc1,1.0\nc2,2.0\nc3,30.0\n")
    bench.run()
    bench.review()
    finding = assert_refused(bench, "audit.failed", requirement=CHECK)
    assert any("exceeds limit" in line for line in finding.details["findings"])


def test_hand_edited_pass_without_new_digest_is_invalid(bench: Bench) -> None:
    bench.write("data/observations.csv", "case,value\nc1,1.0\nc2,2.0\nc3,30.0\n")
    bench.run()
    bench.review()
    bench.forge(AUDIT, CHECK, lambda payload: payload.update(status="pass"), redigest=False)
    finding = assert_refused(bench, "audit.invalid", requirement=CHECK)
    assert "does not match its digest" in finding.message


def test_redigested_pass_for_failing_builtin_check_is_invalid(bench: Bench) -> None:
    bench.write("data/exclusions.csv", "case,reason\n")
    bench.run()
    bench.review()
    bench.forge(AUDIT, COVERAGE, lambda payload: payload.update(status="pass"))
    finding = assert_refused(bench, "audit.invalid", requirement=COVERAGE)
    assert "fails on the bound inputs" in finding.message
    assert any('"c4"' in line for line in finding.details["findings"])


def test_redigested_pass_with_altered_metrics_is_invalid(bench: Bench) -> None:
    bench.satisfy()

    def inflate(payload: dict) -> None:
        payload["parameters"]["result"]["metrics"]["counts"]["included"] = 40

    bench.forge(AUDIT, COVERAGE, inflate)
    finding = assert_refused(bench, "audit.invalid", requirement=COVERAGE)
    assert "does not reproduce" in finding.message


def test_redigested_receipt_with_wrong_input_digest_is_stale(bench: Bench) -> None:
    bench.satisfy()

    def wrong_digest(payload: dict) -> None:
        for item in payload["inputs"]:
            if item["role"] == "observations":
                item["digest"] = "sha256:" + "1" * 64

    bench.forge(AUDIT, CHECK, wrong_digest)
    assert_refused(bench, "audit.stale", requirement=CHECK)


def test_redigested_receipt_without_matching_inputs_is_invalid(bench: Bench) -> None:
    bench.satisfy()

    def drop_input(payload: dict) -> None:
        payload["inputs"] = [item for item in payload["inputs"] if item["role"] != "observations"]

    bench.forge(AUDIT, CHECK, drop_input)
    finding = assert_refused(bench, "audit.invalid", requirement=CHECK)
    assert "declares" in finding.message


def test_receipt_written_from_scratch_is_refused(bench: Bench) -> None:
    policy = bench.policy
    fake = Receipt(
        kind="audit.check", subject="data:summary@sha256:" + "2" * 64,
        actor=Actor("tool", "spread-within", "1"), evidence="recorded", status="pass",
        inputs=(Binding("target", "data:summary", "sha256:" + "2" * 64),
                Binding("observations", "data:observations", "sha256:" + "3" * 64)),
        parameters={"obligation": AUDIT, "requirement": CHECK, "requirement_kind": "check",
                    "policy_id": policy.id, "policy_version": policy.version, "policy_digest": policy.digest,
                    "check": "spread-within", "parameters_digest": digest_json({"column": "value", "limit": 5}),
                    "result": {"metrics": {}, "diagnostics": []}},
    )
    bench.store.write(fake)
    assert_refused(bench, "audit.wrong_version", requirement=CHECK)


def test_receipt_moved_to_another_slot_is_invalid(bench: Bench) -> None:
    bench.satisfy()
    bench.forge(AUDIT, COVERAGE, lambda payload: None, into=CHECK)
    finding = assert_refused(bench, "audit.invalid", requirement=CHECK)
    assert "claims obligation" in finding.message


def test_two_receipts_for_one_requirement_are_invalid(bench: Bench) -> None:
    bench.satisfy()
    stored = list(bench.store.load(bench.policy))
    duplicate = next(item for item in stored if item.requirement == CHECK)
    receipts = stored + [StoredReceipt(duplicate.obligation, duplicate.requirement, duplicate.receipt, path="copy.json")]
    state = evaluate(bench.policy, bench.resolver(), receipts, registry=bench.registry)
    assert next(item for item in state.requirements() if item.index == CHECK and item.obligation == AUDIT).status == "invalid"


def test_data_change_after_passing_receipts_makes_them_stale(bench: Bench) -> None:
    bench.satisfy()
    bench.write("data/observations.csv", OBSERVATIONS.replace("c1,1.0", "c1,1.5"))
    state = bench.state()
    assert [item.status for item in state.requirements() if item.obligation == AUDIT] == ["stale"] * 4
    finding = assert_refused(bench, "audit.stale", requirement=CHECK)
    assert "observations data:observations" in finding.message


def test_changed_file_key_makes_consumer_receipt_stale(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    config = {**ARTIFACTS, "data:observations": {"path": "data/observations.csv", "key": "case"}}
    monkeypatch.setattr(Bench, "resolver", lambda self: FileEvidenceResolver(self.root, config))
    registry = CheckRegistry()
    registry.register(
        "selected-values", lambda inputs, _: CheckResult(inputs["values"].values() == ["c1", "c2", "c3"]), version="1",
    )
    bench.policy_doc["obligations"][0]["requires"] = [
        {"check": {"kind": "selected-values", "inputs": {"values": "data:observations"}}},
    ]
    bench.run(registry=registry)
    assert bench.gate("strict", registry=registry).status == "pass"

    config["data:observations"]["key"] = "value"
    assert_refused(bench, "audit.stale", requirement=0, registry=registry)
    assert bench.run(registry=registry)[0].outcome == "fail"


@pytest.mark.parametrize("format", ["json", "csv"])
def test_validator_mutation_does_not_change_later_check_inputs(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, format: str,
) -> None:
    path = f"data/measurements.{format}"
    bench.write(path, '[{"value": {"mean": 2}}]' if format == "json" else "value\n2\n")
    config = {**ARTIFACTS, "data:measurements": {"path": path}}
    monkeypatch.setattr(Bench, "resolver", lambda self: FileEvidenceResolver(self.root, config))

    def change(inputs, _):
        row = inputs["source"].records()[0]
        if format == "json":
            row["value"]["mean"] = 0
        else:
            row["value"] = "0"
        return CheckResult(True)

    def below_one(inputs, _):
        row = inputs["source"].records()[0]
        value = row["value"]["mean"] if format == "json" else int(row["value"])
        return CheckResult(value < 1)

    registry = CheckRegistry()
    registry.register("local-conversion", change, version="1")
    registry.register("below-one", below_one, version="1")
    bench.policy_doc["obligations"][0]["requires"] = [
        {"check": {"kind": kind, "inputs": {"source": "data:measurements"}}}
        for kind in ("local-conversion", "below-one")
    ]
    assert [outcome.outcome for outcome in bench.run(registry=registry) if outcome.obligation == AUDIT] == ["pass", "fail"]
    assert_refused(bench, "audit.failed", requirement=1, registry=registry)


@pytest.mark.parametrize("missing", ["target", "input"])
def test_review_cannot_bind_a_missing_selection(bench: Bench, missing: str) -> None:
    obligation = bench.policy_doc["obligations"][0]
    if missing == "target":
        obligation["target"] = "data:summary#/missing"
    else:
        obligation["requires"][REVIEW]["review"]["inputs"] = ["data:summary#/missing"]
    with pytest.raises(EvidenceError, match="field that does not exist"):
        bench.review()
    assert_refused(bench, "audit.unavailable", requirement=REVIEW)


def test_nonempty_values_cannot_count_an_absent_mapped_field(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.write("data/measurements.json", '[{"value": 1}]')
    config = {**ARTIFACTS, "data:measurements": {"path": "data/measurements.json", "key": "case"}}
    monkeypatch.setattr(Bench, "resolver", lambda self: FileEvidenceResolver(self.root, config))
    bench.policy_doc["obligations"][0]["requires"] = [
        {"check": {"kind": "non-empty", "inputs": {"cases": "data:measurements"}, "parameters": {"select": "values"}}},
    ]
    assert bench.run()[0].outcome == "unavailable"
    assert_refused(bench, "audit.missing", requirement=0)


def test_population_change_after_passing_receipts_makes_coverage_stale(bench: Bench) -> None:
    bench.satisfy()
    bench.write("data/population.json", json.dumps({"cases": ["c1", "c2", "c3", "c4", "c5"]}))
    assert bench.status(COVERAGE) == "stale"
    assert bench.status(CHECK) == "satisfied"  # the check does not bind the population


def test_policy_change_after_passing_receipts_makes_them_stale(bench: Bench) -> None:
    bench.satisfy()
    bench.policy_doc["obligations"][0]["requires"][COVERAGE]["coverage"]["min_count"] = 3
    state = bench.state()
    assert {item.status for item in state.requirements()} == {"stale"}
    finding = assert_refused(bench, "audit.stale", requirement=COVERAGE)
    assert "policy" in finding.message


def test_validator_version_change_makes_its_receipts_stale(bench: Bench) -> None:
    bench.satisfy()
    newer = bench.make_registry("2")
    assert bench.status(CHECK, registry=newer) == "stale"
    assert bench.status(COVERAGE, registry=newer) == "satisfied"
    finding = assert_refused(bench, "audit.stale", requirement=CHECK, registry=newer)
    assert "version" in finding.message


def test_unregistered_validator_is_unavailable_never_satisfied(bench: Bench) -> None:
    bench.satisfy()
    finding = assert_refused(bench, "audit.unavailable", requirement=CHECK, registry=CheckRegistry())
    assert "spread-within" in finding.message and "register" in finding.details["action"]


def test_forged_consistent_consumer_receipt_is_outside_what_the_gate_detects(bench: Bench) -> None:
    # Documented trust-model limit: a consumer validator's pass is accepted on its bindings.
    bench.write("data/observations.csv", "case,value\nc1,1.0\nc2,2.0\nc3,30.0\n")
    bench.run()
    bench.review()
    bench.forge(AUDIT, CHECK, lambda payload: payload.update(status="pass"))
    assert bench.status(CHECK) == "satisfied"


def test_population_mapped_to_the_observation_bytes_fails_coverage(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    artifacts = {**ARTIFACTS, "data:population": {"path": "data/observations.csv", "key": "case"}}
    monkeypatch.setattr(Bench, "resolver", lambda self: FileEvidenceResolver(self.root, artifacts))
    bench.policy_doc["obligations"][0]["requires"][COVERAGE]["coverage"]["population"] = {"ref": "data:population#case"}
    bench.run()
    finding = assert_refused(bench, "audit.failed", requirement=COVERAGE)
    assert any("same bytes" in line for line in finding.details["findings"])


def test_independent_arrays_in_one_artifact_are_compared(bench: Bench) -> None:
    coverage = bench.policy_doc["obligations"][0]["requires"][COVERAGE]["coverage"]
    coverage["population"] = {"ref": "data:population#/cases"}
    coverage.update(observations={"ref": "data:population#/records", "key": "case"})
    document = {"cases": ["c1", "c2", "c3", "c4"], "records": [{"case": case} for case in ("c1", "c2", "c3")]}
    bench.write("data/population.json", json.dumps(document))
    bench.run()
    assert bench.status(COVERAGE) == "satisfied"

    document["records"].pop()
    bench.write("data/population.json", json.dumps(document))
    bench.run()
    finding = assert_refused(bench, "audit.failed", requirement=COVERAGE)
    assert any('"c3"' in line and "no observation" in line for line in finding.details["findings"])


def test_reused_gate_reads_changed_evidence_again(bench: Bench) -> None:
    bench.satisfy()
    gate = AuditGate(bench.policy, bench.resolver(), bench.store, registry=bench.registry)
    assert gate.validate().status == "pass"
    bench.write("data/observations.csv", OBSERVATIONS.replace("c2,2.0", "c2,2.5"))
    report = gate.validate()
    assert report.status == "fail" and any(item.code == "audit.stale" for item in report.diagnostics)


def test_reused_gate_reloads_the_file_backing_its_artifact_map(bench: Bench) -> None:
    registry = CheckRegistry()
    registry.register(
        "select-color", lambda inputs, _: CheckResult(inputs["values"].values() == ["amber"]), version="1",
    )
    bench.policy_doc["obligations"][0]["requires"] = [
        {"check": {"kind": "select-color", "inputs": {"values": "data:colors"}}},
    ]
    bench.write("data/colors.csv", "primary,alternate\namber,blue\n")
    map_file = bench.root / "artifacts.json"

    def write_map(key: str) -> None:
        artifacts = {**ARTIFACTS, "data:colors": {"path": "data/colors.csv", "key": key}}
        bench.write("artifacts.json", json.dumps({"schema": "docforge.audit.artifacts.v1", "artifacts": artifacts}))

    write_map("primary")
    resolver = FileEvidenceResolver.from_file(bench.root, map_file)
    run_checks(bench.policy, resolver, store=bench.store, registry=registry)
    gate = AuditGate(bench.policy, resolver, bench.store, registry=registry)
    draft = AuditGate(bench.policy, resolver, bench.store, registry=registry, mode="draft")
    assert gate.validate().status == "pass"

    write_map("alternate")
    assert [item.code for item in gate.validate().diagnostics] == ["audit.stale"]
    assert draft.validate().status == "warn"

    bench.write("artifacts.json", "{")
    assert all(item.code == "audit.unavailable" for item in gate.validate().diagnostics)
    assert gate.validate().status == "fail"
    assert draft.validate().status == "warn"

    write_map("primary")
    assert gate.validate().status == "pass"


def test_exception_with_malformed_scope_or_tool_actor_is_invalid(bench: Bench) -> None:
    _break_coverage(bench)
    _exception(bench)
    bench.forge(AUDIT, None, lambda payload: payload["parameters"]["scope"].update(versions=["latest"]))
    assert_refused(bench, "audit.exception_invalid")
    _exception(bench)
    bench.forge(AUDIT, None, lambda payload: payload.update(actor={"type": "tool", "id": "lead", "version": ""}))
    finding = assert_refused(bench, "audit.exception_invalid")
    assert "tool actor" in finding.message


def test_more_plots_do_not_satisfy_a_check(bench: Bench) -> None:
    bench.write("figures/extra-plot.json", json.dumps({"points": []}))
    bench.produce_view()
    bench.review()
    assert bench.status(CHECK) == "missing"
    assert_refused(bench, "audit.missing", requirement=CHECK)
    # Putting a view receipt into the check's slot does not help either.
    bench.forge(AUDIT, VIEW, lambda payload: None, into=CHECK)
    finding = assert_refused(bench, "audit.invalid", requirement=CHECK)
    assert "audit.view receipt" in finding.message


def test_style_only_change_leaves_receipts_valid(bench: Bench) -> None:
    bench.satisfy()
    bench.write("figures/style.json", json.dumps({"color": "teal", "font": 9}))
    assert {item.status for item in bench.state().requirements()} == {"satisfied"}
    assert bench.gate("strict").status == "pass"


def test_rejecting_review_fails_and_unlisted_reviewer_is_invalid(bench: Bench) -> None:
    bench.run()
    bench.review(decision="reject")
    assert_refused(bench, "audit.failed", requirement=REVIEW)
    with pytest.raises(ValueError, match="may not review"):
        bench.review(reviewer=Actor("human", "lead"), role="reviewer")

    def impersonate(payload: dict) -> None:
        payload["actor"] = {"type": "human", "id": "lead", "version": ""}
        payload["status"] = "pass"

    bench.forge(AUDIT, REVIEW, impersonate)
    finding = assert_refused(bench, "audit.invalid", requirement=REVIEW)
    assert "human:lead" in finding.message


def test_review_decision_must_agree_with_its_status(bench: Bench) -> None:
    bench.satisfy()
    bench.forge(AUDIT, REVIEW, lambda payload: payload["parameters"].update(decision="reject"))
    finding = assert_refused(bench, "audit.invalid", requirement=REVIEW)
    assert "decision that disagrees" in finding.message


# -- exceptions ---------------------------------------------------------------------------------------


def _break_coverage(bench: Bench) -> None:
    bench.write("data/exclusions.csv", "case,reason\n")
    bench.run()
    bench.review()


def _exception(bench: Bench, **kwargs: Any) -> None:
    kwargs.setdefault("approver", Actor("human", "lead"))
    kwargs.setdefault("role", "approver")
    kwargs.setdefault("reason", "case c4 is reported separately")
    bench.store.write(record_exception(bench.policy, AUDIT, bench.resolver(), **kwargs))


def test_authorized_scoped_exception_waives_the_obligation(bench: Bench) -> None:
    _break_coverage(bench)
    _exception(bench)
    state = bench.state()
    coverage = next(item for item in state.requirements() if item.index == COVERAGE and item.obligation == AUDIT)
    assert coverage.status == "waived" and coverage.underlying == "failed"
    report = bench.gate("strict")
    assert report.status == "pass"
    assert any(item.code == "audit.waived" and item.severity == "info" for item in report.diagnostics)


def test_exception_from_role_not_permitted_is_invalid(bench: Bench) -> None:
    _break_coverage(bench)
    with pytest.raises(ValueError, match="may not waive"):
        _exception(bench, approver=Actor("human", "rev-a"), role="reviewer")
    # Forge one anyway: valid structure, but the approver holds only the reviewer role.
    _exception(bench)

    def as_reviewer(payload: dict) -> None:
        payload["actor"] = {"type": "human", "id": "rev-a", "version": ""}
        payload["parameters"]["role"] = "reviewer"

    bench.forge(AUDIT, None, as_reviewer)
    finding = assert_refused(bench, "audit.exception_invalid")
    assert "not authorized" in finding.message
    assert_refused(bench, "audit.failed", requirement=COVERAGE)


def test_exception_claiming_a_role_its_actor_does_not_hold_is_invalid(bench: Bench) -> None:
    _break_coverage(bench)
    _exception(bench)
    bench.forge(AUDIT, None, lambda payload: payload.update(actor={"type": "human", "id": "rev-a", "version": ""}))
    finding = assert_refused(bench, "audit.exception_invalid")
    assert "does not list human:rev-a" in finding.message


def test_exception_scoped_to_an_older_version_does_not_cover_the_new_one(bench: Bench) -> None:
    _break_coverage(bench)
    _exception(bench)
    bench.write("data/summary.json", json.dumps({"mean": 2.25}))
    finding = assert_refused(bench, "audit.exception_wrong_version")
    assert "covers target version" in finding.message


def test_expired_exception_is_stale(bench: Bench) -> None:
    _break_coverage(bench)
    _exception(bench, expires="2020-01-31")
    finding = assert_refused(bench, "audit.exception_stale")
    assert "expired" in finding.message


def test_exception_after_policy_change_or_when_not_permitted(bench: Bench) -> None:
    _break_coverage(bench)
    _exception(bench)
    bench.policy_doc["obligations"][0]["exceptions"] = {"allowed": False}
    finding = assert_refused(bench, "audit.exception_invalid")
    assert "does not permit exceptions" in finding.message
    with pytest.raises(ValueError, match="does not permit exceptions"):
        _exception(bench)


def test_exception_receipt_in_a_requirement_slot_is_not_a_pass(bench: Bench) -> None:
    _break_coverage(bench)
    _exception(bench)
    bench.forge(AUDIT, None, lambda payload: None, into=CHECK)
    bench.receipt_file(AUDIT, None).unlink()
    assert_refused(bench, "audit.invalid", requirement=CHECK)


def test_exception_bindings_must_match_its_scope(bench: Bench) -> None:
    _break_coverage(bench)
    _exception(bench)
    bench.forge(AUDIT, None, lambda payload: payload.update(inputs=[]))
    finding = assert_refused(bench, "audit.exception_invalid")
    assert "versions named in its scope" in finding.message


# -- severity, scope, plan, pipeline, CLI ------------------------------------------------------------------


def test_advisory_obligation_only_warns_in_strict_mode(bench: Bench) -> None:
    bench.satisfy()
    bench.receipt_file(KEYS, 0).unlink()
    report = bench.gate("strict")
    assert report.status == "warn"
    assert [(item.severity, item.code) for item in report.diagnostics] == [("warning", "audit.missing")]


def test_report_and_plan_reject_a_state_from_another_policy(bench: Bench) -> None:
    bench.satisfy()
    state = bench.state()
    bench.policy_doc["obligations"][0]["requires"].append({"review": {"roles": ["reviewer"]}})
    for report in (gate_report, plan):
        with pytest.raises(ValueError, match="another version of policy"):
            report(bench.policy, state)


def test_scope_limits_the_gate_and_unknown_scope_is_an_error(bench: Bench) -> None:
    bench.run(only=[KEYS])
    assert AuditGate(bench.policy, bench.resolver(), bench.store, scope="obligation:summary-keys").validate().status == "pass"
    with pytest.raises(ValueError, match="no obligation"):
        AuditGate(bench.policy, bench.resolver(), bench.store, scope="figure:per-case")


def test_plan_lists_unmet_requirements_with_cases_and_actions(bench: Bench) -> None:
    bench.write("data/exclusions.csv", "case,reason\n")
    bench.run()
    result = plan(bench.policy, bench.state())
    tasks = {(task.obligation, task.requirement): task for task in result.tasks}
    assert set(tasks) == {(AUDIT, COVERAGE), (AUDIT, VIEW), (AUDIT, REVIEW)}
    coverage = tasks[(AUDIT, COVERAGE)]
    assert coverage.status == "failed" and any('"c4"' in line for line in coverage.findings)
    assert "data:observations" in coverage.resources and "observation" in coverage.action
    assert tasks[(AUDIT, REVIEW)].status == "missing" and "reviewer" in tasks[(AUDIT, REVIEW)].action
    assert "record_view" in tasks[(AUDIT, VIEW)].action
    text = result.to_text()
    assert "summary-audit #0 coverage" in text and '"c4"' in text


def _pipeline(bench: Bench, gate: AuditGate, tmp_path: Path):
    registry = Registry()
    registry.register_gate("audit", gate)
    spec = {"schema": "docforge.pipeline.v1", "gates": [{"id": "audit", "kind": "audit"}]}
    return PipelineRunner(registry).run(spec, bench.root, output_dir=tmp_path / "out", publish=False)


def test_audit_gate_runs_in_a_pipeline(bench: Bench, tmp_path: Path) -> None:
    bench.run()  # the review is missing

    def resolver(context):
        return FileEvidenceResolver(context.source_root, ARTIFACTS)

    def store(context):
        return ReceiptStore(context.source_root)

    strict = _pipeline(bench, AuditGate(bench.policy, resolver, store, registry=bench.registry), tmp_path)
    assert not strict.success
    assert any(item.code == "audit.missing" and item.severity == "error" for item in strict.diagnostics)
    draft = _pipeline(bench, AuditGate(bench.policy, resolver, store, mode="draft", registry=bench.registry), tmp_path)
    assert draft.success
    assert any(item.code == "audit.missing" and item.severity == "warning" for item in draft.diagnostics)


def _cli(bench: Bench, *arguments: str) -> list[str]:
    artifacts = bench.root.parent / "artifacts.json"
    artifacts.write_text(json.dumps({"schema": "docforge.audit.artifacts.v1", "artifacts": ARTIFACTS}), encoding="utf-8")
    policy = bench.root.parent / "policy.json"
    policy.write_text(json.dumps(bench.policy_doc), encoding="utf-8")
    return [arguments[0], "--policy", str(policy), "--workspace", str(bench.root), "--artifacts", str(artifacts), *arguments[1:]]


def test_cli_run_gate_plan_status(bench: Bench, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["obligations", *_cli(bench, "run")]) == 1  # the consumer check is unavailable from the CLI
    out = capsys.readouterr().out
    assert "unavailable" in out and "spread-within" in out
    assert main(["obligations", *_cli(bench, "gate")]) == 1
    out = capsys.readouterr().out
    assert "audit gate (strict): fail" in out and "audit.unavailable" in out
    assert main(["obligations", *_cli(bench, "gate", "--draft")]) == 0
    assert "audit gate (draft): warn" in capsys.readouterr().out
    assert main(["obligations", *_cli(bench, "plan", "--json")]) == 0
    tasks = json.loads(capsys.readouterr().out)["tasks"]
    assert {(task["obligation"], task["requirement"]) for task in tasks} == {(AUDIT, CHECK), (AUDIT, VIEW), (AUDIT, REVIEW)}
    assert main(["obligations", *_cli(bench, "status", "--scope", "obligation:summary-keys")]) == 0
    assert capsys.readouterr().out.startswith("satisfied")
    assert main(["obligations", *_cli(bench, "gate", "--scope", "obligation:summary-keys", "--json")]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pass"


def test_cli_reports_bad_policy_as_error(bench: Bench, capsys: pytest.CaptureFixture[str]) -> None:
    bench.policy_doc["obligations"][0]["requires"].append({"plot": {}})
    assert main(["obligations", *_cli(bench, "gate")]) == 2
    assert "unknown requirement kind 'plot'" in capsys.readouterr().err
