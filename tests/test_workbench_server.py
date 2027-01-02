"""The local workbench over real HTTP: surfaces, conflicts, security and edit-to-publication."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import pytest
from docx import Document

from docforge.cli import main
from docforge.compile import BuildRequest, load_spec, plan_build
from docforge.contracts import digest_bytes, digest_file
from docforge.data import candidate_lock, read_registry, recorded_run, write_lock
from docforge.docxmd.verify import _soffice
from docforge.obligations import run_checks
from docforge.workbench import Conflict, Workbench, WorkbenchError
from docforge.workbench.server import MAX_BODY, MAX_VIEWS, WorkbenchServer
from docforge.workspace import load_workspace_audit

MAIN = """<!-- #title -->
# Study

The signal rises with load.

The mean is {{df result-text data:summary#/mean decimals=2}}.

Repeated line.

Repeated line.

![Observed points](docforge-figures/trend.png)
"""


def _write(root: Path, name: str, value: object) -> None:
    (root / name).write_text(json.dumps(value), encoding="utf-8")


def _workspace(tmp_path: Path, outputs: list[str]) -> Path:
    root = tmp_path / "study"
    root.mkdir()
    with recorded_run(root, id="observe") as run:
        run.write_json("raw", "raw.json", {"offset": 0})
    with recorded_run(root, id="summarize") as run:
        run.input("data:raw")
        run.write_json("summary", "summary.json", {"mean": 2.25})
        run.write_table("points", "points.csv", [{"case": "a", "x": 1, "y": 2}, {"case": "b", "x": 2, "y": 3}], key=["case"])
    write_lock(root, candidate_lock(root, read_registry(root)))
    _write(root, "trend.json", {
        "schema": "docforge.figure.v1", "id": "trend", "width_mm": 90, "height_mm": 50, "dpi": 150, "columns": 1,
        "panels": [{"id": "curve", "kind": "scatter", "dataset": "data:points", "x": "x", "y": "y"}],
    })
    (root / "main.md").write_bytes(MAIN.replace("\n", "\r\n").encode("utf-8"))
    _write(root, "docforge.arguments.json", {
        "schema": "docforge.arguments.v1", "relations": [],
        "claims": [{"id": "rise", "kind": "result", "statement": "The signal rises with load.",
                    "anchors": [{"document": "main", "block": "b2"}],
                    "evidence": [{"ref": "figure:trend/curve", "role": "supports"}, {"ref": "data:summary#/mean", "role": "context"}]}],
    })
    _write(root, "audit.json", {
        "schema": "docforge.audit.policy.v1", "id": "study", "version": "1",
        "obligations": [{"id": "coverage", "target": "data:summary", "requires": [{
            "coverage": {"population": {"ids": ["a", "b"]}, "observations": {"ref": "data:points", "key": "case"}}}]}],
    })
    _write(root, "artifacts.json", {"schema": "docforge.audit.artifacts.v1", "artifacts": {
        "data:summary": {"path": "summary.json"}, "data:points": {"path": "points.csv", "key": "case"}}})
    _write(root, "docforge.pipeline.json", {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": outputs}],
        "policy": {
            "compile": {"profiles": {"lined": {"backends": {"scientific-html": {"title": "Lined"}}}}},
            "scientific": {
                "arguments": "docforge.arguments.json",
                "audit": {"policy": "audit.json", "artifacts": "artifacts.json"},
                "targets": {"main": {"figures": {"trend": "trend.json"}, "required": ["result-text"],
                                     "public_evidence": ["data:summary#/mean", "data:points", "figure:trend/curve"]}}},
        },
    })
    audit = load_workspace_audit(root)
    run_checks(audit.policy, audit.resolver, store=audit.store)
    return root


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return _workspace(tmp_path, ["docx", "html"])


class Client:
    def __init__(self, server: WorkbenchServer) -> None:
        self.server, self.port = server, server.server_port
        self.base = {"Host": f"127.0.0.1:{self.port}"}

    def raw(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str | None] | None = None):
        values = {**self.base, **(headers or {})}
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=180)
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in values.items():
                if value is not None:
                    connection.putheader(name, value)
            if body is not None and "Content-Length" not in values:
                connection.putheader("Content-Length", str(len(body)))
            connection.endheaders(body)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def get(self, route: str, **query: str):
        status, _, body = self.raw("GET", "/api/" + route + ("?" + urlencode(query) if query else ""),
                                   headers={"X-Docforge-Token": self.server.token})
        return status, json.loads(body)

    def post_headers(self) -> dict[str, str | None]:
        return {"X-Docforge-Token": self.server.token, "Origin": f"http://127.0.0.1:{self.port}",
                "Content-Type": "application/json"}

    def post(self, path: str, value: object):
        status, _, body = self.raw("POST", "/api/" + path, json.dumps(value).encode(), self.post_headers())
        return status, json.loads(body)


@pytest.fixture
def client(root: Path):
    server = WorkbenchServer(Workbench(root))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Client(server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _tree(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


# -- security -----------------------------------------------------------------


def test_page_is_static_offline_and_strict(client: Client) -> None:
    status, headers, body = client.raw("GET", "/")
    assert status == 200 and client.server.token.encode() not in body
    policy = headers["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "unsafe" not in policy and "frame-ancestors 'none'" in policy
    script = client.raw("GET", "/workbench.js")[2]
    for text in (body, script, client.raw("GET", "/workbench.css")[2]):
        assert b"http://" not in text and b"https://" not in text
    for sink in (b"innerHTML", b"outerHTML", b"insertAdjacentHTML", b"document.write", b"eval("):
        assert sink not in script


def test_api_needs_the_token_of_this_run(client: Client, root: Path) -> None:
    for token in (None, "", "wrong", client.server.token[:-1]):
        status, _, body = client.raw("GET", "/api/documents", headers={"X-Docforge-Token": token})
        assert status == 401 and json.loads(body)["error"]["code"] == "request.token"
    assert client.raw("GET", "/api/documents?token=" + client.server.token)[0] == 401
    with WorkbenchServer(Workbench(root)) as other:
        assert other.token != client.server.token


def test_rebound_host_and_foreign_origin_are_refused(client: Client, root: Path) -> None:
    before = _tree(root)
    headers = client.post_headers()
    for host in ("attacker.example", f"attacker.example:{client.port}", "127.0.0.1", None):
        assert client.raw("GET", "/", headers={"Host": host})[0] == 403
        assert client.raw("GET", "/api/documents", headers={**headers, "Origin": None, "Host": host})[0] == 403
    body = json.dumps({"request": {}}).encode()
    for origin in (None, "null", "http://attacker.example", f"https://127.0.0.1:{client.port}", f"http://127.0.0.1:{client.port + 1}"):
        status, _, answer = client.raw("POST", "/api/builds/run", body, {**headers, "Origin": origin})
        assert status == 403 and json.loads(answer)["error"]["code"] == "request.origin"
    assert client.raw("GET", "/api/documents", headers={**headers, "Sec-Fetch-Site": "cross-site"})[0] == 403
    # A form post cannot set the JSON type or the token header.
    assert client.raw("POST", "/api/builds/run", body, {**headers, "Content-Type": "text/plain"})[0] == 415
    assert client.raw("POST", "/api/builds/run", body, {**headers, "X-Docforge-Token": None})[0] == 401
    assert client.raw("OPTIONS", "/api/builds/run", headers=headers)[0] == 501
    assert _tree(root) == before


def test_bodies_are_bounded_and_well_formed(client: Client) -> None:
    headers = client.post_headers()
    assert client.raw("POST", "/api/source/save", None, {**headers, "Content-Length": str(MAX_BODY + 1)})[0] == 413
    assert client.raw("POST", "/api/source/save", None, {**headers, "Content-Length": "-1"})[0] == 411
    assert client.raw("POST", "/api/source/save", None, headers)[0] == 411
    assert client.raw("POST", "/api/source/save", None, {**headers, "Transfer-Encoding": "chunked"})[0] == 411
    for body in (b"{", b"[]", b"\xff", b"[" * 100000):
        assert client.raw("POST", "/api/source/save", body, headers)[0] == 400
    assert client.post("source/save", {"path": "main.md"})[0] == 400
    assert client.post("builds/run", {"request": {}, "command": "id"})[0] == 400
    assert client.post("builds/run", {"request": {"command": "id"}})[0] == 422
    assert client.get("source", path="main.md", extra="1")[0] == 400


def test_no_url_or_field_reaches_an_undeclared_file(client: Client, root: Path) -> None:
    (root.parent / "secret.md").write_text("outside-secret")
    (root / "private.md").write_text("inside-secret")
    for path in ("/../secret.md", "/%2e%2e/secret.md", "/main.md", "/dist/", "/static/", "/figures/", "//attacker/x", "/view/", "/view/x"):
        status, _, body = client.raw("GET", path)
        assert status in {400, 404} and b"secret" not in body.replace(b"secret.md", b"")
    for path in ("../secret.md", str(root.parent / "secret.md"), "private.md", "summary.json", "docforge.pipeline.json",
                 "C:\\x.md", "main.md\x00"):
        status, answer = client.get("source", path=path)
        assert status in {404, 422} and "-secret" not in json.dumps(answer) and str(root) not in json.dumps(answer)
        assert client.post("source/save", {"path": path, "base_digest": "sha256:0", "text": "x"})[0] in {404, 422}
    assert client.get("figure", id="../trend")[0] == 404
    assert client.post("artifact", {"id": "../../secret.md"})[0] == 404


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs a privilege on Windows")
def test_linked_source_is_refused(client: Client, root: Path) -> None:
    outside = root.parent / "secret.md"
    outside.write_text("outside-secret")
    (root / "main.md").unlink()
    (root / "main.md").symlink_to(outside)
    status, answer = client.get("source", path="main.md")
    assert status == 422 and "outside-secret" not in json.dumps(answer)
    assert client.post("source/save", {"path": "main.md", "base_digest": digest_file(outside), "text": "x"})[0] == 422
    assert outside.read_text() == "outside-secret"


def test_server_listens_only_on_loopback(client: Client) -> None:
    assert client.server.server_address[0] == "127.0.0.1"
    with socket.create_connection(("127.0.0.1", client.port), timeout=5) as raw:
        raw.sendall(b"GET http://attacker.example/api/documents HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % client.port)
        assert b" 400 " in raw.recv(100)


# -- documents ------------------------------------------------------------------


def test_source_save_detects_a_stale_base_and_returns_both_versions(client: Client, root: Path) -> None:
    assert client.get("documents")[1]["documents"][0]["sources"] == [{"role": "input-1", "path": "main.md"}]
    status, source = client.get("source", path="main.md")
    assert status == 200 and source["digest"] == digest_file(root / "main.md")
    mine = source["text"].replace("\r\n", "\n").replace("signal rises", "signal climbs")
    status, saved = client.post("source/save", {"path": "main.md", "base_digest": source["digest"], "text": mine})
    assert status == 200 and saved["digest"] == digest_file(root / "main.md")
    assert (root / "main.md").read_bytes() == MAIN.replace("signal rises", "signal climbs").replace("\n", "\r\n").encode()
    before = _tree(root)
    status, answer = client.post("source/save", {"path": "main.md", "base_digest": source["digest"], "text": "other"})
    error = answer["error"]
    assert status == 409 and error["code"] == "source.stale"
    assert "signal climbs" in error["current_text"] and error["submitted_text"] == "other"
    assert _tree(root) == before


def test_block_patch_survives_other_edits_and_refuses_ambiguous_changed_or_deleted_blocks(client: Client, root: Path) -> None:
    source = client.get("source", path="main.md")[1]
    blocks = {item["text"].splitlines()[0]: item for item in source["blocks"]}
    target = blocks["The signal rises with load."]
    title = blocks["<!-- #title -->"]
    assert title["anchor"] == "#title" and not blocks["Repeated line."]["unique"]

    path = root / "main.md"
    path.write_bytes(b"Preface.\r\n\r\n" + path.read_bytes())
    patch = {"path": "main.md", "anchor": target["anchor"], "block_digest": target["digest"], "text": "The signal climbs."}
    status, _ = client.post("source/patch", patch)
    assert status == 200
    assert path.read_bytes() == ("Preface.\n\n" + MAIN.replace("The signal rises with load.", "The signal climbs.")).replace("\n", "\r\n").encode()

    before = _tree(root)
    status, answer = client.post("source/patch", patch)
    assert (status, answer["error"]["code"]) == (409, "anchor.missing")
    repeated = blocks["Repeated line."]
    status, answer = client.post("source/patch", {**patch, "anchor": repeated["anchor"], "block_digest": repeated["digest"]})
    assert (status, answer["error"]["code"], answer["error"]["matches"]) == (409, "anchor.ambiguous", 2)
    status, answer = client.post("source/patch", {**patch, "anchor": "b2"})
    assert (status, answer["error"]["code"]) == (400, "anchor.invalid")
    assert _tree(root) == before

    path.write_bytes(path.read_bytes().replace(b"# Study", b"# Revised study"))
    status, answer = client.post("source/patch", {**patch, "anchor": "#title", "block_digest": title["digest"], "text": "<!-- #title -->\n# Mine"})
    assert (status, answer["error"]["code"]) == (409, "anchor.changed")
    assert answer["error"]["current_text"].endswith("# Revised study") and answer["error"]["submitted_text"].endswith("# Mine")


def test_edits_cannot_silently_remove_an_anchor_or_binding(client: Client, root: Path) -> None:
    source = client.get("source", path="main.md")[1]
    bound = next(item for item in source["blocks"] if "{{df" in item["text"])
    patch = {"path": "main.md", "anchor": bound["anchor"], "block_digest": bound["digest"], "text": "The mean is 2.25."}
    status, answer = client.post("source/patch", patch)
    assert status == 409 and answer["error"]["code"] == "source.detach" and answer["error"]["lost"] == ["binding result-text"]
    assert (root / "main.md").read_bytes() == MAIN.replace("\n", "\r\n").encode()
    status, answer = client.post("source/patch", {**patch, "allow_detach": True})
    assert status == 200 and answer["detached"] == ["binding result-text"]


def test_interrupted_or_raced_save_leaves_the_source_whole(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from docforge import publish
    from docforge.workbench import sources

    workbench = Workbench(root)
    source = workbench.read_source("main.md")
    edited = source["text"].replace("rises", "climbs")
    before = _tree(root)

    def interrupted(*_args, **_kwargs):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(publish.os, "replace", interrupted)
        with pytest.raises(OSError):
            workbench.save_source("main.md", source["digest"], edited)
    assert _tree(root) == before

    original = sources.staging_path

    def raced(path: Path) -> Path:
        path.write_text("another editor saved this")
        return original(path)

    monkeypatch.setattr(sources, "staging_path", raced)
    with pytest.raises(Conflict) as conflict:
        workbench.save_source("main.md", source["digest"], edited)
    assert conflict.value.code == "source.stale"
    assert (root / "main.md").read_text() == "another editor saved this"


def test_simultaneous_saves_accept_exactly_one(client: Client) -> None:
    source = client.get("source", path="main.md")[1]
    answers: list[int] = []
    threads = [threading.Thread(target=lambda index=index: answers.append(client.post("source/save", {
        "path": "main.md", "base_digest": source["digest"], "text": source["text"] + f"\r\nEdit {index}.\r\n"})[0])) for index in range(6)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sorted(answers) == [200, *[409] * 5]


# -- figures ----------------------------------------------------------------------


def test_figure_editor_previews_exports_and_saves_visual_settings_only(client: Client, root: Path) -> None:
    figure = client.get("figure", id="trend")[1]
    spec = figure["spec"]
    before = _tree(root)
    edited = json.loads(json.dumps(spec))
    edited.update(width_mm=120)
    edited["panels"][0].update(title="Load response", style={**edited["panels"][0]["style"], "color": "#aa3300"})
    status, preview = client.post("figure/render", {"id": "trend", "format": "svg", "spec": edited})
    assert status == 200
    status, headers, body = client.raw("GET", preview["view"])
    assert status == 200 and headers["Content-Type"] == "image/svg+xml" and headers["Content-Security-Policy"].startswith("sandbox;")
    assert digest_bytes(body) == preview["digest"] and b"Load response" in body and b"#aa3300" in body
    assert _tree(root) == before, "a preview must not write"
    for format, magic in (("png", b"\x89PNG"), ("pdf", b"%PDF"), ("html", b"<!")):
        made = client.post("figure/render", {"id": "trend", "format": format})[1]
        assert client.raw("GET", made["view"])[2].startswith(magic)

    for key, value in (("dataset", "data:raw"), ("x", "y"), ("id", "other"), ("kind", "line")):
        bad = json.loads(json.dumps(spec))
        bad["panels"][0][key] = value
        status, answer = client.post("figure/save", {"id": "trend", "base_digest": figure["digest"], "spec": bad})
        assert status == 422 and answer["error"]["code"] == "figure.not-visual"
        assert client.post("figure/render", {"id": "trend", "spec": bad})[0] == 422
    assert client.post("figure/save", {"id": "trend", "base_digest": figure["digest"], "spec": {**spec, "analysis": "x"}})[0] == 422
    assert _tree(root) == before

    status, saved = client.post("figure/save", {"id": "trend", "base_digest": figure["digest"], "spec": edited})
    assert status == 200 and client.get("figure", id="trend")[1]["spec"]["width_mm"] == 120
    assert client.post("figure/render", {"id": "trend"})[1]["data"] == preview["data"]
    status, answer = client.post("figure/save", {"id": "trend", "base_digest": figure["digest"], "spec": spec})
    assert status == 409 and answer["error"]["current_spec"]["width_mm"] == 120


def test_scene_figure_does_not_load_provider_code(client: Client, root: Path) -> None:
    (root / "figures").mkdir()
    _write(root / "figures", "scene.json", {
        "schema": "docforge.figure.v1", "id": "scene", "width_mm": 50, "height_mm": 50,
        "panels": [{"id": "view", "kind": "scene", "provider": "viewer", "inputs": {"model": "summary.json"}}]})
    status, answer = client.post("figure/render", {"id": "scene"})
    assert status == 422 and answer["error"]["code"] == "figure.provider-unavailable"


# -- inspectors ---------------------------------------------------------------------


def test_data_audit_and_claim_inspectors_read_without_writing_or_running_checks(client: Client, root: Path) -> None:
    before = _tree(root)
    assert client.get("data")[1]["current"] is True
    status, found = client.get("data/inspect", ref="data:raw")
    assert status == 200 and [item["id"] for item in found["impact"]["derived"]] == ["points", "summary"]
    consumers = {item["consumer"] for item in found["impact"]["consumers"]}
    assert {"claim:rise", "occurrence:main/result-text"} <= consumers
    assert any(item.startswith("figure:trend") for item in consumers)
    found = client.get("data/inspect", ref="data:summary#/mean")[1]
    assert found["datum"]["value"]["value"] == "2.25"
    assert [hop["artifact"] for hop in found["trace"]["hops"]] == ["summary", "raw"]
    assert client.get("data/inspect", ref="data:absent")[0] == 422
    assert client.get("audit")[1]["gate"]["status"] == "pass"
    claims = client.get("claims")[1]
    assert [item["ref"] for item in claims["claims"][0]["evidence"]] == ["figure:trend/curve", "data:summary#/mean"]
    assert set(claims["versions"]) == {"figure:trend/curve", "data:summary#/mean"}
    assert _tree(root) == before

    for receipt in (root / "audit" / "receipts").glob("*.json"):
        receipt.unlink()
    before = _tree(root)
    audit = client.get("audit")[1]
    assert audit["gate"]["status"] == "fail" and audit["plan"]["tasks"][0]["obligation"] == "coverage"
    assert _tree(root) == before, "opening the audit page must not run a check"

    (root / "summary.json").write_text('{"mean": 9}')
    assert client.get("data")[1]["current"] is False
    assert client.get("data/inspect", ref="data:summary#/mean")[1]["datum"]["state"] == "unavailable"


def test_claim_review_binds_the_revision_the_reviewer_saw(client: Client, root: Path) -> None:
    seen = client.get("claims")[1]
    review = {"claim": "rise", "revision": seen["revision"], "reviewer": "reader", "verdict": "accepted", "note": "checked"}
    before = _tree(root)
    assert client.post("claims/review", {**review, "verdict": "proved"})[0] == 422
    assert client.post("claims/review", {**review, "claim": "absent"})[0] == 422
    assert _tree(root) == before
    (root / "trend.json").write_text((root / "trend.json").read_text().replace("90", "95"))
    before = _tree(root)
    status, answer = client.post("claims/review", review)
    assert (status, answer["error"]["code"]) == (409, "claims.stale")
    assert _tree(root) == before

    status, done = client.post("claims/review", {**review, "revision": client.get("claims")[1]["revision"]})
    assert status == 200 and done["claims"][0]["review"]["state"] == "current"
    (root / "trend.json").write_text((root / "trend.json").read_text().replace("95", "90"))
    stale = client.get("claims")[1]["claims"][0]
    assert stale["reassess"] is True and stale["review"]["state"] != "current"


def test_changes_surface_reports_an_absent_store(client: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "docforge.changes", None)
    assert client.get("changes")[1]["state"] == "unavailable"


# -- configs and builds ---------------------------------------------------------------


def test_config_form_follows_the_compiler_schema_and_submits_a_request(client: Client) -> None:
    import dataclasses

    from docforge.compile import get_backend

    config = client.get("configs")[1]
    assert config["profiles"] == ["lined"]
    for form in config["forms"]:
        schema = get_backend(form["backend"]).config_schema
        assert [item["name"] for item in form["fields"]] == [item.name for item in dataclasses.fields(schema)]
    spans = next(item for form in config["forms"] for item in form["fields"] if item["name"] == "figure_span")
    assert (spans["type"], spans["choices"], spans["default"]) == ("choice", ["column", "page"], "column")

    plain = client.post("configs/check", {"request": {}})[1]
    titled = client.post("configs/check", {"request": {"overrides": {"title": "Chosen"}}})[1]
    assert plain["snapshot"] != titled["snapshot"]
    assert {item["config"]["values"]["title"] for item in titled["builds"]} == {"Chosen"}
    for request in ({"overrides": {"title": 3}}, {"overrides": {"unknown": 1}}, {"profile": "absent"}, {"targets": ["absent"]},
                    {"targets": "main; id"}):
        assert client.post("configs/check", {"request": request})[0] == 422


def test_service_cli_python_and_http_report_one_snapshot(client: Client, root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    request = {"profile": "lined", "overrides": {"table_grouping": "off"}}
    python = plan_build(load_spec(root), BuildRequest.from_dict(request), workspace=root).snapshot.digest
    service = Workbench(root).check_config(request)["snapshot"]
    checked = client.post("configs/check", {"request": request})[1]["snapshot"]
    built = client.post("builds/run", {"request": request})[1]
    capsys.readouterr()
    assert main(["compile", "--workspace", str(root), "--profile", "lined", "--set", "table_grouping=off"]) == 0
    cli = json.loads(capsys.readouterr().out)["snapshot"]
    assert built["success"], built["diagnostics"]
    assert {python, service, checked, built["snapshot"], cli, *built["release"]["snapshots"]} == {python}


def test_failed_gate_keeps_the_previous_release(client: Client, root: Path) -> None:
    status, built = client.post("builds/run", {"request": {}})
    assert status == 200 and built["success"] and built["gate"]["state"] == "pass" and built["losses"]
    release = _tree(root / "dist")
    receipts = list((root / "audit" / "receipts").glob("*.json"))
    assert receipts
    for receipt in receipts:
        receipt.unlink()
    status, failed = client.post("builds/run", {"request": {"strict": True}})
    assert status == 200 and not failed["success"]
    assert failed["publication_status"] == "failed" and failed["gate"]["state"] == "fail" and failed["previous_release_kept"]
    assert failed["diagnostics"] and str(root) not in json.dumps(failed)
    assert _tree(root / "dist") == release
    state = client.get("builds")[1]
    assert state["last"]["publication_status"] == "failed" and state["release"]["run_id"] == built["run_id"]


def test_overlapping_build_is_refused(client: Client) -> None:
    workbench = client.server.workbench
    with workbench._build_lock:
        status, answer = client.post("builds/run", {"request": {}})
    assert (status, answer["error"]["code"]) == (409, "build.busy")


def test_edit_compile_and_open_every_output(tmp_path: Path) -> None:
    fitz = pytest.importorskip("pymupdf")
    if _soffice() is None:
        pytest.skip("this native-PDF test needs LibreOffice")
    root = _workspace(tmp_path, ["docx", "html", "pdf"])
    with WorkbenchServer(Workbench(root)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = Client(server)
        before = client.post("configs/check", {"request": {}})[1]["snapshot"]
        source = client.get("source", path="main.md")[1]
        block = next(item for item in source["blocks"] if item["text"].startswith("The signal"))
        assert client.post("source/patch", {"path": "main.md", "anchor": block["anchor"], "block_digest": block["digest"],
                                            "text": "The signal climbs steadily."})[0] == 200
        status, built = client.post("builds/run", {"request": {}})
        assert status == 200 and built["success"], built
        assert built["snapshot"] != before and built["release"]["snapshots"] == [built["snapshot"]]
        opened = {}
        for format in ("docx", "html", "pdf"):
            record = client.post("artifact", {"id": f"main.{format}"})[1]
            status, headers, body = client.raw("GET", record["view"])
            assert status == 200 and digest_bytes(body) == record["digest"] == digest_file(root / "dist" / f"main.{format}")
            opened[format] = (headers, body)
        assert opened["pdf"][0]["Content-Type"] == "application/pdf" and opened["pdf"][1].startswith(b"%PDF")
        with fitz.open(stream=opened["pdf"][1], filetype="pdf") as pdf:
            text = "".join(page.get_text() for page in pdf)
            assert "climbs steadily" in text and "2.25" in text
        assert "climbs steadily" in "\n".join(item.text for item in Document(BytesIO(opened["docx"][1])).paragraphs)
        assert b"climbs steadily" in opened["html"][1]
        # The rendered page runs in an opaque origin and cannot use the workbench API.
        policy = opened["html"][0]["Content-Security-Policy"]
        assert policy.startswith("sandbox allow-scripts;") and "allow-same-origin" not in policy and "connect-src 'none'" in policy

        (root / "dist" / "main.pdf").write_bytes(b"%PDF tampered")
        status, answer = client.post("artifact", {"id": "main.pdf"})
        assert (status, answer["error"]["code"]) == (409, "artifact.tampered")
        server.shutdown()
        thread.join()


def test_command_serves_a_private_loopback_address(root: Path) -> None:
    environment = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    with subprocess.Popen([sys.executable, "-m", "docforge", "workbench", "--root", str(root)], env=environment,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as process:
        try:
            address = urlsplit(process.stdout.readline().split()[-1])
            assert address.hostname == "127.0.0.1" and address.fragment.startswith("token=")
            connection = http.client.HTTPConnection("127.0.0.1", address.port, timeout=30)
            connection.request("GET", "/api/overview", headers={"X-Docforge-Token": address.fragment.removeprefix("token=")})
            assert json.loads(connection.getresponse().read())["root"] == "study"
            connection.close()
        finally:
            process.terminate()


def test_documented_service_example_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = (Path(__file__).resolve().parents[1] / "docs" / "local-workbench.md").read_text(encoding="utf-8")
    source = text.split("```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.chdir(tmp_path)
    exec(compile(source, "docs/local-workbench.md", "exec", dont_inherit=True), {"__name__": "workbench_docs"})
    assert (tmp_path / "study" / "dist" / "paper.docx").is_file()


def test_views_are_unguessable_and_bounded(client: Client) -> None:
    first = client.server.add_view(b"x", "text/plain", "x.txt")
    assert client.raw("GET", first)[2] == b"x"
    for _ in range(MAX_VIEWS):
        client.server.add_view(b"y", "text/plain", "y.txt")
    assert client.raw("GET", first)[0] == 404


def test_service_works_without_http(root: Path) -> None:
    workbench = Workbench(root)
    with pytest.raises(WorkbenchError, match="declared document source"):
        workbench.read_source("summary.json")
    record, payload, media = workbench.render_figure("trend", format="png")
    assert media == "image/png" and digest_bytes(payload) == record["digest"]
    with pytest.raises(ValueError):
        Workbench(root, spec="../other.json")


def test_changes_surface_lists_a_real_proposal(client: Client, root: Path) -> None:
    from docforge.changes import ChangeStore, SourceEdit

    source = next(item for document in client.get("documents")[1]["documents"] for item in document["sources"])
    path = source["path"] if isinstance(source, dict) else source
    text = (root / path).read_text(encoding="utf-8")
    proposal = ChangeStore(root).propose(edits=[SourceEdit(path, digest_bytes((root / path).read_bytes()), text + "\nMore.\n")], author="ann")
    surface = client.get("changes")[1]
    assert surface["state"] == "available"
    assert proposal.id in json.dumps(surface["changes"])
    assert (root / path).read_text(encoding="utf-8") == text
