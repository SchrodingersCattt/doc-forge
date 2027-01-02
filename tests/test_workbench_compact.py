"""Offline bundle contract tests using only synthetic data."""

import json
from pathlib import Path

import pytest
from lxml import html
from PIL import Image

from docforge.html.workbench import compile_workbench
from docforge.figures.interactive import validate_panel
from docforge.provenance.graph import EvidenceGraph


class Fixture(EvidenceGraph):
    def file(self, name):
        self.nodes[name] = {"title": name, "kind": "entity"}
        return name

    def panel(self, panel):
        self.file(panel["ref"])


def test_compact_assets_and_data(tmp_path):
    import re

    class Binder:
        TOKEN = re.compile(r"(?!)")

    for name, text in {
        "source.md": "## Signal\n\n![Figure 1](image.png)\n",
        "meta.md": "# TITLE\n\nReference\n",
        "refs.json": "{}",
    }.items():
        (tmp_path / name).write_text(text, encoding="utf8")
    Image.new("RGB", (54, 30), "white").save(tmp_path / "image.png")
    data = {
        "id": "a",
        "kind": "line",
        "renderer": "echarts",
        "compare": True,
        "source": "image.png",
        "title": "</script>",
        "series": [
            {"name": "t", "resource": "image.png", "field": "y", "samples": [[1, 2, 2]]}
        ],
    }
    out = tmp_path / "out"
    manifest = compile_workbench(
        tmp_path,
        out,
        documents={"main": ["source.md"]},
        metadata="meta.md",
        bibliography="refs.json",
        binder=Binder(),
        evidence=Fixture(),
        figures={"1": [data]},
        compact=True,
    )
    assert "assets/panel-1-0.js" in manifest["files"]
    script = (out / "assets/panel-1-0.js").read_text(encoding="utf8")
    assert "</script>" not in script
    sample = json.loads(json.loads(script.split("JSON.parse(", 1)[1][:-2]))
    assert sample["title"] == "</script>"
    for name in ("main.html", "figures/1.html"):
        page = html.parse(out / name)
        assert page.xpath("//figure/img/@src")[0].startswith("data:image/webp;")
        assert "echarts.min.js" not in str(page.xpath("//script/@src"))
        for ref in page.xpath("//script/@src|//img/@data-full"):
            assert ((out / name).parent / ref).is_file()
        assert "samples" not in page.xpath('//*[@id="wb-data"]/text()')[0]


@pytest.mark.parametrize(
    "bad", [[1, 2, 1], [1, 2, 3, 4], [1, 2, 4, 1, 3, 2], [1, float("inf"), 3]]
)
def test_dense_sample_contract(bad):
    with pytest.raises(ValueError):
        validate_panel(
            dict(
                id="x",
                title="plot",
                resource="file",
                kind="line",
                renderer="echarts",
                compare=True,
                series=[dict(samples=[bad], field="y", resource="file")],
            )
        )


def test_evidence_flow_orders_sources_and_links_only_safe_addresses() -> None:
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to exercise the evidence flow")
    subprocess.run([node, str(Path(__file__).with_name("evidence_flow.cjs"))], check=True)
