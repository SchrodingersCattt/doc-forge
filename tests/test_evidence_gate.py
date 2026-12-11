import hashlib
import json
from pathlib import Path

import pytest

from docforge.cli import main
from docforge.gates.evidence import (
    RULE_DOI,
    RULE_NUMBER,
    EvidenceConfig,
    check_evidence,
    load_evidence_config,
    read_sources,
    repair_unattested,
)
from docforge.gates.figures import check_figure_freshness
from docforge.pipeline.models import sha256_file

SOURCE = "Density 0.25 g/cm3, yield 85%, n = 30 samples, p = 0.05, T = 298 K.\nSee 10.1000/synthetic.1.\n"


def tokens(draft: str, source: str = SOURCE, **config: object) -> list[str]:
    return [item.token for item in check_evidence(draft, source, config=EvidenceConfig(**config))]


def test_unattested_number_and_doi_are_replaced(tmp_path: Path) -> None:
    source = tmp_path / "note.md"
    source.write_text("密度为 0.25 g/cm3。\n", encoding="utf-8")
    draft = "密度为 0.25 g/cm3。虚构值为 99.9%。DOI 10.1000/synthetic.2。"
    repaired, findings = repair_unattested(draft, read_sources([source]))
    assert "0.25" in repaired
    assert "99.9" not in repaired
    assert "10.1000/synthetic.2" not in repaired
    assert repaired.count("[未提供]") == 2
    assert [(item.rule, item.token) for item in findings] == [(RULE_NUMBER, "99.9%"), (RULE_DOI, "10.1000/synthetic.2")]


def test_attested_values_and_doi_are_kept() -> None:
    draft = "The density is 0.25 g/cm3 (10.1000/synthetic.1), p = 0.05 and n = 30."
    repaired, findings = repair_unattested(draft, SOURCE)
    assert repaired == draft
    assert findings == []


@pytest.mark.parametrize(
    "draft",
    [
        "## 2.1 Methods",
        "### 3.2.1. Results",
        "![Figure 3](figs/fig_0012.png)",
        "[data](figs/run-1234.csv \"title 5.5\")",
        "[ref]: https://example.org/v1.2/page-123",
        "see https://example.org/v1.2/page?id=12345 and www.example.org/a/456",
        "Use `x = 12.5` inline.",
        "```\nvalue = 123.4\n```\n",
        "~~~python\nrate = 0.125\n~~~\n",
        "Cited [123], [1-3], [1, 4] and [@key2021].",
        "Figure 3, Fig. 3, Table 2, Eq. 4, Section 2.1, Scheme 1, Table 1.5 and Figs. 2.1-2.3.",
        "Published in 2024.",
        "3D printing, the 2nd run and file 0012.png.",
        r"See \cite{ref123} and \ref{tab:2.5}.",
    ],
)
def test_structural_numbers_are_not_flagged(draft: str) -> None:
    repaired, findings = repair_unattested(draft, "nothing numeric here")
    assert findings == []
    assert repaired == draft


def test_years_are_configurable() -> None:
    assert tokens("Published in 2024.", "none") == []
    assert tokens("Published in 2024.", "none", years="check") == ["2024"]
    assert tokens("Published in 2024.", "Since 2024.", years="check") == []
    # A four-digit value with a unit is never treated as a year.
    assert tokens("Heated to 2024 K.", "none") == ["2024 K"]


def test_uncertainty_and_scientific_notation_are_single_tokens() -> None:
    draft = "a = 12.345(6) Å; rates 1.2e-3 Pa, 1.2×10^-3 Pa and 1.2 × 10⁻³ Pa."
    repaired, findings = repair_unattested(draft, "none")
    assert [item.token for item in findings] == ["a = 12.345(6) Å", "1.2e-3 Pa", "1.2×10^-3 Pa", "1.2 × 10⁻³ Pa"]
    assert repaired == "a = [未提供]; rates [未提供], [未提供] and [未提供]."
    assert "](" not in repaired and "]e" not in repaired
    # Equivalent notations attest each other; the uncertainty must match as written.
    assert tokens("1.2×10^-3 Pa and 0.0012 Pa", "1.2e-3 Pa") == []
    assert tokens("a = 12.345(6) Å", "a = 12.345(7) Å") == ["a = 12.345(6) Å"]


