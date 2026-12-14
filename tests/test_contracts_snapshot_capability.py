"""Input snapshots, capability reports and the small path helpers."""

from __future__ import annotations

import copy

import pytest

from docforge.adapters.protocol import is_loss
from docforge.contracts import (
    CAPABILITY_STATUSES,
    SNAPSHOT_SCHEMA,
    Capability,
    CapabilityReport,
    InputPin,
    ResourceRef,
    Snapshot,
    absolute_path_locations,
    digest_bytes,
    is_absolute_path,
    is_digest,
    portable_path,
)
from docforge.pipeline.models import Diagnostic

SOURCE = digest_bytes(b"source text")
DATA = digest_bytes(b"data payload")
CONFIG = digest_bytes(b"resolved config")


def pins() -> list[InputPin]:
    return [
        InputPin("source", "main", SOURCE, path="manuscript/main.md"),
        InputPin("data", "result.metric", DATA, path="data/result.json"),
        InputPin("config", "main.html", CONFIG),
    ]


def test_snapshot_digest_does_not_depend_on_pin_order() -> None:
    forward = Snapshot(tuple(pins()))
    backward = Snapshot(tuple(reversed(pins())))
    assert forward == backward
    assert forward.digest == backward.digest and is_digest(forward.digest)
    assert [(pin.role, pin.id) for pin in forward.pins] == [("config", "main.html"), ("data", "result.metric"), ("source", "main")]


def test_snapshot_digest_follows_bytes_not_locations() -> None:
    base = Snapshot(pins())  # a list is accepted
    moved = Snapshot([InputPin("source", "main", SOURCE, path="text/main.md"), *pins()[1:]])
    assert moved.digest == base.digest
    edited = Snapshot([InputPin("source", "main", digest_bytes(b"edited source text"), path="manuscript/main.md"), *pins()[1:]])
    assert edited.digest != base.digest
    assert Snapshot(pins()[:2]).digest != base.digest
    assert Snapshot([InputPin("figure", "main", SOURCE), *pins()[1:]]).digest != base.digest
    assert Snapshot().digest != base.digest and is_digest(Snapshot().digest)


def test_snapshot_round_trip_and_lookup() -> None:
    snapshot = Snapshot(pins())
    payload = snapshot.to_dict()
    assert payload["schema"] == SNAPSHOT_SCHEMA == "docforge.snapshot.v1"
    assert payload["digest"] == snapshot.digest
    assert payload["pins"][0] == {"role": "config", "id": "main.html", "digest": CONFIG}
    assert payload["pins"][2] == {"role": "source", "id": "main", "digest": SOURCE, "path": "manuscript/main.md"}
    assert Snapshot.from_dict(payload) == snapshot
    assert snapshot.get("data", "result.metric").digest == DATA
    with pytest.raises(KeyError, match="no figure pin 'response_curve'"):
        snapshot.get("figure", "response_curve")


def test_snapshot_rejections() -> None:
    with pytest.raises(ValueError, match="pins data input 'result.metric' more than once"):
        Snapshot([*pins(), InputPin("data", "result.metric", SOURCE)])
    with pytest.raises(ValueError, match="must be InputPin objects"):
        Snapshot([{"role": "data", "id": "x", "digest": DATA}])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="must be a list of InputPin"):
        Snapshot("data")  # type: ignore[arg-type]

    stored = Snapshot(pins()).to_dict()
    tampered = copy.deepcopy(stored)
    tampered["pins"][1]["digest"] = SOURCE
    with pytest.raises(ValueError, match="snapshot does not match its digest"):
        Snapshot.from_dict(tampered)
    dropped = copy.deepcopy(stored)
    dropped["pins"].pop()
    with pytest.raises(ValueError, match="snapshot does not match its digest"):
        Snapshot.from_dict(dropped)
    for value, message in (
        ({**stored, "schema": "docforge.snapshot.v2"}, "unsupported snapshot schema: 'docforge.snapshot.v2'"),
        ({**stored, "host": "workstation"}, "unknown field\\(s\\): host"),
        ({"schema": SNAPSHOT_SCHEMA, "pins": []}, "missing field\\(s\\): digest"),
        ({**stored, "pins": "none"}, "pins must be a list"),
        ({**stored, "pins": [{"role": "data", "id": "x"}]}, "pin is missing field\\(s\\): digest"),
        ({**stored, "pins": [{"role": "data", "id": "x", "digest": DATA, "size": 3}]}, "pin has unknown field\\(s\\): size"),
        ([], "snapshot must be a mapping"),
    ):
        with pytest.raises(ValueError, match=message):
            Snapshot.from_dict(value)  # type: ignore[arg-type]


def test_pin_validation_and_portable_paths() -> None:
    assert InputPin("data", "x", DATA, path="data\\sub\\..\\x.json").path == "data/x.json"
    with pytest.raises(ValueError, match="pin role"):
        InputPin("Data Files", "x", DATA)
    with pytest.raises(ValueError, match="data pin id"):
        InputPin("data", "data/x.json", DATA)
    with pytest.raises(ValueError, match="digest of data pin x"):
        InputPin("data", "x", "abc")
    for path in ("/srv/project/x.json", "C:\\project\\x.json", "c:/project/x.json", "../x.json"):
        with pytest.raises(ValueError, match="path of data pin x must be workspace-relative"):
            InputPin("data", "x", DATA, path=path)
    with pytest.raises(ValueError, match="must be a string"):
        InputPin("data", "x", DATA, path=None)  # type: ignore[arg-type]


