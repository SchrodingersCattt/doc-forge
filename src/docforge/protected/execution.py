"""Optional external executors with guarantees that are probed, not assumed.

``StagedExecutor`` runs a command in a separate directory and isolates
nothing.  ``BubblewrapExecutor`` and ``UnshareExecutor`` use Linux
namespaces.  Before every execution the chosen executor runs a probe that
tries to read an undeclared file, reach a socket on the host and signal a
host process.  A guarantee counts as enforced only if its attempt failed
inside the executor and succeeded outside it.  If a required guarantee is not
enforced the result is ``unavailable`` and the command is not started.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping, Protocol, Sequence

from ..contracts import (
    Actor, Binding, Capability, CapabilityReport, Digest, Receipt, canonical_json, digest_bytes, digest_file, digest_json,
    parse_digest, portable_path, utc_timestamp, validate_id, write_receipt,
)
from ..pipeline.models import confined_path
from ..publish import publish_files, staging_path
from ._store import load_json
from .access import Principal, require
from .signing import SigningUnavailable, sign, verify

GUARANTEES = ("filesystem", "network", "processes")
RECEIPT_KIND = "execution.run"
CI_SCHEMA = "docforge.ci.execution.v1"
CI_NAMESPACE = "docforge-ci-receipt"
_TAIL = 64 * 1024
_PROBE_TIMEOUT = 30


@dataclass(frozen=True)
class ExecutionRequest:
    """One external command with the files it may read and the files it must write."""

    id: str
    argv: tuple[str, ...]
    inputs: Mapping[str, Digest]
    outputs: tuple[str, ...]
    require: frozenset[str] = frozenset()
    timeout: float = 600

    def __post_init__(self) -> None:
        validate_id(self.id, label="execution id")
        if not self.argv or not all(isinstance(item, str) and item and "\x00" not in item for item in self.argv):
            raise ValueError("argv must be a non-empty list of non-empty strings")
        inputs = {portable_path(path): parse_digest(value) for path, value in self.inputs.items()}
        outputs = tuple(portable_path(path) for path in self.outputs)
        folded = [path.casefold() for path in (*inputs, *outputs)]
        if not outputs or len(set(folded)) != len(folded):
            raise ValueError("declare at least one output; inputs and outputs must be distinct files")
        if unknown := set(self.require) - set(GUARANTEES):
            raise ValueError(f"unknown isolation guarantee: {', '.join(sorted(unknown))}")
        if self.timeout <= 0:
            raise ValueError("timeout must be positive")
        object.__setattr__(self, "inputs", inputs)
        object.__setattr__(self, "outputs", outputs)
        object.__setattr__(self, "require", frozenset(self.require))

    @property
    def digest(self) -> Digest:
        return digest_json({"id": self.id, "argv": list(self.argv), "inputs": dict(self.inputs),
                            "outputs": list(self.outputs), "require": sorted(self.require)})


def execution_request(
    workspace: Path | str, id: str, argv: Sequence[str], inputs: Sequence[str], outputs: Sequence[str], *,
    require: Sequence[str] = (), timeout: float = 600,
) -> ExecutionRequest:
    """Build a request whose input digests are the current workspace bytes."""

    root = Path(workspace)
    pins = {path: digest_file(confined_path(root, path, allow_missing=False)) for path in inputs}
    return ExecutionRequest(id, tuple(argv), pins, tuple(outputs), frozenset(require), timeout)


class Executor(Protocol):
    name: str

    def command(self, argv: Sequence[str], stage: Path) -> list[str]:
        """The host command that runs *argv* with *stage* as its working directory."""
        ...


@dataclass(frozen=True)
class StagedExecutor:
    """Portable directory separation.  This is not isolation: the command keeps the user's full access."""

    name: str = "staged"

    def command(self, argv: Sequence[str], stage: Path) -> list[str]:
        return list(argv)


def python_runtime() -> tuple[Path, ...]:
    """Directories the running Python needs, for an isolating executor's read-only mounts."""

    roots = {Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(), Path(sys.executable).resolve().parent.parent}
    return tuple(sorted(path for path in roots if path != Path("/") and not path.is_relative_to("/usr")))


_SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/alternatives")


