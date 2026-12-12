"""The shared receipt envelope: content, digest, validation and storage."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from docforge.contracts import (
    EVIDENCE_LEVELS,
    RECEIPT_SCHEMA,
    Actor,
    Binding,
    Receipt,
    ResourceRef,
    digest_bytes,
    digest_json,
    is_digest,
    read_receipt,
    utc_timestamp,
    write_receipt,
)

RAW = digest_bytes(b"raw observations")
TABLE = digest_bytes(b"derived table")
TOOL = Actor("tool", "example.transform", "1.2.0")


def make_receipt(**changes: object) -> Receipt:
    fields: dict[str, object] = {
        "kind": "data.transform",
        "subject": "data:result.metric",
        "actor": TOOL,
        "evidence": "recorded",
        "status": "pass",
        "inputs": (Binding("source", "data:raw.observations", RAW),),
        "outputs": (Binding("output", f"data:result.metric@{TABLE}", TABLE),),
        "parameters": {"window": 5, "method": "mean", "columns": ["energy", "error"], "source": "data/raw.csv"},
        "policy": "example.policy@3",
        "limitations": ("inputs were read from the working tree, not from an archive",),
    }
    fields.update(changes)
    return Receipt(**fields)  # type: ignore[arg-type]


def test_evidence_levels_are_the_five_the_issue_distinguishes() -> None:
    assert EVIDENCE_LEVELS == ("recorded", "imported", "replayed", "unknown", "unavailable")


def test_receipt_round_trips_through_dict() -> None:
    receipt = make_receipt(created_at="2026-01-31T12:00:00+00:00")
    payload = receipt.to_dict()
    assert payload["schema"] == RECEIPT_SCHEMA
    assert payload["digest"] == receipt.digest and is_digest(receipt.digest)
    assert payload["subject"] == "data:result.metric"
    assert payload["inputs"] == [{"role": "source", "ref": "data:raw.observations", "digest": RAW}]
    assert payload["actor"] == {"type": "tool", "id": "example.transform", "version": "1.2.0"}
    assert payload["created_at"] == "2026-01-31T12:00:00+00:00"
    restored = Receipt.from_dict(json.loads(json.dumps(payload)))
    assert restored == receipt
    assert restored.to_dict() == payload


def test_receipt_accepts_reference_objects_and_stores_text() -> None:
    receipt = make_receipt(
        subject=ResourceRef("data", "result.metric"),
        inputs=[Binding("source", ResourceRef("data", "raw.observations"), RAW)],  # type: ignore[arg-type]
    )
    assert receipt.subject == "data:result.metric"
    assert receipt.inputs[0].ref == "data:raw.observations"
    assert receipt == make_receipt()


def test_digest_ignores_created_at_and_parameter_key_order() -> None:
    base = make_receipt()
    assert make_receipt(created_at="2026-01-31T12:00:00Z").digest == base.digest
    assert make_receipt(created_at="2030-06-01T08:30:00.250+02:00").digest == base.digest
    reordered = make_receipt(parameters={"source": "data/raw.csv", "columns": ["energy", "error"], "method": "mean", "window": 5})
    assert reordered.digest == base.digest
    assert "created_at" not in base.to_dict()


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "data.import"},
        {"subject": "data:other.metric"},
        {"actor": Actor("tool", "example.transform", "1.2.1")},
        {"actor": Actor("agent", "example.transform", "1.2.0")},
        {"evidence": "replayed"},
        {"status": "fail"},
        {"inputs": (Binding("source", "data:raw.observations", TABLE),)},
        {"outputs": ()},
        {"parameters": {"window": 6}},
        {"parameters": {"window": 5.0, "method": "mean", "columns": ["energy", "error"], "source": "data/raw.csv"}},
        {"policy": "example.policy@4"},
        {"limitations": ()},
    ],
)
def test_every_content_field_changes_the_digest(changes: dict) -> None:
    assert make_receipt(**changes).digest != make_receipt().digest


def test_parameters_are_copied_and_normalized() -> None:
    parameters = {"columns": ("energy", "error"), "nested": {"a": [1]}}
    receipt = make_receipt(parameters=parameters)
    parameters["nested"]["a"].append(2)
    assert receipt.parameters == {"columns": ["energy", "error"], "nested": {"a": [1]}}
    exported = receipt.to_dict()
    exported["parameters"]["nested"]["a"].append(3)
    assert receipt.parameters["nested"]["a"] == [1]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"kind": "Data Transform"}, "receipt kind"),
        ({"kind": ""}, "receipt kind"),
        ({"subject": "result.metric"}, "kind:id"),
        ({"subject": "table:result.metric"}, "unknown resource kind"),
        ({"actor": {"type": "tool", "id": "x"}}, "actor must be an Actor"),
        ({"evidence": "verified"}, "evidence must be one of"),
        ({"status": "ok"}, "status must be one of"),
        ({"inputs": ({"role": "source", "ref": "data:raw", "digest": RAW},)}, "must contain Binding objects"),
        ({"inputs": "data:raw"}, "inputs must be a list"),
        ({"inputs": (Binding("source", "data:raw", RAW), Binding("source", "data:raw", TABLE))}, "twice in role 'source'"),
        ({"parameters": [("a", 1)]}, "parameters must be a dict"),
        ({"parameters": {"a": float("nan")}}, r"\$\.a"),
        ({"parameters": {"a": {1, 2}}}, r"\$\.a"),
        ({"policy": 3}, "policy must be a string"),
        ({"limitations": "none"}, "limitations must be a list"),
        ({"limitations": ("",)}, "limitation must not be empty"),
        ({"limitations": (" ",)}, "limitation must not start or end with whitespace"),
        ({"limitations": (3,)}, "limitation must be a string"),
        ({"limitations": ("C:\\Users\\someone\\project\\raw.csv",)}, "limitation must not be an absolute path"),
        ({"limitations": ("/mnt/archive/raw.h5 is offline",)}, "limitation must not be an absolute path"),
        ({"limitations": ("\\\\server\\share\\raw.h5",)}, "limitation must not be an absolute path"),
        ({"limitations": ("a\x00b\x1b[31m",)}, "limitation contains a control character"),
        ({"limitations": ("first line\nsecond line",)}, "limitation contains a control character"),
        ({"limitations": ("bad \ud800 text",)}, "limitation contains an unpaired surrogate"),
        ({"policy": "example\ud800"}, "policy contains an unpaired surrogate"),
        ({"subject": "data:result.metric#\ud800"}, "unpaired surrogate"),
        ({"created_at": "２０２６-01-31T12:00:00Z"}, "created_at must be ISO-8601"),
        ({"created_at": "yesterday"}, "created_at"),
        ({"created_at": "2026-01-31T12:00:00"}, "UTC offset"),
        ({"created_at": "2026-02-30T12:00:00Z"}, "not a real date"),
        ({"created_at": "2026-01-31T12:00:00+25:00"}, "invalid UTC offset"),
        ({"created_at": 1767225600}, "created_at must be a string"),
    ],
)
def test_invalid_receipts_are_rejected_with_a_reason(changes: dict, message: str) -> None:
    with pytest.raises((ValueError, TypeError), match=message):
        make_receipt(**changes)


@pytest.mark.parametrize(
    "value",
    [
        "/home/someone/project/data/raw.csv",
        "/rows/3",
        "C:\\Users\\someone\\project\\raw.csv",
        "c:/project/raw.csv",
        "\\\\server\\share\\raw.csv",
    ],
)
def test_absolute_paths_in_parameters_are_refused_posix_and_windows(value: str) -> None:
    for parameters, location in (
        ({"source": value}, "$.source"),
        ({"steps": [{"files": ["data/ok.csv", value]}]}, "$.steps[0].files[1]"),
        ({value: 1}, "$ (key)"),
    ):
        with pytest.raises(ValueError) as error:
            make_receipt(parameters=parameters)
        assert "absolute path" in str(error.value)
        assert location in str(error.value)
    stored = make_receipt().to_dict()
    stored["parameters"]["source"] = value
    with pytest.raises(ValueError, match="absolute path"):
        Receipt.from_dict(stored)


@pytest.mark.parametrize("value", ["data/raw.csv", "../shared/raw.csv", "data:result.metric#/rows/3", "1/s", "C:", "ab:/c", "\\alpha"])
def test_relative_paths_and_other_text_in_parameters_are_kept(value: str) -> None:
    assert make_receipt(parameters={"value": value}).parameters == {"value": value}


def test_actor_and_binding_validation() -> None:
    with pytest.raises(ValueError, match="actor type must be one of tool, human, agent"):
        Actor("robot", "x")
    with pytest.raises(ValueError, match="actor id must not be empty"):
        Actor("human", "")
    with pytest.raises(ValueError, match="absolute path"):
        Actor("tool", "C:\\tools\\transform.exe")
    with pytest.raises(ValueError, match="actor id contains an unpaired surrogate"):
        Actor("tool", "tool\ud800")
    with pytest.raises(ValueError, match="version contains a control character"):
        Actor("tool", "example.transform", "1.\x000")
    with pytest.raises(ValueError, match="binding role"):
        Binding("Source File", "data:raw", RAW)
    with pytest.raises(ValueError, match="must look like 'kind:id': 'raw.csv'"):
        Binding("source", "raw.csv", RAW)
    with pytest.raises(ValueError, match="digest of binding source data:raw"):
        Binding("source", "data:raw", RAW.split(":")[1])
    assert Actor("human", "reviewer.one").to_dict() == {"type": "human", "id": "reviewer.one", "version": ""}


def test_a_receipt_cannot_claim_more_than_it_records() -> None:
    for evidence in ("recorded", "replayed"):
        with pytest.raises(ValueError, match=f"a {evidence} receipt must bind at least one input or output digest"):
            make_receipt(evidence=evidence, inputs=(), outputs=())
    for evidence in ("unknown", "unavailable"):
        with pytest.raises(ValueError, match="cannot have status 'pass'"):
            make_receipt(evidence=evidence)
        assert make_receipt(evidence=evidence, status="not_applicable").status == "not_applicable"
    # An imported statement may carry no digests; it is recorded as imported, not as recorded.
    imported = make_receipt(evidence="imported", inputs=(), outputs=(), actor=Actor("human", "reviewer.one"))
    assert imported.evidence == "imported"
    # A failed check is still a valid receipt.
    assert make_receipt(status="fail").status == "fail"


def test_for_unavailable_is_an_honest_no_evidence_record() -> None:
    receipt = Receipt.for_unavailable("data:raw.observations", "data.import", "raw observations are not archived")
    assert receipt.evidence == "unavailable"
    assert receipt.status == "not_applicable"
    assert receipt.inputs == () and receipt.outputs == ()
    assert receipt.limitations == ("raw observations are not archived",)
    assert receipt.actor == Actor("tool", "docforge.contracts")
    assert Receipt.from_dict(receipt.to_dict()) == receipt
    reviewer = Actor("human", "reviewer.one")
    assert Receipt.for_unavailable(ResourceRef("figure", "response_curve"), "audit.check", "no data", actor=reviewer).actor == reviewer
    with pytest.raises(ValueError, match="needs a reason"):
        Receipt.for_unavailable("data:raw.observations", "data.import", " ")
    # The reason is a limitation and gets the same checks.
    for reason in ("/mnt/archive/raw.h5 is offline", "C:\\archive\\raw.h5", "offline\x07"):
        with pytest.raises(ValueError, match="limitation"):
            Receipt.for_unavailable("data:raw.observations", "data.import", reason)
    kept = Receipt.for_unavailable("data:raw.observations", "data.import", "the archive at /mnt/archive is offline")
    assert kept.limitations == ("the archive at /mnt/archive is offline",)  # a path inside a sentence is not detected
    with pytest.raises(ValueError):
        Receipt.for_unavailable("raw.observations", "data.import", "missing")


def test_from_dict_refuses_a_mismatching_digest() -> None:
    stored = make_receipt().to_dict()
    for field, value in (
        ("status", "fail"),
        ("evidence", "replayed"),
        ("policy", "example.policy@4"),
        ("parameters", {"window": 50}),
        ("limitations", []),
        ("subject", "data:other.metric"),
    ):
        tampered = copy.deepcopy(stored)
        tampered[field] = value
        with pytest.raises(ValueError, match="does not match its digest"):
            Receipt.from_dict(tampered)
    tampered = copy.deepcopy(stored)
    tampered["outputs"][0]["digest"] = RAW
    with pytest.raises(ValueError, match="does not match its digest"):
        Receipt.from_dict(tampered)
    # A hand-written "pass" with a made-up digest is refused as well.
    forged = copy.deepcopy(stored)
    forged["digest"] = digest_json({"status": "pass"})
    with pytest.raises(ValueError, match="does not match its digest"):
        Receipt.from_dict(forged)


def test_from_dict_refuses_malformed_records() -> None:
    stored = make_receipt().to_dict()

    def changed(**updates: object) -> dict:
        value = copy.deepcopy(stored)
        value.update(updates)
        return value

    def without(name: str) -> dict:
        value = copy.deepcopy(stored)
        del value[name]
        return value

    cases = [
        (changed(schema="docforge.receipt.v2"), "unsupported receipt schema: 'docforge.receipt.v2'"),
        (without("schema"), "unsupported receipt schema: None"),
        (changed(verified=True), "unknown field\\(s\\): verified"),
        (without("digest"), "missing field\\(s\\): digest"),
        (without("actor"), "missing field\\(s\\): actor"),
        (changed(digest="sha256:abc"), "receipt digest"),
        (changed(inputs=[{"role": "source", "ref": "data:raw", "digest": RAW, "path": "x"}]), "binding has unknown field\\(s\\): path"),
        (changed(inputs=[{"role": "source", "ref": "data:raw"}]), "binding is missing field\\(s\\): digest"),
        (changed(inputs=[{"role": "source", "ref": "raw", "digest": RAW}]), "must look like 'kind:id': 'raw'"),
        (changed(inputs=[{"role": "source", "ref": "data:Raw", "digest": RAW}]), "invalid resource reference 'data:Raw'"),
        (changed(outputs=[{"role": "output", "ref": "data:out", "digest": "abc"}]), "digest of binding output data:out"),
        (changed(inputs={"source": "data:raw"}), "receipt inputs must be a list"),
        (changed(actor={"type": "tool"}), "actor is missing field: id"),
        (changed(actor={"type": "tool", "id": "x", "host": "y"}), "actor has unknown field\\(s\\): host"),
        (changed(actor="example.transform"), "actor must be a mapping"),
        (changed(parameters=None), "parameters must be a dict"),
        (changed(limitations="none"), "limitations must be a list"),
        ([stored], "receipt must be a mapping"),
    ]
    for value, message in cases:
        with pytest.raises(ValueError, match=message):
            Receipt.from_dict(value)  # type: ignore[arg-type]


def test_write_and_read_receipt(tmp_path: Path) -> None:
    receipt = make_receipt(created_at="2026-01-31T12:00:00+00:00", parameters={"label": "Δ energy", "window": 5})
    path = write_receipt(receipt, tmp_path, "receipts/data/result.metric.json")
    assert path == (tmp_path / "receipts" / "data" / "result.metric.json").resolve()
    raw = path.read_bytes()
    assert raw.endswith(b"}\n") and b"\r" not in raw
    assert "Δ energy" in raw.decode("utf-8")
    assert list(json.loads(raw)) == sorted(json.loads(raw))
    assert read_receipt(tmp_path, "receipts/data/result.metric.json") == receipt
    assert [item.name for item in path.parent.iterdir()] == ["result.metric.json"]

    # The same receipt always produces the same bytes.
    again = write_receipt(receipt, tmp_path, "receipts/copy.json")
    assert again.read_bytes() == raw

    with pytest.raises(FileExistsError):
        write_receipt(make_receipt(status="fail"), tmp_path, "receipts/copy.json")
    assert again.read_bytes() == raw
    write_receipt(make_receipt(status="fail"), tmp_path, "receipts/copy.json", overwrite=True)
    assert read_receipt(tmp_path, "receipts/copy.json").status == "fail"


def test_receipt_paths_are_confined_to_the_root(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    receipt = make_receipt()
    for relative in ("../outside.json", str(tmp_path / "outside.json"), "/outside.json", "C:/outside.json"):
        with pytest.raises(ValueError):
            write_receipt(receipt, root, relative)
        with pytest.raises(ValueError):
            read_receipt(root, relative)
    assert not (tmp_path / "outside.json").exists()
    with pytest.raises(FileNotFoundError):
        read_receipt(root, "receipts/missing.json")
    with pytest.raises(TypeError, match="expects a Receipt"):
        write_receipt(receipt.to_dict(), root, "receipts/x.json")  # type: ignore[arg-type]


def test_read_receipt_refuses_corrupt_and_edited_files(tmp_path: Path) -> None:
    path = write_receipt(make_receipt(), tmp_path, "receipts/r.json")
    payload = json.loads(path.read_text(encoding="utf-8"))

    payload["status"] = "fail"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match=r"receipts/r\.json: .*does not match its digest"):
        read_receipt(tmp_path, "receipts/r.json")

    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match=r"receipts/r\.json is not UTF-8 JSON"):
        read_receipt(tmp_path, "receipts/r.json")

    path.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ValueError, match="is not UTF-8 JSON"):
        read_receipt(tmp_path, "receipts/r.json")

    path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="receipt must be a mapping"):
        read_receipt(tmp_path, "receipts/r.json")

    # Hostile files still fail with a ValueError that names the file.
    path.write_text('{"window": ' + "9" * 5000 + "}", encoding="utf-8")
    with pytest.raises(ValueError, match=r"receipt file receipts/r\.json"):
        read_receipt(tmp_path, "receipts/r.json")
    path.write_text("[" * 100_000, encoding="utf-8")
    with pytest.raises(ValueError, match=r"receipt file receipts/r\.json is not UTF-8 JSON"):
        read_receipt(tmp_path, "receipts/r.json")


def test_every_constructible_receipt_has_a_digest() -> None:
    # Text that cannot be encoded is refused at construction, so ``digest`` and ``to_dict`` cannot fail later.
    for changes in (
        {"subject": "data:result.metric#\udc00"},
        {"policy": "\ud800"},
        {"parameters": {"label": "\ud800"}},
        {"parameters": {"\ud800": 1}},
        {"limitations": ("\ud800",)},
    ):
        with pytest.raises(ValueError):
            make_receipt(**changes)
    with pytest.raises(ValueError, match="unpaired surrogate"):
        Binding("source", "data:raw.observations#\ud800", RAW)
    receipt = make_receipt(parameters={"label": "Δ 行"}, limitations=("valeur approchée",))
    assert is_digest(receipt.digest) and Receipt.from_dict(receipt.to_dict()) == receipt


def test_receipt_paths_through_a_link_are_refused(tmp_path: Path, directory_link) -> None:
    root = tmp_path / "workspace"
    (root / "receipts").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    directory_link(root / "linked", outside)
    receipt = make_receipt()
    with pytest.raises(ValueError, match="symlink or junction"):
        write_receipt(receipt, root, "linked/r.json")
    assert list(outside.iterdir()) == []
    (outside / "r.json").write_bytes(write_receipt(receipt, root, "receipts/r.json").read_bytes())
    with pytest.raises(ValueError, match="symlink or junction"):
        read_receipt(root, "linked/r.json")


def test_utc_timestamp_is_accepted_as_created_at() -> None:
    stamp = utc_timestamp()
    assert stamp.endswith("+00:00")
    assert make_receipt(created_at=stamp).created_at == stamp
