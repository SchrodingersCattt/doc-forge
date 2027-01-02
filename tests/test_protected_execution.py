"""Executor guarantees are tested by trying to break them."""

from __future__ import annotations

import os
import socket
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from _protected import keygen, needs_ssh_keygen

from docforge.contracts import read_receipt
from docforge.data import candidate_lock, read_registry, recorded_run, write_lock
from docforge.protected import (
    GUARANTEES, AuthorizationError, BubblewrapExecutor, CIExecutor, StagedExecutor, UnshareExecutor, add_user, authenticate,
    execute, execution_request, import_ci_receipt, init_access, probe, write_ci_bundle,
)

ISOLATING = [BubblewrapExecutor, UnshareExecutor]
COPY = "import pathlib; pathlib.Path('out.txt').write_text(pathlib.Path('in.txt').read_text().upper())"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "in.txt").write_text("words")
    (root / "private.txt").write_text("undeclared")
    return root


def _request(root: Path, code: str, **options):
    return execution_request(root, "job", [sys.executable, "-I", "-c", code], ["in.txt"], ["out.txt"], **options)


def test_staged_executor_records_outputs_and_claims_no_isolation(workspace: Path) -> None:
    result = execute(StagedExecutor(), workspace, _request(workspace, COPY), receipt_path="run.json")
    assert result.status == "pass", result.stderr
    assert (workspace / "out.txt").read_text() == "WORDS"
    receipt = read_receipt(workspace, "run.json")
    assert receipt.parameters["enforced"] == [] and "not isolated: filesystem, network, processes" in receipt.limitations
    assert "upper" not in (workspace / "run.json").read_text()  # the command line is stored as a digest
    with pytest.raises(FileExistsError):
        execute(StagedExecutor(), workspace, _request(workspace, COPY), receipt_path="run.json")


def test_required_isolation_is_unavailable_with_the_staged_executor(workspace: Path) -> None:
    result = execute(StagedExecutor(), workspace, _request(workspace, COPY, require=["network"]), receipt_path="run.json")
    assert (result.status, result.receipt.status, result.receipt.evidence) == ("unavailable", "not_applicable", "unavailable")
    assert not (workspace / "out.txt").exists()


@pytest.mark.parametrize("executor", ISOLATING)
def test_missing_isolation_tool_is_unavailable(workspace: Path, executor, monkeypatch) -> None:
    import docforge.protected.execution as module

    monkeypatch.setattr(module.shutil, "which", lambda *args, **kwargs: None)
    result = execute(executor(), workspace, _request(workspace, COPY, require=GUARANTEES), receipt_path="run.json")
    assert result.status == "unavailable" and not (workspace / "out.txt").exists()


@pytest.mark.parametrize("executor", ISOLATING)
def test_isolating_executor_blocks_undeclared_files_sockets_and_host_processes(workspace: Path, executor) -> None:
    secret = workspace / "private.txt"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        code = f"""
import os, pathlib, socket
def blocked(action):
    try: action()
    except OSError: return 'blocked'
    return 'reached'
pathlib.Path('out.txt').write_text(' '.join([
    blocked(lambda: open({str(secret)!r}).read()),
    blocked(lambda: open({str(workspace / 'planted')!r}, 'w')),
    blocked(lambda: open('/usr/planted', 'w')),
    blocked(lambda: socket.create_connection(('127.0.0.1', {listener.getsockname()[1]}), 5)),
    blocked(lambda: os.kill({os.getpid()}, 0)),
    pathlib.Path('in.txt').read_text(),
]))
"""
        result = execute(executor(), workspace, _request(workspace, code, require=GUARANTEES), receipt_path="run.json")
    if result.status == "unavailable":  # no usable namespaces on this machine: refused, never passed
        assert any(item.status != "supported" for item in result.capabilities.capabilities)
        assert not (workspace / "out.txt").exists()
        return
    assert result.status == "pass", result.stderr
    assert (workspace / "out.txt").read_text() == "blocked blocked blocked blocked blocked words"
    assert result.receipt.parameters["enforced"] == sorted(GUARANTEES) and not (workspace / "planted").exists()


def test_probe_reports_the_staged_executor_as_unrestricted() -> None:
    assert {item.status for item in probe(StagedExecutor()).capabilities} <= {"unsupported", "unavailable"}


@pytest.mark.parametrize("code, reason", [
    ("raise SystemExit(3)", "code 3"),
    ("pass", "missing or not a regular file"),
    ("import time; time.sleep(60)", "time limit"),
])
def test_failed_execution_publishes_nothing(workspace: Path, code: str, reason: str) -> None:
    (workspace / "out.txt").write_text("previous")
    request = _request(workspace, code, timeout=1.5 if "sleep" in code else 60)
    result = execute(StagedExecutor(), workspace, request, receipt_path="run.json", overwrite=True)
    assert result.status == "fail" and reason in result.reason
    assert (workspace / "out.txt").read_text() == "previous"