@dataclass(frozen=True)
class BubblewrapExecutor:
    """Linux namespaces through ``bwrap``: system files read-only, only the stage writable, no network."""

    runtime: tuple[Path, ...] = field(default_factory=python_runtime)
    name: str = "bubblewrap"

    def command(self, argv: Sequence[str], stage: Path) -> list[str]:
        tool = shutil.which("bwrap")
        if tool is None:
            raise FileNotFoundError("bwrap")
        mounts: list[str] = []
        for path in _SYSTEM:
            if os.path.islink(path):
                mounts += ["--symlink", os.readlink(path), path]
            elif os.path.exists(path):
                mounts += ["--ro-bind", path, path]
        for path in self.runtime:
            mounts += ["--ro-bind", str(path), str(path)]
        return [tool, "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL", *mounts, "--proc", "/proc",
                "--dev", "/dev", "--tmpfs", "/tmp", "--bind", str(stage), "/work", "--chdir", "/work", "--", *argv]


# Builds a private root from read-only binds, pivots into it, detaches the old
# root and drops every capability before the command starts.
_UNSHARE_SCRIPT = r"""
set -e
stage=$1; shift
count=$1; shift
mount --make-rprivate /
root=$stage/../root
mount -t tmpfs -o mode=755 tmpfs "$root"
bind() {
  if [ -L "$1" ]; then mkdir -p "$root${1%/*}"; cp -P "$1" "$root$1"; return; fi
  [ -e "$1" ] || return 0
  if [ -d "$1" ]; then mkdir -p "$root$1"; else mkdir -p "$root${1%/*}"; : > "$root$1"; fi
  mount --bind "$1" "$root$1"
  mount -o remount,bind,ro,nosuid,nodev "$root$1"
}
while [ "$count" -gt 0 ]; do bind "$1"; shift; count=$((count - 1)); done
mkdir -p "$root/proc" "$root/dev" "$root/tmp" "$root/work" "$root/.old"
mount -t proc proc "$root/proc"
for node in null zero urandom random; do : > "$root/dev/$node"; mount --bind "/dev/$node" "$root/dev/$node"; done
mount --bind "$stage" "$root/work"
mount -t tmpfs -o mode=1777,nosuid,nodev tmpfs "$root/tmp"
cd "$root"
pivot_root . .old
cd /work
umount -l /.old
rmdir /.old
mount -o remount,bind,ro /
exec setpriv --no-new-privs --bounding-set=-all --inh-caps=-all --ambient-caps=-all -- "$@"
"""


@dataclass(frozen=True)
class UnshareExecutor:
    """The same restrictions with the util-linux tools ``unshare``, ``pivot_root`` and ``setpriv``."""

    runtime: tuple[Path, ...] = field(default_factory=python_runtime)
    name: str = "unshare"

    def command(self, argv: Sequence[str], stage: Path) -> list[str]:
        for name in ("unshare", "setpriv", "mount", "pivot_root", "umount"):
            if shutil.which(name, path=_path()) is None:
                raise FileNotFoundError(name)
        binds = [*_SYSTEM, *map(str, self.runtime)]
        (stage.parent / "root").mkdir(exist_ok=True)
        return [str(shutil.which("unshare", path=_path())), "--user", "--map-root-user", "--mount", "--pid", "--net", "--ipc",
                "--uts", "--fork", "--kill-child", "--", "/bin/sh", "-c", _UNSHARE_SCRIPT, "docforge-unshare", str(stage),
                str(len(binds)), *binds, *argv]


def _path() -> str:
    return os.pathsep.join(filter(None, (os.environ.get("PATH", os.defpath), "/usr/sbin", "/sbin"))) \
        if os.name == "posix" else os.environ.get("PATH", os.defpath)


def _environment(stage: Path) -> dict[str, str]:
    """A fixed environment, so credentials in the caller's variables are not handed on."""

    values = {"PATH": _path(), "HOME": str(stage), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    values.update({key: os.environ[key] for key in ("SYSTEMROOT", "COMSPEC", "PATHEXT") if key in os.environ})
    return values


@dataclass(frozen=True)
class _Process:
    returncode: int | None
    stdout: bytes
    stderr: bytes


def _run(command: Sequence[str], stage: Path, timeout: float) -> _Process:
    """Run to completion with output in files; a timeout kills the whole process group."""

    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(command, cwd=stage, env=_environment(stage), stdin=subprocess.DEVNULL, stdout=out,
                                   stderr=err, start_new_session=os.name == "posix")
        try:
            code: int | None = process.wait(timeout)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)  # also ends children left in the background
                except (ProcessLookupError, PermissionError):
                    pass
            elif process.poll() is None:
                process.kill()
            process.wait()
        tails = []
        for stream in (out, err):
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - _TAIL))
            tails.append(stream.read())
    return _Process(code, tails[0], tails[1])


