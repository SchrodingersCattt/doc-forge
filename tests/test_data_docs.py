"""Run the examples in docs/data.md so the reference cannot drift from the code."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import docforge.data as data

REFERENCE = Path(__file__).resolve().parents[1] / "docs" / "data.md"
PYTHON_BLOCK = re.compile(r"^```python\n(.*?)^```$", re.MULTILINE | re.DOTALL)


def test_reference_examples_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocks = PYTHON_BLOCK.findall(REFERENCE.read_text(encoding="utf-8"))
    assert len(blocks) >= 8
    monkeypatch.chdir(tmp_path)
    namespace: dict[str, object] = {"__name__": "data_reference_examples"}
    for index, source in enumerate(blocks, start=1):
        exec(compile(source, f"docs/data.md block {index}", "exec", dont_inherit=True), namespace)
    assert (tmp_path / "workspace" / "docforge.data.lock.json").is_file()
    assert (tmp_path / "workspace" / "usage" / "main.json").is_file()


def test_reference_mentions_the_main_public_names() -> None:
    text = REFERENCE.read_text(encoding="utf-8")
    names = (
        "DataResolver", "ResolvedDatum", "ResolvedTable", "resolve_table", "to_inspection", "candidate_lock",
        "diff_lock", "write_lock", "verify_lock", "recorded_run", "import_artifact", "trace", "impact",
        "UsageRecord", "UsageSet", "read_usage", "write_usage", "docforge.usage.v1", "docforge.datalock.v1",
        "docforge.data.v1", "register_format", "row_selector", "format_quantity", "LOCK_STATES", "VALUE_KINDS",
    )
    assert [name for name in names if name not in text] == []
    for state in data.LOCK_STATES + data.VALUE_KINDS:
        assert f"`{state}`" in text
