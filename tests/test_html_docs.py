"""Run the examples in docs/html-contract.md and keep its fixed names in step with the code."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import docforge.html as html_package
from docforge.contracts import HANDLE_CLASSES, HTML_SCHEMA, METADATA_ELEMENT_ID
from docforge.html.render import html_capabilities

DOC = Path(__file__).resolve().parents[1] / "docs" / "html-contract.md"
PYTHON_BLOCK = re.compile(r"^```python\n(.*?)^```$", re.MULTILINE | re.DOTALL)


def test_examples_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocks = PYTHON_BLOCK.findall(DOC.read_text(encoding="utf-8"))
    assert len(blocks) == 2
    monkeypatch.chdir(tmp_path)  # the first example writes ./site/main.html
    for index, source in enumerate(blocks, start=1):
        exec(compile(source, f"docs/html-contract.md block {index}", "exec", dont_inherit=True), {"__name__": "html_docs"})
    assert sorted(item.name for item in (tmp_path / "site").iterdir()) == ["main.html", "main.sha256"]


def test_fixed_names_are_documented() -> None:
    text = DOC.read_text(encoding="utf-8")
    for name in (HTML_SCHEMA, METADATA_ELEMENT_ID, html_package.DOCUMENT_ELEMENT_ID, html_package.RESOURCE_ELEMENT_ID,
                 html_package.ATTR_SOURCE, html_package.ATTR_DOCUMENT, html_package.ATTR_KIND, "data-df-ref",
                 "data-df-occurrence", "data-df-state", *HANDLE_CLASSES):
        assert f"`{name}`" in text, name
    for capability in html_capabilities().capabilities:
        assert f"`{capability.name}` | {capability.status}" in text, capability.name
    for name in html_package.__all__:
        if name in {"render_document", "render_resource_page", "render_source", "write_html", "check_html_contract"}:
            assert f"`{name}(" in text, name