@contextmanager
def _scratch() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="docforge-exec-", ignore_cleanup_errors=True) as folder:
        stage = Path(folder).resolve() / "work"
        stage.mkdir()
        yield stage


# Signal 0 only asks whether the host process can be reached.
_PROBE = """
import json, os, socket, sys
secret, port, pid = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
found = {}
def attempt(name, action):
    try:
        action(); found[name] = True
    except Exception: found.setdefault(name, False)
attempt("read", lambda: open(secret).read())
attempt("write", lambda: open(secret + ".w", "w").close())
attempt("connect", lambda: socket.create_connection(("127.0.0.1", port), 5).close())
attempt("signal", lambda: os.kill(pid, 0))
print(json.dumps(found))
"""

def _attempts(executor: Executor, secret: Path, port: int, pid: int) -> dict[str, bool] | None:
    with _scratch() as stage:
        try:
            command = executor.command([sys.executable, "-I", "-c", _PROBE, str(secret), str(port), str(pid)], stage)
            done = _run(command, stage, _PROBE_TIMEOUT)
        except OSError:
            return None
    try:
        found = json.loads(done.stdout)
    except ValueError:
        return None
    return found if done.returncode == 0 and found.keys() == {"read", "write", "connect", "signal"} else None


def probe(executor: Executor) -> CapabilityReport:
    """Try to break each guarantee now and report what was actually blocked."""

    with tempfile.TemporaryDirectory(prefix="docforge-probe-") as folder, socket.socket() as listener:
        secret = Path(folder).resolve() / "undeclared"
        secret.write_text("undeclared", encoding="ascii")
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        port = listener.getsockname()[1]
        sleeper = subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            control = _attempts(StagedExecutor(), secret, port, sleeper.pid)
            inside = control if isinstance(executor, StagedExecutor) else _attempts(executor, secret, port, sleeper.pid)
        finally:
            sleeper.kill()
            sleeper.communicate()
    checks = {"filesystem": ("read", "write"), "network": ("connect",), "processes": ("signal",)}
    items = []
    for name in GUARANTEES:
        if inside is None:
            items.append(Capability(name, "unavailable", "the executor could not run its probe on this machine"))
        elif control is None or not all(control[key] for key in checks[name]):
            items.append(Capability(name, "unavailable", "the probe cannot tell: its attempt also fails without the executor"))
        elif any(inside[key] for key in checks[name]):
            items.append(Capability(name, "unsupported", "the probe got through; nothing is restricted"))
        else:
            items.append(Capability(name, "supported", "the probe was blocked at run time"))
    return CapabilityReport(subject=f"executor-{executor.name}", capabilities=tuple(items))


def select_executor() -> Executor:
    """The first isolating executor whose probe enforces every guarantee, else the staged one."""

    for executor in (BubblewrapExecutor(), UnshareExecutor()):
        if all(item.status == "supported" for item in probe(executor).capabilities):
            return executor
    return StagedExecutor()


@dataclass(frozen=True)
class ExecutionResult:
    """``status`` is ``pass``, ``fail`` or ``unavailable``; only ``pass`` has published outputs."""

    status: str
    reason: str
    receipt: Receipt
    capabilities: CapabilityReport
    stdout: str = ""
    stderr: str = ""


def _ref(path: str) -> str:
    return f"data:file-{digest_bytes(path.encode('utf-8'))[7:39]}"


def _receipt(
    request: ExecutionRequest, executor: str, capabilities: CapabilityReport, status: str, reason: str,
    outputs: Mapping[str, Digest], extra: Mapping[str, Any] | None = None, *, evidence: str = "recorded",
) -> Receipt:
    enforced = sorted(item.name for item in capabilities.capabilities if item.status == "supported")
    limits = [reason] if status != "pass" else []
    if missing := sorted(set(GUARANTEES) - set(enforced)):
        limits.append(f"not isolated: {', '.join(missing)}")
    return Receipt(
        kind=RECEIPT_KIND, subject=f"receipt:{request.id}", actor=Actor("tool", f"docforge.executor.{executor}"),
        evidence="unavailable" if status == "unavailable" else evidence,
        status="not_applicable" if status == "unavailable" else status,
        inputs=tuple(Binding("input", _ref(path), value) for path, value in sorted(request.inputs.items())),
        outputs=tuple(Binding("output", _ref(path), value) for path, value in sorted(outputs.items())),
        # The command line can hold private text, so only its digest is kept.
        parameters={"request": request.digest, "argv": digest_json(list(request.argv)), "required": sorted(request.require),
                    "enforced": enforced, "input_paths": sorted(request.inputs), "output_paths": sorted(request.outputs),
                    **(extra or {})},
        limitations=tuple(limits), created_at=utc_timestamp(),
    )


