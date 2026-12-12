"""The examples in docs/audit-obligations.md run as written."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from docforge.cli import main


DOC = Path(__file__).resolve().parents[1] / "docs" / "audit-obligations.md"


def _blocks(language: str) -> list[str]:
    return re.findall(rf"^```{language}\n(.*?)^```", DOC.read_text(encoding="utf-8"), flags=re.M | re.S)


def test_documented_example_gate_snippet_and_cli_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    python = _blocks("python")
    example = next(block for block in python if 'workspace = Path("audit-example")' in block)
    gate = next(block for block in python if "register_gate" in block)
    monkeypatch.chdir(tmp_path)
    namespace: dict = {"__name__": "docs_example"}
    exec(compile(example, str(DOC), "exec"), namespace)  # noqa: S102 - the package's own documentation
    exec(compile(gate, str(DOC), "exec"), namespace)  # noqa: S102
    assert "audit" in namespace["registry"].gates
    capsys.readouterr()

    commands = [line for block in _blocks("sh") for line in block.splitlines() if line.startswith("docforge obligations ") and "# exit" in line]
    assert len(commands) == 3
    for line in commands:
        command, _hash, expected = line.partition("# exit")
        assert main(shlex.split(command)[1:]) == int(expected), line


def test_documented_validator_registration_runs(tmp_path: Path) -> None:
    snippet = next(block for block in _blocks("python") if "register_check(" in block)
    environment = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    # A separate process, so the registration does not stay in this process's registry.
    completed = subprocess.run(
        [sys.executable, "-c", snippet + "\nfrom docforge.obligations import get_check\nassert get_check('spread-within').version == '1'\n"],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
