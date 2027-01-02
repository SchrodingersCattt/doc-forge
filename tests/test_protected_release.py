"""Only a release with current, independent, verified approvals replaces the published one."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from _protected import keygen, needs_ssh_keygen

from docforge.cli import main
from docforge.compile import BuildRequest, compile_targets, load_spec, plan_build, run_plan
from docforge.contracts import digest_file
from docforge.data import candidate_lock, read_registry, recorded_run, write_lock
from docforge.obligations import run_checks
from docforge.pipeline.runner import PipelinePreflightError, PipelineRunner
from docforge.protected import (
    ReleaseGuard, ReleasePolicy, add_user, approve_release, authenticate, init_access, load_release_policy, request_release,
)
from docforge.protected import signing
from docforge.workspace import load_workspace_audit

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA"


def _spec(root: Path, **policy) -> None:
    (root / "docforge.pipeline.json").write_text(json.dumps({
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["docx"]}],
        "policy": policy,
    }))


@pytest.fixture
def case(tmp_path: Path):
    root, trusted = tmp_path / "project", tmp_path / "trusted"
    root.mkdir()
    trusted.mkdir()
    (root / "main.md").write_text("# Title\n\nFirst text.\n")
    _spec(root)
    keys = {name: keygen(tmp_path, name) for name in ("author", "lead", "second", "stranger")}
    policy = {
        "schema": "docforge.release.policy.v1", "id": "release-policy", "threshold": 2,
        "authors": ["author"], "approvers": ["author", "lead", "second"],
        "identities": {name: [keys[name][1]] for name in ("author", "lead", "second")},
    }

    def pin(**changes) -> tuple[Path, str]:
        path = trusted / "policy.json"
        path.write_text(json.dumps({**policy, **changes}))
        return path, digest_file(path)

    def plan():
        return plan_build(load_spec(root), BuildRequest(), workspace=root)

    def publish(pinned, **options):
        return run_plan(plan(), root, release_guard=ReleaseGuard(*pinned, tmp_path / "records", **options))

    def sign_off(pinned, *approvers, author="author"):
        loaded = load_release_policy(*pinned)
        request = request_release(plan(), root, loaded, author, keys[author][0], tmp_path / "records")
        return [approve_release(plan(), root, loaded, request, name, keys[name][0], tmp_path / "records") for name in approvers]

    return SimpleNamespace(root=root, tmp=tmp_path, records=tmp_path / "records", keys=keys, pin=pin, plan=plan,
                           publish=publish, sign_off=sign_off)


def _codes(result) -> set[str]:
    return {item.code for item in result.pipeline.diagnostics}


def _published(root: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in (root / "dist").iterdir()}


@needs_ssh_keygen
def test_release_needs_the_threshold_of_distinct_approvers_and_keeps_the_last_good_one(case) -> None:
    pinned = case.pin()
    first = case.sign_off(pinned, "lead")
    refused = case.publish(pinned)
    assert not refused.success and "release.unauthorized" in _codes(refused) and not (case.root / "dist").exists()
    copy = first[0].with_name(first[0].name.replace("approval-", "approval-copy-"))
    copy.write_bytes(first[0].read_bytes())
    assert not case.publish(pinned).success  # one approver counted twice is still one
    case.sign_off(pinned, "lead", "second")
    accepted = case.publish(pinned)
    assert accepted.success and "release.authorized" in _codes(accepted)
    good = _published(case.root)

    (case.root / "main.md").write_text("# Title\n\nUnapproved text.\n")
    stale = case.publish(pinned)
    assert not stale.success and {"release.unauthorized", "release.request_stale", "release.approval_stale"} <= _codes(stale)
    assert _published(case.root) == good
    (case.root / "main.md").write_text("# Title\n\nFirst text.\n")
    assert case.publish(pinned).success  # the same snapshot again


@needs_ssh_keygen
def test_changing_the_policy_makes_every_approval_stale(case) -> None:
    pinned = case.pin()
    case.sign_off(pinned, "lead", "second")
    assert case.publish(pinned).success
    changed = case.pin(threshold=1)
    assert "release.policy" in _codes(case.publish((pinned[0], pinned[1])))  # old pin, edited file
    assert {"release.unauthorized", "release.request_stale"} <= _codes(case.publish(changed))


@needs_ssh_keygen
def test_author_cannot_approve_their_own_release(case) -> None:
    pinned = case.pin(threshold=1)
    with pytest.raises(ValueError, match="own release"):
        case.sign_off(pinned, "author")
    # The same approval written without the helper's check is refused by the gate.
    request = next(case.records.glob("request-*.json"))
    statement = json.loads(request.read_text())["statement"]
    from docforge.contracts import digest_json
    from docforge.protected import release

    approval = {"schema": release.APPROVAL_SCHEMA, "approver": "author", "request": digest_json(statement),
                "policy": pinned[1], "snapshot": statement["snapshot"], "signed_at": statement["signed_at"]}
    release._write_signed(case.records, "approval-self.json", approval, case.keys["author"][0], release.APPROVAL_NAMESPACE)
    result = case.publish(pinned)
    assert not result.success and "release.approval_self" in _codes(result)


@needs_ssh_keygen
@pytest.mark.parametrize("attack", ["edited", "wrong-key", "replayed-signature", "garbage"])
def test_forged_approvals_do_not_count(case, attack: str) -> None:
    from docforge.protected import release

    pinned = case.pin(threshold=1)
    path, = case.sign_off(pinned, "lead")
    record = json.loads(path.read_text())
    if attack == "edited":
        record["statement"]["approver"] = "second"
    elif attack == "wrong-key":
        release._write_signed(case.records, path.name, record["statement"], case.keys["stranger"][0], release.APPROVAL_NAMESPACE)
        record = json.loads(path.read_text())
    elif attack == "replayed-signature":  # a signature for another purpose
        release._write_signed(case.records, path.name, record["statement"], case.keys["lead"][0], release.REQUEST_NAMESPACE)
        record = json.loads(path.read_text())
    path.write_text("{not json" if attack == "garbage" else json.dumps(record))
    result = case.publish(pinned)
    assert not result.success
    assert ("release.record_invalid" if attack == "garbage" else "release.approval_invalid") in _codes(result)


@needs_ssh_keygen
def test_a_declared_policy_blocks_every_ordinary_publication(case, capsys) -> None:
    pinned = case.pin(threshold=1)
    _spec(case.root, protected_release={"policy_digest": pinned[1]})
    plain = compile_targets(case.root, load_spec(case.root), BuildRequest())
    assert not plain.success and "release.unauthorized" in _codes(plain)
    assert compile_targets(case.root, load_spec(case.root), BuildRequest(publish=False)).success  # a draft stays available
    with pytest.raises(PipelinePreflightError, match="authorized release"):
        PipelineRunner().run({"schema": "docforge.pipeline.v1", "policy": {"protected_release": {}}}, case.root)
    case.sign_off(pinned, "lead")
    assert case.publish(pinned).success
    _spec(case.root, protected_release={"policy_digest": "sha256:" + "0" * 64})
    assert "release.policy" in _codes(case.publish(pinned))


@needs_ssh_keygen
def test_copied_files_outside_the_snapshot_are_bound_too(case) -> None:
    (case.root / "extra.txt").write_text("one")
    spec = json.loads((case.root / "docforge.pipeline.json").read_text())
    spec["stages"] = [{"id": "extra", "kind": "copy-artifact", "produces": ["extra"], "parameters": {
        "source": "extra.txt", "artifact_id": "extra", "role": "extra"}}]
    (case.root / "docforge.pipeline.json").write_text(json.dumps(spec))
    pinned = case.pin(threshold=1)
    case.sign_off(pinned, "lead")
    first = case.publish(pinned)
    assert first.success, first.pipeline.report
    (case.root / "extra.txt").write_text("two")
    result = case.publish(pinned)
    assert not result.success and "release.request_stale" in _codes(result)


@needs_ssh_keygen
def test_policy_location_age_audit_pin_and_release_permission(case, monkeypatch) -> None:
    pinned = case.pin(threshold=1, max_age_seconds=3600)
    case.sign_off(pinned, "lead")
    inside = case.root / "policy.json"
    inside.write_bytes(pinned[0].read_bytes())
    assert "release.policy" in _codes(case.publish((inside, pinned[1])))
    inside.unlink()

    access = case.tmp / "access"
    admin = authenticate(access, init_access(access, "boss"))
    reader = authenticate(access, add_user(admin, "reader", [("reader", "*")]))
    releaser = authenticate(access, add_user(admin, "releaser", [("releaser", "release:v1")]))
    assert not case.publish(pinned, principal=reader, release_name="v1").success
    assert not case.publish(pinned, principal=releaser, release_name="v2").success
    assert case.publish(pinned, principal=releaser, release_name="v1").success

    import docforge.protected.release as release

    now = release.time.time()
    with monkeypatch.context() as patch:
        patch.setattr(release.time, "time", lambda: now + 7200)
        assert "release.request_stale" in _codes(case.publish(pinned))
    audited = case.pin(threshold=1, audit_policy="sha256:" + "1" * 64)
    assert "release.audit" in _codes(case.publish(audited))


@needs_ssh_keygen
def test_pinned_audit_policy_must_be_the_one_used_and_pass(case) -> None:
    root = case.root
    with recorded_run(root, id="observe") as run:
        run.write_table("points", "points.csv", [{"case": "a", "x": 1}], key=["case"])
    write_lock(root, candidate_lock(root, read_registry(root)))
    audit = {"schema": "docforge.audit.policy.v1", "id": "study", "version": "1", "obligations": [{
        "id": "points", "target": "data:points",
        "requires": [{"check": {"kind": "non-empty", "inputs": {"points": "data:points"}, "must": "pass"}}]}]}
    (root / "audit.json").write_text(json.dumps(audit))
    (root / "artifacts.json").write_text(json.dumps({"schema": "docforge.audit.artifacts.v1", "artifacts": {
        "data:points": {"path": "points.csv", "key": "case"}}}))
    scientific = {"audit": {"policy": "audit.json", "artifacts": "artifacts.json"}}
    _spec(root, scientific=scientific)
    opened = load_workspace_audit(root)
    pinned = case.pin(threshold=1, audit_policy=opened.policy.digest)
    case.sign_off(pinned, "lead")
    assert "release.audit" in _codes(case.publish(pinned))  # approved, but the audit has no receipt yet
    run_checks(opened.policy, opened.resolver, store=opened.store)
    case.sign_off(pinned, "lead")
    assert case.publish(pinned).success
    good = _published(root)
    audit["obligations"][0]["severity"] = "advisory"  # the workspace weakens its own audit
    (root / "audit.json").write_text(json.dumps(audit))
    case.sign_off(pinned, "lead")
    assert "release.audit" in _codes(case.publish(pinned)) and _published(root) == good


@needs_ssh_keygen
def test_missing_ssh_keygen_is_unavailable_and_never_publishes(case, monkeypatch) -> None:
    pinned = case.pin(threshold=1)
    case.sign_off(pinned, "lead")
    monkeypatch.setattr(signing.shutil, "which", lambda _name: None)
    result = case.publish(pinned)
    assert not result.success and "release.unavailable" in _codes(result) and not (case.root / "dist").exists()


@pytest.mark.parametrize("change, message", [
    ({"identities": {"a": [KEY], "b": [KEY]}}, "both"),
    ({"identities": {"a": [KEY], "b": ["cert-authority " + KEY]}}, "public key"),
    ({"identities": {"a": [KEY], "*": [KEY + "B"]}}, "identity"),
    ({"threshold": 0}, "threshold"), ({"threshold": 2}, "threshold"), ({"threshold": True}, "threshold"),
    ({"approvers": ["b", "b"]}, "repeats"), ({"approvers": ["c"]}, "no key"), ({"extra": 1}, "unknown"),
])
def test_unsafe_policies_are_errors(change, message) -> None:
    policy = {"schema": "docforge.release.policy.v1", "id": "p", "threshold": 1, "authors": ["a"], "approvers": ["b"],
              "identities": {"a": [KEY], "b": [KEY + "B"]}}
    ReleasePolicy.parse(json.dumps(policy).encode())
    with pytest.raises(ValueError, match=message):
        ReleasePolicy.parse(json.dumps({**policy, **change}).encode())


@needs_ssh_keygen
def test_command_line_release(case, capsys) -> None:
    path, digest = case.pin(threshold=1)
    shared = ["--workspace", str(case.root), "--policy", str(path), "--policy-digest", digest, "--store", str(case.records)]
    assert main(["protected", "release", "publish", *shared]) == 1
    capsys.readouterr()
    assert main(["protected", "release", "request", "--identity", "author", "--key", str(case.keys["author"][0]), *shared]) == 0
    request = case.records / json.loads(capsys.readouterr().out)["written"]
    assert main(["protected", "release", "approve", "--identity", "lead", "--key", str(case.keys["lead"][0]),
                 "--request", str(request), *shared]) == 0
    assert main(["protected", "release", "publish", *shared]) == 0