def _authorize(principal: Principal, workspace: Path, request: ExecutionRequest) -> None:
    from .export import protected_data

    require(principal, "execute", f"execution:{request.id}")
    data = protected_data(workspace)
    owners = {path.casefold(): id for id, paths in data.artifacts.items() for path in paths}
    hidden = {path.casefold() for path in (*data.other_paths, *data.index_paths)}
    for path in request.inputs:
        if (id := owners.get(path.casefold())) is not None:
            require(principal, "protected-data", f"data:{id}")
        elif path.casefold() in hidden:
            require(principal, "protected-data", "*")


def execute(
    executor: Executor, workspace: Path | str, request: ExecutionRequest, *, receipt_path: str,
    principal: Principal | None = None, overwrite: bool = False,
) -> ExecutionResult:
    """Run *request*, publish its declared outputs into the workspace and write a receipt.

    With *principal* the caller needs ``execute`` and, for every registered
    data file among the inputs, ``protected-data``.
    """

    root = Path(workspace).resolve()
    receipt_path = portable_path(receipt_path)
    if receipt_path in (*request.inputs, *request.outputs):
        raise ValueError("the receipt must be a separate file")
    if principal is not None:
        _authorize(principal, root, request)
    destinations = {path: confined_path(root, path) for path in request.outputs}
    if not overwrite and (taken := [path for path in (*request.outputs, receipt_path) if confined_path(root, path).exists()]):
        raise FileExistsError(f"execution would replace {', '.join(taken)}")

    def finish(status: str, reason: str, outputs: Mapping[str, Digest], done: _Process | None = None) -> ExecutionResult:
        extra = {} if done is None else {"exit_code": done.returncode}
        receipt = _receipt(request, executor.name, capabilities, status, reason, outputs, extra)
        write_receipt(receipt, root, receipt_path, overwrite=overwrite)
        text = ("", "") if done is None else tuple(item.decode("utf-8", "replace") for item in (done.stdout, done.stderr))
        return ExecutionResult(status, reason, receipt, capabilities, *text)

    capabilities = probe(executor)
    missing = sorted(name for name in request.require if capabilities.get(name).status != "supported")
    if missing:
        return finish("unavailable", f"required isolation is not enforced here: {', '.join(missing)}", {})
    staged: list[tuple[Path, Path]] = []
    with _scratch() as stage:
        for path, expected in request.inputs.items():
            payload = confined_path(root, path, allow_missing=False).read_bytes()
            if digest_bytes(payload) != expected:
                return finish("fail", f"input {path} changed after the request was made", {})
            target = confined_path(stage, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
        for path in request.outputs:
            confined_path(stage, path).parent.mkdir(parents=True, exist_ok=True)
        try:
            done = _run(executor.command(request.argv, stage), stage, request.timeout)
        except OSError as exc:
            return finish("fail", f"the command could not be started: {type(exc).__name__}", {})
        if done.returncode is None:
            return finish("fail", "the command exceeded its time limit", {}, done)
        if done.returncode:
            return finish("fail", f"the command exited with code {done.returncode}", {}, done)
        outputs = {}
        try:
            for path, destination in destinations.items():
                try:
                    produced = confined_path(stage, path, allow_missing=False)  # refuses a planted link
                    if not produced.is_file():
                        raise ValueError
                except (OSError, ValueError):
                    return finish("fail", f"declared output {path} is missing or not a regular file", {}, done)
                local = staging_path(destination)
                staged.append((local, destination))
                shutil.copyfile(produced, local, follow_symlinks=False)
                outputs[path] = digest_file(local)
            publish_files(staged, overwrite=overwrite)
        finally:
            for local, _ in staged:
                local.unlink(missing_ok=True)
        return finish("pass", "", outputs, done)


@dataclass(frozen=True)
class CIExecutor:
    """Describes a CI system whose signed receipts are accepted for named guarantees.

    The guarantees are the operator's statement about that CI system.  They
    are not probed from here; the signature shows who made the receipt.
    """

    name: str
    signer: str
    keys: tuple[str, ...]
    guarantees: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        validate_id(self.name, label="CI executor name")
        if unknown := set(self.guarantees) - set(GUARANTEES):
            raise ValueError(f"unknown isolation guarantee: {', '.join(sorted(unknown))}")


def write_ci_bundle(receipt: Receipt, key_file: Path | str, run: str) -> bytes:
    """In CI: sign the receipt of a finished execution so it can be imported elsewhere."""

    statement = {"schema": CI_SCHEMA, "run": run, "receipt": receipt.to_dict()}
    signature = sign(canonical_json(statement).encode("utf-8"), key_file, CI_NAMESPACE)
    return (json.dumps({"statement": statement, "signature": signature}, indent=2, sort_keys=True) + "\n").encode("utf-8")


def import_ci_receipt(
    ci: CIExecutor, workspace: Path | str, request: ExecutionRequest, bundle: bytes, *, receipt_path: str,
) -> ExecutionResult:
    """Accept a CI result only for the exact request, current inputs and the output files present now."""

    root = Path(workspace).resolve()
    outputs: dict[str, Digest] = {}
    verified = False

    def finish(status: str, reason: str, extra: Mapping[str, Any] | None = None) -> ExecutionResult:
        items = tuple(Capability(
            name, "supported" if verified and name in ci.guarantees else "unavailable",
            "stated by the operator for this CI system; not probed here",
        ) for name in GUARANTEES)
        report = CapabilityReport(subject=f"executor-{ci.name}", capabilities=items)
        receipt = _receipt(request, ci.name, report, status, reason, outputs if status == "pass" else {}, extra,
                           evidence="imported")
        if status == "pass":
            write_receipt(receipt, root, receipt_path)
        return ExecutionResult(status, reason, receipt, report)

    value = load_json(bundle, "CI bundle")
    statement, signature = value.get("statement"), value.get("signature")
    if not isinstance(statement, dict) or statement.keys() != {"schema", "run", "receipt"} or statement["schema"] != CI_SCHEMA:
        raise ValueError("CI bundle has an unsupported format")
    try:
        verified = verify(canonical_json(statement).encode("utf-8"), signature, ci.signer, ci.keys, CI_NAMESPACE)
    except SigningUnavailable as exc:
        return finish("unavailable", str(exc))
    if not verified:
        return finish("fail", "the CI receipt signature does not verify")
    receipt = Receipt.from_dict(statement["receipt"])
    if receipt.kind != RECEIPT_KIND or receipt.status != "pass" or receipt.evidence != "recorded":
        return finish("fail", "the CI receipt does not record a passed execution")
    if receipt.parameters.get("request") != request.digest:
        return finish("fail", "the CI receipt is for another request or other inputs")
    bound = {(item.ref, item.digest) for item in receipt.inputs}
    for path, expected in request.inputs.items():
        try:
            current = digest_file(confined_path(root, path, allow_missing=False))
        except (OSError, ValueError):
            current = ""
        if current != expected or (_ref(path), expected) not in bound:
            return finish("fail", f"input {path} is not the version the CI run used")
    produced = {item.ref: item.digest for item in receipt.outputs}
    for path in request.outputs:
        try:
            outputs[path] = digest_file(confined_path(root, path, allow_missing=False))
        except (OSError, ValueError):
            return finish("fail", f"output {path} is missing from the workspace")
        if outputs[path] != produced.get(_ref(path)):
            return finish("fail", f"output {path} is not the file the CI run produced")
    if missing := sorted(set(request.require) - set(ci.guarantees)):
        return finish("unavailable", f"this CI executor does not provide: {', '.join(missing)}")
    return finish("pass", "", {"ci_run": digest_json(statement["run"]), "ci_receipt": receipt.digest})


__all__ = [
    "GUARANTEES", "BubblewrapExecutor", "CIExecutor", "ExecutionRequest", "ExecutionResult", "Executor", "StagedExecutor",
    "UnshareExecutor", "execute", "execution_request", "import_ci_receipt", "probe", "python_runtime", "select_executor",
    "write_ci_bundle",
]