def test_comparator_label_and_unit_are_part_of_the_value() -> None:
    assert tokens("p < 0.05", "p = 0.05") == ["p < 0.05"]
    assert tokens("0.25 mg", "0.25 g/cm3") == ["0.25 mg"]
    assert tokens("85 K", "85%") == ["85 K"]
    assert tokens("n = 30", "30 samples in 30 days") == ["n = 30"]
    assert tokens("n = 30", "n=30") == []
    assert tokens("p < 0.05", "p<.05") == []
    # A draft may drop a label or comparator that the source states.
    assert tokens("measured at 298 K", "T = 298 K") == []
    # A bare value is attested by the same value anywhere.
    assert tokens("ratio 0.25", "0.25 g/cm3") == []


def test_harmless_variants_are_normalised() -> None:
    source = "1,234 cells; 0.250 g/cm³; 25 ℃; 5 ml; 85％"
    assert tokens("1234 cells", source) == []
    assert tokens("0.25 g/cm3", source) == []
    assert tokens("25 °C and 25°C", source) == []
    assert tokens("5 mL", source) == []
    assert tokens("85 %", source) == []


def test_config_adds_units_and_reference_labels(tmp_path: Path) -> None:
    config = tmp_path / "gates.json"
    config.write_text(json.dumps({"evidence": {"placeholder": "<missing>", "units": ["cases"], "years": "check", "reference_labels": ["Box"]}}), encoding="utf-8")
    loaded = load_evidence_config(config)
    assert loaded == EvidenceConfig(placeholder="<missing>", units=("cases",), years="check", reference_labels=("Box",))
    assert tokens("30 cases", "30 days") == []
    assert tokens("30 cases", "30 days", **vars(loaded)) == ["30 cases"]
    assert tokens("Box 1.5 shows it", "none") == ["1.5"]
    assert tokens("Box 1.5 shows it", "none", **vars(loaded)) == []
    assert repair_unattested("value 7.5 here", "none", config=loaded)[0] == "value <missing> here"
    config.write_text(json.dumps({"placeholdr": "x"}), encoding="utf-8")
    with pytest.raises(ValueError, match="placeholdr"):
        load_evidence_config(config)
    with pytest.raises(ValueError, match="years"):
        EvidenceConfig(years="sometimes")


def test_placeholder_never_forms_link_syntax() -> None:
    repaired, _ = repair_unattested("x 7.25(y) and 8.5[1] and 9.75: done", "none")
    assert repaired == "x [未提供] (y) and [未提供] [1] and [未提供] : done"


def test_doi_inside_link_is_reported_but_not_rewritten() -> None:
    draft = "[paper](https://doi.org/10.1000/made.up) and `10.1000/in.code`"
    repaired, findings = repair_unattested(draft, "none")
    assert repaired == draft
    assert [(item.rule, item.replaceable) for item in findings] == [(RULE_DOI, False)]


def test_read_sources_rejects_bad_input(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="absent"):
        read_sources([tmp_path / "absent.md"])
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.7 0.25")
    with pytest.raises(ValueError, match="unsupported source file type"):
        read_sources([pdf])
    bad = tmp_path / "bad.txt"
    bad.write_bytes(b"value \xff 0.25")
    with pytest.raises(ValueError, match="bad.txt"):
        read_sources([bad])
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "figure.png").write_bytes(b"\x89PNG")
    with pytest.raises(ValueError, match="no text files"):
        read_sources([pack])
    (pack / "note.md").write_bytes("﻿0.25 g/cm3".encode("utf-8"))
    assert read_sources([pack]) == "0.25 g/cm3"


def test_figure_manifest_detects_a_stale_file(tmp_path: Path) -> None:
    figure = tmp_path / "deliverable.svg"
    figure.write_text("<svg>0.25</svg>", encoding="utf-8")
    manifest = {"files": [{"path": "deliverable.svg", "sha256": sha256_file(figure)}]}
    assert check_figure_freshness(manifest, tmp_path) == []
    upper = {"files": [{"path": "deliverable.svg", "sha256": sha256_file(figure).upper()}]}
    assert check_figure_freshness(upper, tmp_path) == []
    figure.write_text("<svg>changed</svg>", encoding="utf-8")
    assert check_figure_freshness(manifest, tmp_path) == ["stale deliverable.svg"]
    missing = {"files": [{"path": "absent.svg", "sha256": hashlib.sha256(b"").hexdigest()}]}
    assert check_figure_freshness(missing, tmp_path) == ["missing absent.svg"]


