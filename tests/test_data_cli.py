"""The ``docforge data`` command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from docforge.cli import main
from docforge.data import UsageRecord, UsageSet, import_artifact, recorded_run, write_usage


@pytest.fixture()
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "raw").mkdir(parents=True)
    (root / "raw" / "samples.csv").write_text("sample,energy\na1,1.25\nb2,2.5\n", encoding="utf-8")
    import_artifact(root, id="raw.samples", path="raw/samples.csv", format="table", key=["sample"], units={"energy": "eV"})
    with recorded_run(root, id="summarize") as run:
        run.input("data:raw.samples")
        run.write_json("result.summary", "derived/summary.json", {"mean": {"value": 1.875, "unit": "eV"}})
    return root


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(["data", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_lock_writes_only_with_accept(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = _run(capsys, "lock", "--workspace", str(ws))
    assert code == 0 and "added    data:raw.samples" in out and "not written" in out
    assert not (ws / "docforge.data.lock.json").exists()
    code, out, _ = _run(capsys, "verify", "--workspace", str(ws))
    assert code == 1 and "unlocked" in out
    code, out, _ = _run(capsys, "lock", "--workspace", str(ws), "--accept", "--json")
    assert code == 0 and json.loads(out)["accepted"] is True
    assert (ws / "docforge.data.lock.json").is_file()
    code, out, _ = _run(capsys, "verify", "--workspace", str(ws), "--json")
    assert code == 0 and json.loads(out)["ok"] is True
    code, out, _ = _run(capsys, "status", "--workspace", str(ws))
    assert code == 0 and out.startswith("current")


def test_stale_data_fails_verify_and_pinned_show(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _run(capsys, "lock", "--workspace", str(ws), "--accept")
    with recorded_run(ws, id="summarize") as run:
        run.input("data:raw.samples")
        run.write_json("result.summary", "derived/summary.json", {"mean": {"value": 1.8751, "unit": "eV"}})
    code, out, _ = _run(capsys, "verify", "--workspace", str(ws))
    assert code == 1 and "stale" in out
    code, out, err = _run(capsys, "show", "data:result.summary#/mean", "--workspace", str(ws))
    assert code == 1 and "error [data.stale]" in err
    code, out, _ = _run(capsys, "show", "data:result.summary#/mean", "--workspace", str(ws), "--draft", "--json")
    record = json.loads(out)
    assert code == 0 and record["state"] == "stale" and record["value"]["value"] == "1.8751"
    assert str(ws) not in out and str(ws).replace("\\", "/") not in out and json.dumps(str(ws))[1:-1] not in out


def test_show_trace_impact(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _run(capsys, "lock", "--workspace", str(ws), "--accept")
    code, out, _ = _run(capsys, "show", "data:raw.samples#row[sample=a1]/energy", "--workspace", str(ws))
    assert code == 0 and "kind      quantity" in out and "evidence  imported" in out
    code, out, _ = _run(capsys, "trace", "data:result.summary", "--workspace", str(ws))
    assert code == 0 and "data:result.summary  present, evidence recorded" in out and "<- input: data:raw.samples@" in out
    write_usage(ws, UsageSet((UsageRecord("occurrence:main/abstract/value-1", ("data:result.summary#/mean",)),)), "usage.json")
    code, out, _ = _run(capsys, "impact", "data:raw.samples", "--workspace", str(ws), "--usage", "usage.json", "--json")
    result = json.loads(out)
    assert code == 0 and result["derived"][0]["id"] == "result.summary"
    assert result["consumers"][0]["consumer"] == "occurrence:main/abstract/value-1"


def test_usage_errors_exit_2(ws: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = _run(capsys, "show", "not a ref", "--workspace", str(ws), "--draft")
    assert code == 2 and "error" in err
    code, _, err = _run(capsys, "status", "--workspace", str(ws), "--registry", "absent.json")
    assert code == 2 and "not found" in err
    with pytest.raises(SystemExit) as caught:
        main(["data", "show"])
    assert caught.value.code == 2
    code, _, err = _run(capsys, "status", "--workspace", str(ws), "--registry", "../docforge.data.json")
    assert code == 2 and "data.path" in err
    code, _, err = _run(capsys, "show", "data:raw.samples#row[sample=a1", "--workspace", str(ws), "--draft")
    assert code == 2 and "data.selector_syntax" in err