@pytest.mark.skipif(os.name != "posix", reason="symlinks need privileges on Windows")
def test_a_planted_output_link_does_not_copy_a_host_file(workspace: Path) -> None:
    code = f"import os; os.symlink({str(workspace / 'private.txt')!r}, 'out.txt')"
    result = execute(StagedExecutor(), workspace, _request(workspace, code), receipt_path="run.json")
    assert result.status == "fail" and not (workspace / "out.txt").exists()


def test_changed_input_and_hostile_paths_are_refused(workspace: Path) -> None:
    request = _request(workspace, COPY)
    (workspace / "in.txt").write_text("other")
    assert execute(StagedExecutor(), workspace, request, receipt_path="run.json").status == "fail"
    for outputs in (["../escape"], ["/tmp/escape"], ["in.txt"]):
        with pytest.raises(ValueError):
            execution_request(workspace, "job", ["true"], ["in.txt"], outputs)


def test_caller_environment_is_not_passed_on(workspace: Path, monkeypatch) -> None:
    monkeypatch.setenv("PRIVATE_CREDENTIAL", "value")
    code = "import os, pathlib; pathlib.Path('out.txt').write_text(str('PRIVATE_CREDENTIAL' in os.environ))"
    execute(StagedExecutor(), workspace, _request(workspace, code), receipt_path="run.json")
    assert (workspace / "out.txt").read_text() == "False"


def test_execution_needs_execute_and_protected_data(tmp_path: Path, workspace: Path) -> None:
    with recorded_run(workspace, id="observe") as run:
        run.write_table("points", "points.csv", [{"case": "a", "x": 1}], key=["case"])
    write_lock(workspace, candidate_lock(workspace, read_registry(workspace)))
    admin = authenticate(tmp_path / "access", init_access(tmp_path / "access", "boss"))
    request = execution_request(workspace, "job", [sys.executable, "-c", "open('out.txt','w').close()"], ["points.csv"], ["out.txt"])

    def run_as(name: str, roles: list[tuple[str, str]]):
        user = authenticate(tmp_path / "access", add_user(admin, name, roles))
        return execute(StagedExecutor(), workspace, request, receipt_path="run.json", principal=user)

    with pytest.raises(AuthorizationError, match="execute"):
        run_as("reader", [("reader", "*")])
    with pytest.raises(AuthorizationError, match="protected-data"):
        run_as("operator", [("operator", "*")])
    assert not (workspace / "out.txt").exists()
    assert run_as("both", [("operator", "*"), ("data-steward", "data:points")]).status == "pass"


@needs_ssh_keygen
def test_ci_receipt_is_bound_to_signer_request_inputs_and_outputs(tmp_path: Path, workspace: Path) -> None:
    key, public = keygen(tmp_path, "ci")
    other, _ = keygen(tmp_path, "other")
    request = _request(workspace, COPY)
    produced = execute(StagedExecutor(), workspace, request, receipt_path="ci.json").receipt
    bundle = write_ci_bundle(produced, key, "run-17")
    ci = CIExecutor("hosted-ci", "ci@example.org", (public,), frozenset({"filesystem", "network"}))

    accepted = import_ci_receipt(ci, workspace, request, bundle, receipt_path="imported.json")
    assert accepted.status == "pass" and accepted.receipt.evidence == "imported"
    assert "probed" in accepted.capabilities.get("network").detail

    def outcome(ci=ci, request=request, bundle=bundle) -> str:
        return import_ci_receipt(ci, workspace, request, bundle, receipt_path="no.json").status

    assert outcome(bundle=write_ci_bundle(produced, other, "run-17")) == "fail"
    assert outcome(bundle=bundle.replace(b"run-17", b"run-18")) == "fail"
    assert outcome(request=replace(request, argv=("true",))) == "fail"
    strict = replace(request, require=frozenset(GUARANTEES))
    strict_receipt = replace(produced, parameters={**produced.parameters, "request": strict.digest})
    assert outcome(request=strict, bundle=write_ci_bundle(strict_receipt, key, "run-17")) == "unavailable"
    (workspace / "out.txt").write_text("edited")
    assert outcome() == "fail"
    (workspace / "out.txt").write_text("WORDS")
    (workspace / "in.txt").write_text("newer")
    assert outcome() == "fail"
    assert not (workspace / "no.json").exists()