def test_figure_manifest_rejects_unsafe_paths_and_missing_digest(tmp_path: Path, directory_link) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.svg").write_text("<svg/>", encoding="utf-8")
    (root / "a.svg").write_text("<svg/>", encoding="utf-8")
    digest = sha256_file(outside / "x.svg")
    entries = [
        {"path": "../outside/x.svg", "sha256": digest},
        {"path": str((outside / "x.svg").resolve()), "sha256": digest},
        {"path": "/etc/x.svg", "sha256": digest},
        {"path": "a.svg"},
        {"path": "a.svg", "sha256": "  "},
    ]
    assert check_figure_freshness({"files": entries}, root) == [
        "path escapes root: ../outside/x.svg",
        f"absolute path not allowed: {(outside / 'x.svg').resolve()}",
        "absolute path not allowed: /etc/x.svg",
        "missing sha256 for a.svg",
        "missing sha256 for a.svg",
    ]
    directory_link(root / "linked", outside)
    assert check_figure_freshness({"files": [{"path": "linked/x.svg", "sha256": digest}]}, root) == ["path escapes root: linked/x.svg"]


def test_cli_evidence_reports_and_exits(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = tmp_path / "source.md"
    source.write_text(SOURCE, encoding="utf-8")
    draft = tmp_path / "draft.md"
    draft.write_text("Density 0.25 g/cm3.\nYield 99.9%.\n", encoding="utf-8")
    assert main(["gate", "evidence", str(draft), "--sources", str(source)]) == 1
    err = capsys.readouterr().err
    assert f"{draft}:2: evidence.unattested-number: value '99.9%'" in err
    assert draft.read_text(encoding="utf-8") == "Density 0.25 g/cm3.\nYield 99.9%.\n"
    clean = tmp_path / "clean.md"
    clean.write_text("Density 0.25 g/cm3 in 2024.\n", encoding="utf-8")
    assert main(["gate", "evidence", str(clean), "--sources", str(source)]) == 0
    assert main(["gate", "evidence", str(clean), "--sources", str(tmp_path / "absent")]) == 2
    assert "source path not found" in capsys.readouterr().err


def test_cli_evidence_repair_writes_output_and_still_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = tmp_path / "source.md"
    source.write_text(SOURCE, encoding="utf-8")
    draft = tmp_path / "draft.md"
    draft.write_bytes(b"Density 0.25 g/cm3.\r\nYield 99.9%.\r\n")
    output = tmp_path / "out" / "draft.md"
    output.parent.mkdir()
    assert main(["gate", "evidence", str(draft), "--sources", str(source), "--repair", "-o", str(output)]) == 1
    assert output.read_bytes() == "Density 0.25 g/cm3.\r\nYield [未提供].\r\n".encode("utf-8")
    assert "evidence.unattested-number" in capsys.readouterr().err
    assert draft.read_bytes() == b"Density 0.25 g/cm3.\r\nYield 99.9%.\r\n"


@pytest.mark.parametrize(
    "extra, message",
    [
        (["--repair"], "--repair requires --output"),
        (["-o", "{out}"], "--output requires --repair"),
        (["--repair", "-o", "{draft}"], "must not be the draft"),
    ],
)
def test_cli_evidence_argument_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: list[str], message: str) -> None:
    source = tmp_path / "source.md"
    source.write_text(SOURCE, encoding="utf-8")
    draft = tmp_path / "draft.md"
    draft.write_text("Yield 99.9%.\n", encoding="utf-8")
    args = [item.format(out=tmp_path / "out.md", draft=draft) for item in extra]
    with pytest.raises(SystemExit) as excinfo:
        main(["gate", "evidence", str(draft), "--sources", str(source), *args])
    assert excinfo.value.code == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / "out.md").exists()


def test_cli_figures_defaults_root_to_manifest_directory(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    figure = bundle / "fig.svg"
    figure.write_text("<svg>1</svg>", encoding="utf-8")
    manifest = bundle / "manifest.json"
    manifest.write_text(json.dumps({"files": [{"path": "fig.svg", "sha256": sha256_file(figure)}]}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["gate", "figures", str(manifest)]) == 0
    figure.write_text("<svg>2</svg>", encoding="utf-8")
    assert main(["gate", "figures", str(manifest)]) == 1
    assert "stale fig.svg" in capsys.readouterr().err
    assert main(["gate", "figures", str(manifest), "--root", str(tmp_path)]) == 1
    assert "missing fig.svg" in capsys.readouterr().err
