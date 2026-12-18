import json
import threading
from http.client import HTTPConnection
from pathlib import Path

import pytest
from PIL import Image

from docforge.cli import build_parser
from docforge.html.local import PreviewServer, publication, snapshot
from docforge.html.draft import discover


def test_directory_and_export(tmp_path):
    draft = tmp_path / "source"
    draft.mkdir()
    (draft / "main.md").write_text(
        "# Observations\n\n## Results\n\n![Figure 1](curve.png)\n"
    )
    Image.new("RGB", (12, 12), "red").save(draft / "curve.png")
    table = draft / "curve.csv"
    table.write_text("x,y\n1,2\n3,4\n")
    before = snapshot(draft, [])
    output = tmp_path / "review"
    args = build_parser().parse_args(
        ["preview", "--draft-dir", str(draft), "--export", str(output)]
    )
    assert args.handler(args) == 0
    assert "si.html" not in (output / "main.html").read_text(encoding="utf8")
    panel = (output / "assets/panel-1-0.js").read_text(encoding="utf8")
    assert "#row[3]/y" in panel
    assert before == snapshot(draft, [])
    table.write_text("x,y\n1,9\n")
    assert before != snapshot(draft, [])
    with pytest.raises(ValueError):
        args.handler(args)


def test_only_manifest_served(tmp_path):
    (tmp_path / "main.md").write_text("# Test\n\nBody\n")
    work = tmp_path / "_build"
    files, _ = publication(tmp_path, work, {}, None)
    with PreviewServer(0, files, True) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def get(path, headers=None):
            conn = HTTPConnection(*server.server_address, timeout=4)
            conn.request("GET", path, headers=headers or {})
            res = conn.getresponse()
            data = res.read()
            conn.close()
            return res.status, data

        try:
            assert get("/")[0] == 302
            assert b"_live.js" in get("/main.html")[1]
            assert json.loads(get("/_revision")[1]) == [1, False]
            assert get("/main.html", {"Host": "foreign.example"})[0] == 403
            for name in (
                "/../main.md",
                "/%2e%2e/main.md",
                "/main.md",
                "/assets/",
                "/compile.receipt.json",
            ):
                assert get(name)[0] == 404
        finally:
            server.shutdown()
            thread.join()


def test_no_external_files(tmp_path):
    root = tmp_path / "draft"
    root.mkdir()
    (root / "main.md").write_text("![Figure 1](../hidden.png)")
    (tmp_path / "hidden.png").write_bytes(b"x")
    with pytest.raises(ValueError, match="outside"):
        discover(root, tmp_path / "work", {})
