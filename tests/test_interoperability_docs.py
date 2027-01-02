"""The example in docs/interoperability.md runs as written."""

from __future__ import annotations

import re
from pathlib import Path


def test_documented_example_runs() -> None:
    text = (Path(__file__).parents[1] / "docs/interoperability.md").read_text(encoding="utf-8")
    (code,) = re.findall(r"```python\n(.*?)```", text, re.DOTALL)
    exec(compile(code, "docs/interoperability.md", "exec"), {})
