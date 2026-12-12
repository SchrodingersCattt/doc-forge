"""Scientific audit issuance and publication use the same accepted evidence."""

from __future__ import annotations

import json
from pathlib import Path
from runpy import run_path

from docforge.cli import main
from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.contracts import Actor, ResourceRef
from docforge.data import DataResolver, candidate_lock, load_registry, recorded_run, write_lock
from docforge.obligations import AuditGate, FileEvidenceResolver, evaluate, record_review
from docforge.workspace import load_workspace_audit, preview


def _json(root: Path, name: str, payload: object) -> Path:
    path = root / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_review_is_invalidated_when_provenance_changes_with_identical_payload(tmp_path: Path, capsys) -> None:
    root = tmp_path
    config = root / "config"
    config.mkdir()
    ref = ResourceRef.parse("data:summary#/mean")
    independent = ResourceRef.parse("data:independent#/record")
    registry_path, lock_path = "config/registry.json", "config/accepted.json"

    def analyze(offset: float, precision: int) -> str:
        script = root / "reduction.py"
        script.write_text(f"def reduce(precision):\n    return round(2 + {offset}, precision)\n", encoding="utf-8")
        with recorded_run(root, id="reduce", registry=registry_path, code=[script.name], parameters={"precision": precision}) as run:
            reduce = run_path(str(script))["reduce"]
            run.write_json("summary", "summary.json", {"mean": reduce(precision)})
        registry = load_registry(root, registry_path)
        lock = candidate_lock(root, registry)
        write_lock(root, lock, lock_path)
        return DataResolver(root, registry, lock).resolve(ref).version

    first_version = analyze(0.01, 1)
    original_payload = (root / "summary.json").read_bytes()
    (root / "main.md").write_text("# Study\n\nThe mean is {{df mean data:summary#/mean}}.\n", encoding="utf-8")
    _json(root, "independent.json", {"record": "external ledger"})
    artifact_map = _json(root, "config/artifacts.json", {
        "schema": "docforge.audit.artifacts.v1", "artifacts": {
            "data:summary": {"path": "summary.json"}, "data:independent": {"path": "independent.json"},
        },
    })
    _json(root, "config/audit.json", {
        "schema": "docforge.audit.policy.v1", "id": "study", "version": "1", "roles": {"reviewer": ["human:auditor"]},
        "obligations": [
            {"id": "review-summary", "target": str(ref), "requires": [{"review": {"roles": ["reviewer"]}}]},
            {"id": "review-ledger", "target": str(independent), "requires": [
                {"review": {"roles": ["reviewer"], "inputs": [str(ref)]}},
                {"check": {"kind": "non-empty", "inputs": {"summary": str(ref)}, "parameters": {"select": "values"}}},
            ]},
        ],
    })
    spec_file = _json(root, "config/pipeline.json", {
        "schema": "docforge.pipeline.v1", "documents": [
            {"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]},
        ],
        "policy": {"scientific": {
            "registry": registry_path, "lock": lock_path,
            "audit": {"policy": "config/audit.json", "artifacts": "config/artifacts.json", "receipts": "config/receipts"},
            "targets": {"main": {"public_evidence": [str(ref)], "required": ["mean"]}},
        }},
    })
    spec = load_spec(root, spec_file)
    cli = ["--workspace", str(root), "--spec", str(spec_file), "--json"]
    plain = FileEvidenceResolver.from_file(root, artifact_map)
    request = BuildRequest(strict=True)

    def issue_reviews(audit) -> None:
        for obligation in ("review-summary", "review-ledger"):
            receipt = record_review(audit.policy, obligation, 0, audit.resolver, reviewer=Actor("human", "auditor"),
                                    role="reviewer", statement="Reviewed the accepted summary and ledger.")
            audit.store.write(receipt)

    before = load_workspace_audit(root, spec)
    assert before.resolver.digest(independent) == plain.digest(independent)
    assert before.resolver.digest(ref) != plain.digest(ref)
    file_only = record_review(before.policy, "review-summary", 0, plain, reviewer=Actor("human", "auditor"),
                              role="reviewer", statement="Reviewed the mapped output bytes.")
    before.store.write(file_only)
    assert evaluate(before.policy, before.resolver, before.store).requirements()[0].status == "wrong-version"
    issue_reviews(before)
    assert main(["obligations", "run", *cli]) == 0
    assert json.loads(capsys.readouterr().out)[0]["outcome"] == "pass"
    assert main(["obligations", "gate", *cli]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pass"
    gate = AuditGate(before.policy, before.resolver, before.store)
    assert gate.validate().status == "pass"
    published = compile_targets(root, spec, request)
    assert published.success, published.pipeline.report
    prior_release = {path.name: path.read_bytes() for path in (root / "dist").iterdir()}
    prior_receipts = {path.name: path.read_bytes() for path in (config / "receipts").iterdir()}

    second_version = analyze(-0.004, 2)
    assert second_version != first_version
    assert (root / "summary.json").read_bytes() == original_payload
    after = load_workspace_audit(root, spec)
    assert after.resolver.digest(independent) == before.resolver.digest(independent)
    assert after.resolver.digest(ref) != before.resolver.digest(ref)

    audit_state = evaluate(after.policy, after.resolver, after.store)
    assert [finding.status for finding in audit_state.requirements()] == ["wrong-version", "stale", "stale"]
    assert gate.validate().status == "fail"
    assert main(["obligations", "gate", *cli]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "fail"
    blocked = compile_targets(root, spec, request)
    assert not blocked.success
    assert {item.code for item in blocked.pipeline.diagnostics} >= {"audit.wrong_version", "audit.stale"}
    assert {path.name: path.read_bytes() for path in (root / "dist").iterdir()} == prior_release
    assert {path.name: path.read_bytes() for path in (config / "receipts").iterdir()} == prior_receipts
    draft = preview(root, spec, ("main",))
    assert draft.success and any(item.code == "audit.wrong_version" for item in draft.pipeline.diagnostics)

    assert main(["obligations", "run", *cli]) == 0
    assert json.loads(capsys.readouterr().out)[0]["outcome"] == "pass"
    assert not compile_targets(root, spec, request).success
    issue_reviews(after)
    rebuilt = compile_targets(root, spec, request)
    assert rebuilt.success, rebuilt.pipeline.report
    assert second_version in (root / "dist/main.html").read_text(encoding="utf-8")
    assert rebuilt.plan.scientific.audit["counts"] == {"satisfied": 3}