def test_path_helpers_are_platform_independent() -> None:
    for text in ("/srv/x", "/", "C:\\x", "c:/x", "\\\\server\\share\\x", "//server/share"):
        assert is_absolute_path(text), text
    for text in ("data/x.json", "../x", "C:", "C:x", "ab:/x", "\\alpha", "", "data:result.metric#/rows/3", None, 3):
        assert not is_absolute_path(text), text
    # It is a prefix test: these are not paths and still match ...
    for text in ("/regex/", "/rows/3", "//w:p", "\\\\[2pt]"):
        assert is_absolute_path(text), text
    # ... and these are paths it does not catch (documented in docs/contracts.md).
    for text in ("file:///srv/x", "~/x", "\\Users\\someone\\x", " /srv/x", "see /srv/x"):
        assert not is_absolute_path(text), text
    assert portable_path("a\\b/./c/../d.json") == "a/b/d.json"
    with pytest.raises(ValueError, match="receipt path must be workspace-relative"):
        portable_path("C:/x.json", label="receipt path")
    with pytest.raises(ValueError, match="must not be empty"):
        portable_path(".")
    assert absolute_path_locations({"a": ["x", "/abs"], "b": {"c": "C:\\abs"}, "d": 3, "/k": "ok"}) == (
        "$.a[1]", "$.b.c", "$ (key)",
    )
    assert absolute_path_locations(["rel", ("also/rel",)]) == ()


def test_capability_statuses_and_validation() -> None:
    assert CAPABILITY_STATUSES == ("supported", "degraded", "unsupported", "unavailable")
    with pytest.raises(ValueError, match="capability 'export.svg' status must be one of"):
        Capability("export.svg", "ok")
    with pytest.raises(ValueError, match="capability name"):
        Capability("Export SVG", "supported")
    with pytest.raises(ValueError, match="detail must be a string"):
        Capability("export.svg", "degraded", detail=None)  # type: ignore[arg-type]


def report() -> CapabilityReport:
    return CapabilityReport(
        "figure:response_curve",
        (
            Capability("export.svg", "supported"),
            Capability("export.pdf", "degraded", "raster panel embedded at 300 dpi"),
            Capability("mark-selection", "unsupported", "imported bitmap has no mark-to-data mapping"),
            Capability("export.png", "unavailable", "rasterizer is not installed"),
        ),
    )


def test_capability_report_round_trip_and_lookup() -> None:
    value = report()
    payload = value.to_dict()
    assert payload["subject"] == "figure:response_curve"
    assert payload["capabilities"][0] == {"name": "export.svg", "status": "supported"}
    assert payload["capabilities"][1] == {"name": "export.pdf", "status": "degraded", "detail": "raster panel embedded at 300 dpi"}
    assert CapabilityReport.from_dict(payload) == value
    assert value.get("export.png") == Capability("export.png", "unavailable", "rasterizer is not installed")
    # A capability nobody stated is absent, not supported.
    assert value.get("zoom") is None


def test_capability_report_subject_and_duplicates() -> None:
    assert CapabilityReport("html").subject == "html"
    assert CapabilityReport(ResourceRef("figure", "response_curve", part="panel_a")).subject == "figure:response_curve/panel_a"
    with pytest.raises(ValueError, match="capability report subject"):
        CapabilityReport("HTML backend")
    with pytest.raises(ValueError, match="unknown resource kind"):
        CapabilityReport("plot:response_curve")
    with pytest.raises(ValueError, match="must not carry a selector: figure:response_curve#/marks/3"):
        CapabilityReport("figure:response_curve#/marks/3")
    with pytest.raises(ValueError, match="capability report subject"):
        CapabilityReport(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="'export.svg' is reported twice for html"):
        CapabilityReport("html", (Capability("export.svg", "supported"), Capability("export.svg", "degraded")))
    with pytest.raises(ValueError, match="must be Capability objects"):
        CapabilityReport("html", ({"name": "export.svg", "status": "supported"},))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown field\\(s\\): passed"):
        CapabilityReport.from_dict({"subject": "html", "capabilities": [], "passed": True})
    with pytest.raises(ValueError, match="capability is missing field\\(s\\): status"):
        CapabilityReport.from_dict({"subject": "html", "capabilities": [{"name": "export.svg"}]})
    with pytest.raises(ValueError, match="missing field\\(s\\): subject"):
        CapabilityReport.from_dict({"capabilities": []})


def test_capability_diagnostics_never_report_a_pass() -> None:
    diagnostics = report().to_diagnostics()
    assert all(isinstance(item, Diagnostic) for item in diagnostics)
    assert [(item.severity, item.code) for item in diagnostics] == [
        ("warning", "capability.degraded"),
        ("warning", "capability.unsupported"),
        ("warning", "capability.unavailable"),
    ]
    assert all(item.severity != "info" for item in diagnostics)
    assert diagnostics[0].message == "figure:response_curve: capability export.pdf is degraded: raster panel embedded at 300 dpi"
    assert diagnostics[2].details == {
        "category": "capability", "subject": "figure:response_curve", "capability": "export.png", "status": "unavailable",
    }
    assert len({item.fingerprint for item in diagnostics}) == 3
    assert CapabilityReport("html", (Capability("export.svg", "supported"),)).to_diagnostics() == ()
    assert CapabilityReport("html", (Capability("zoom", "degraded"),)).to_diagnostics()[0].message == "html: capability zoom is degraded"
    blank = CapabilityReport("html", (Capability("zoom", "degraded", "  "), Capability("pan", "degraded", " slow \n")))
    assert [item.message for item in blank.to_diagnostics()] == [
        "html: capability zoom is degraded", "html: capability pan is degraded: slow",
    ]


def test_capability_diagnostics_can_join_the_existing_loss_contract() -> None:
    assert not any(is_loss(item) for item in report().to_diagnostics())
    losses = report().to_diagnostics(category="loss")
    assert len(losses) == 3 and all(is_loss(item) for item in losses)
