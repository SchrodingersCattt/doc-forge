"""``docforge claims`` on Markdown and TeX sources."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from docforge.api import read
from docforge.arguments import (
    Anchor,
    ArgumentGraph,
    Claim,
    Evidence,
    Relation,
    RelationAnchor,
    block_anchor_digest,
    record_review,
    write_graph,
)
from docforge.cli import main
from docforge.contracts import Actor, digest_bytes

V1 = digest_bytes(b"version one")
V2 = digest_bytes(b"version two")

MARKDOWN = "# Results\n\nThe signal rises with temperature, therefore the rate is thermally activated.\n"
TEX = r"""\documentclass{article}
\begin{document}
\section{Discussion}
A single barrier explains the trend.\label{par:barrier}
\end{document}
"""


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "main.md").write_text(MARKDOWN, encoding="utf-8")
    (tmp_path / "discussion.tex").write_text(TEX, encoding="utf-8")
    (tmp_path / "versions.json").write_text(json.dumps({"data:series#/rows/3": V1}), encoding="utf-8")
    (tmp_path / "changed.json").write_text(json.dumps({"data:series#/rows/3": V2}), encoding="utf-8")
    digest = block_anchor_digest(read(tmp_path / "main.md").document.blocks[1])
    graph = ArgumentGraph(
        (
            Claim(
                "rise", "The signal rises.", "observation",
                anchors=(Anchor("main", block="b2", quote="signal rises", block_digest=digest),),
                evidence=(Evidence("data:series#/rows/3", "supports"),),
            ),
            Claim(
                "barrier", "One barrier.", "mechanism",
                anchors=(Anchor("discussion", label="par:barrier", quote="single barrier"),),
            ),
        ),
        (
            Relation("r1", "explanation", "barrier", source="rise",
                     anchor=RelationAnchor("main", "therefore", block="b2", quote="signal rises", block_digest=digest)),
        ),
    )
    graph = record_review(graph, "rise", actor=Actor("human", "reviewer-a"), verdict="accepted",
                          evidence_versions={"data:series#/rows/3": V1}, root=tmp_path, relative_path="reviews/rise.json")
    graph = record_review(graph, "barrier", actor=Actor("human", "reviewer-a"), verdict="accepted",
                          evidence_versions={}, root=tmp_path, relative_path="reviews/barrier.json")
    write_graph(graph, tmp_path)
    return tmp_path


def run(capsys, *argv: str) -> tuple[int, str]:
    code = main(["claims", *argv])
    return code, capsys.readouterr().out


SOURCES = ("--source", "main=main.md", "--source", "discussion=discussion.tex")


def test_check_passes_on_markdown_and_tex_sources(workspace: Path, capsys) -> None:
    code, out = run(capsys, "check", "--workspace", str(workspace), *SOURCES, "--versions", "versions.json")
    assert code == 0 and "2 claim(s), 1 relation(s): pass (0 error(s), 0 warning(s))" in out
    code, out = run(capsys, "check", "--workspace", str(workspace), *SOURCES, "--versions", "versions.json",
                    "--strict", "--json")
    payload = json.loads(out)
    assert code == 0 and payload["status"] == "pass" and payload["strict"] is True
    assert [item["claim"] for item in payload["claims"]] == ["rise", "barrier"]
    assert payload["claims"][0]["evidence"][0]["ref"] == "data:series#/rows/3"


def test_check_reports_stale_evidence_and_upstream(workspace: Path, capsys) -> None:
    code, out = run(capsys, "check", "--workspace", str(workspace), *SOURCES, "--versions", "changed.json")
    assert code == 0
    assert "warning argument.evidence.stale: claim rise" in out
    assert "warning argument.upstream.reassess: claim barrier" in out
    assert "warning argument.review.stale: claim barrier" in out
    code, _ = run(capsys, "check", "--workspace", str(workspace), *SOURCES, "--versions", "changed.json", "--strict")
    assert code == 1


def test_check_fails_on_a_deleted_anchor_in_the_tex_source(workspace: Path, capsys) -> None:
    (workspace / "discussion.tex").write_text(TEX.replace(r"\label{par:barrier}", ""), encoding="utf-8")
    code, out = run(capsys, "check", "--workspace", str(workspace), *SOURCES, "--versions", "versions.json")
    assert code == 1 and "error argument.anchor.unresolved: claim barrier: label par:barrier" in out


def test_check_without_sources_or_versions_warns(workspace: Path, capsys) -> None:
    code, out = run(capsys, "check", "--workspace", str(workspace))
    assert code == 0 and "argument.anchor.unchecked" in out and "argument.evidence.unknown" in out


def test_impact_and_list(workspace: Path, capsys) -> None:
    code, out = run(capsys, "impact", "--workspace", str(workspace), "data:series")
    assert code == 0
    assert out.splitlines() == [
        "claim rise: candidate for reassessment",
        "  claim rise cites data:series#/rows/3",
        "claim barrier: candidate for reassessment",
        "  claim rise cites data:series#/rows/3",
        "  claim barrier rests on claim rise (explanation, relation r1)",
    ]
    code, out = run(capsys, "impact", "--workspace", str(workspace), "--json", "figure:other")
    assert code == 0 and json.loads(out)["affected"] == []
    code, out = run(capsys, "list", "--workspace", str(workspace), "--versions", "changed.json")
    assert code == 0 and "claim rise [observation] The signal rises." in out
    assert "  evidence: supports data:series#/rows/3 (stale)" in out
    assert "  rests on claim rise (explanation, relation r1)" in out
    assert "relation r1: rise -[explanation]-> barrier" in out
    code, out = run(capsys, "list", "--workspace", str(workspace), "--json")
    assert code == 0 and json.loads(out)["graph"]["schema"] == "docforge.arguments.v1"


def test_cli_input_errors_exit_2(workspace: Path, capsys) -> None:
    assert main(["claims", "check", "--workspace", str(workspace), "--source", "main"]) == 2
    assert "--source expects ID=PATH" in capsys.readouterr().err
    assert main(["claims", "check", "--workspace", str(workspace), "--source", "main=../main.md"]) == 2
    assert main(["claims", "check", "--workspace", str(workspace), "--graph", "missing.json"]) == 2
    assert main(["claims", "impact", "--workspace", str(workspace), "claim:ghost"]) == 2
    assert "unknown claim id: ghost" in capsys.readouterr().err
