"""Local preview of published assets. No file access outside the release manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from .draft import prepare, read_config


def publication(
    draft: Path, stage: Path, config: dict, provider: str | None, *, deferred=False
):
    prepared = prepare(draft, stage, config, provider)
    manifest = prepared.render(stage, deferred=deferred)
    root = stage / "preview"
    paths = {}
    for name, digest in manifest["files"].items():
        path = (root / name).resolve(strict=True)
        if (
            not path.is_relative_to(root.resolve())
            or hashlib.sha256(path.read_bytes()).hexdigest() != digest
        ):
            raise ValueError(f"Bad preview artifact: {name}")
        paths["/" + name] = path
    paths["/manifest.json"] = root / "manifest.json"
    if deferred:
        for name, asset in getattr(prepared.evidence, "structures", {}).items():
            paths["/assets/" + name + ".js"] = asset
            prepared.dependencies.add(asset.path)
    return paths, prepared.dependencies


class PreviewServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, files, watch=False):
        self.current = (1, files)
        self.watch = watch
        self.failed = False
        super().__init__(("127.0.0.1", port), Request)


class Request(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        port = self.server.server_port
        if self.headers.get("Host") not in {f"localhost:{port}", f"127.0.0.1:{port}"}:
            self.send_error(403)
            return
        url = urlsplit(self.path)
        key = url.path
        if url.scheme or url.netloc:
            self.send_error(400)
            return
        version, files = self.server.current
        if key == "/":
            self.send_response(302)
            self.send_header("Location", "/main.html")
            self.end_headers()
            return
        if key == "/_revision" and self.server.watch:
            data = json.dumps([version, self.server.failed]).encode()
            mime = "application/json"
        elif key in files:
            path = files[key]
            try:
                data = path.read_bytes()
            except Exception as exc:
                print(f"Preview asset failed: {exc}", file=sys.stderr, flush=True)
                self.send_error(422)
                return
            mime = (
                {
                    ".js": "text/javascript",
                    ".html": "text/html; charset=utf-8",
                    ".css": "text/css",
                }.get(Path(key).suffix)
                or mimetypes.guess_type(path.name)[0]
                or "application/octet-stream"
            )
            if self.server.watch and key.endswith(".html"):
                data = data.replace(
                    b"default-src 'none';",
                    b"default-src 'none'; connect-src 'self';",
                    1,
                )
                data = data.replace(
                    b"</body>",
                    f'<script src="/_live.js?v={version}"></script></body>'.encode(),
                    1,
                )
        elif key == "/_live.js" and self.server.watch:
            from .assets import static

            data = static("live.js").encode()
            mime = "text/javascript"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command == "GET":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass


def snapshot(draft, dependencies):
    state = {}
    for path in set(draft.rglob("*")) | set(dependencies):
        try:
            if not path.is_file():
                continue
            stat = path.stat()
        except FileNotFoundError:
            continue
        else:
            state[path] = (stat.st_mtime_ns, stat.st_size)
    return state


def run_preview(args: argparse.Namespace) -> int:
    draft = args.draft_dir.resolve(strict=True)
    if args.export and args.watch:
        raise ValueError("--watch requires a running server")
    if not 0 <= args.port <= 65535:
        raise ValueError("Invalid preview port")
    cfg = args.config
    if not cfg:
        cfg = next(
            (
                draft / n
                for n in ("docforge.yaml", "docforge.json")
                if (draft / n).is_file()
            ),
            None,
        )
    dest = args.export.resolve() if args.export else None
    if dest and (dest.exists() or dest.is_relative_to(draft)):
        raise ValueError("Export to a new directory outside the manuscript")
    if dest:
        dest.parent.mkdir(parents=True, exist_ok=True)

    def build(stage):
        config = read_config(cfg)
        files, deps = publication(
            draft, stage, config, args.provider, deferred=dest is None
        )
        if cfg:
            deps.add(cfg)
        return files, deps

    with TemporaryDirectory(
        prefix="workbench-", dir=dest.parent if dest else None
    ) as tmp:
        base = Path(tmp)
        paths, deps = build(base / "1")
        if dest:
            (base / "1" / "preview").rename(dest)
            print(dest / "main.html")
            return 0
        with PreviewServer(args.port, paths, args.watch) as server:
            print(
                f"Doc-Forge  http://127.0.0.1:{server.server_port}/  (Ctrl+C to stop)",
                flush=True,
            )
            done = threading.Event()
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                state = snapshot(draft, deps)
                while not done.wait(1):
                    if not args.watch:
                        continue
                    after = snapshot(draft, deps)
                    if state == after:
                        continue
                    state = after
                    revision = server.current[0] + 1
                    directory = base / str(revision)
                    try:
                        fresh, new_deps = build(directory)
                    except Exception as exc:
                        print(
                            f"Keeping previous build: {exc}",
                            file=sys.stderr,
                            flush=True,
                        )
                        server.failed = True
                        shutil.rmtree(directory, ignore_errors=True)
                        continue
                    server.current = revision, fresh
                    server.failed = False
                    if state == snapshot(draft, deps):
                        state = snapshot(draft, new_deps)
                    deps = new_deps
                    print(f"Updated revision {revision}", flush=True)
                    if revision > 2:
                        shutil.rmtree(base / str(revision - 2), ignore_errors=True)
            except KeyboardInterrupt:
                pass
            finally:
                server.shutdown()
                thread.join()
    return 0
