"""Run the examples in docs/arguments.md so the reference cannot drift from the code."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import docforge.arguments as arguments

REFERENCE = Path(__file__).resolve().parents[1] / "docs" / "arguments.md"
PYTHON_BLOCK = re.compile(r"^```python\n(.*?)^```$", re.MULTILINE | re.DOTALL)


def test_reference_examples_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocks = PYTHON_BLOCK.findall(REFERENCE.read_text(encoding="utf-8"))
    assert len(blocks) == 5
    monkeypatch.chdir(tmp_path)
    namespace: dict[str, object] = {"__name__": "arguments_reference_examples"}
    for index, source in enumerate(blocks, start=1):
        exec(compile(source, f"docs/arguments.md block {index}", "exec", dont_inherit=True), namespace)
    assert (tmp_path / "workspace" / "docforge.arguments.json").is_file()


def test_reference_names_the_limits_and_every_diagnostic_code() -> None:
    text = REFERENCE.read_text(encoding="utf-8")
    for phrase in ("No claim extraction", "A connective alone establishes nothing", "No judgment of scientific validity"):
        assert phrase in text
    source = "\n".join(path.read_text(encoding="utf-8") for path in Path(arguments.__file__).parent.glob("*.py"))
    codes = set(re.findall(r"\"(argument\.[a-z]+\.[a-z]+)\"", source))
    codes |= {f"argument.anchor.{state}" for state in ("unresolved", "ambiguous")}
    codes |= {f"argument.connective.{state}" for state in ("unresolved", "ambiguous")}
    codes |= {f"argument.review.{state}" for state in ("missing", "stale", "unknown")}
    assert sorted(code for code in codes if f"`{code}`" not in text) == []
