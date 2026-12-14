"""Run the examples in docs/contracts.md so the reference cannot drift from the code."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import docforge.contracts as contracts

DOCS = Path(__file__).resolve().parents[1] / "docs"
REFERENCE = DOCS / "contracts.md"
PYTHON_BLOCK = re.compile(r"^```python\n(.*?)^```$", re.MULTILINE | re.DOTALL)


def test_reference_examples_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    text = REFERENCE.read_text(encoding="utf-8")
    blocks = PYTHON_BLOCK.findall(text)
    assert len(blocks) >= 9
    monkeypatch.chdir(tmp_path)  # the receipt example writes under ./workspace
    namespace: dict[str, object] = {"__name__": "contracts_reference_examples"}
    for index, source in enumerate(blocks, start=1):
        # dont_inherit keeps this file's ``annotations`` future out of the examples.
        exec(compile(source, f"docs/contracts.md block {index}", "exec", dont_inherit=True), namespace)
    assert (tmp_path / "workspace" / "receipts" / "result.metric.json").is_file()
    assert capsys.readouterr().out == "figure\n"


def test_reference_mentions_every_public_name() -> None:
    text = REFERENCE.read_text(encoding="utf-8")
    missing = [name for name in contracts.__all__ if name not in text]
    assert missing == []


def test_adr_is_present_and_links_resolve() -> None:
    adr = DOCS / "adr" / "0002-scientific-compiler-contracts.md"
    text = adr.read_text(encoding="utf-8")
    for heading in ("## Status", "## Decision", "## Non-goals", "## Compatibility"):
        assert heading in text
    assert "(../contracts.md)" in text and "(0001-semantic-document-hub.md)" in text
    assert "(adr/0002-scientific-compiler-contracts.md)" in REFERENCE.read_text(encoding="utf-8")
