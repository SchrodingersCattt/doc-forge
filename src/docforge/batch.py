"""Run many saved figure exports and compile targets in one call, each isolated from the others.

The file ``docforge.batch.v1`` lists jobs. Each one goes through the same
service as its single command, so publication stays atomic for each job: a job
that fails leaves its previous output in place and the other jobs still run.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contracts import portable_path, validate_id
from .data.errors import loads_strict
from .html.metadata import is_path_text
from .pipeline.models import confined_path


BATCH_SCHEMA = "docforge.batch.v1"
MAX_JOBS = 1_000
MAX_WORKERS = 16
_FIELDS = {
    "figure": {"id", "kind", "figure", "output", "format"},
    "compile": {"id", "kind", "targets", "output", "formats", "profile"},
}


@dataclass(frozen=True)
class BatchJob:
    """One figure export or one compile request. ``output`` is a file for a figure and a directory for a compile."""

    id: str
    kind: str
    output: str
    figure: str = ""
    format: str = ""
    targets: tuple[str, ...] = ()
    formats: tuple[str, ...] = ()
    profile: str | None = None

    @classmethod
    def from_dict(cls, value: Any) -> BatchJob:
        if not isinstance(value, Mapping) or value.get("kind") not in _FIELDS:
            raise ValueError("a batch job needs kind 'figure' or 'compile'")
        kind = value["kind"]
        id = validate_id(value.get("id"), label="batch job id")
        if unknown := sorted(set(map(str, value)) - _FIELDS[kind]):
            raise ValueError(f"batch job {id} has unknown fields: {', '.join(unknown)}")
        if not isinstance(value.get("output"), str):
            raise ValueError(f"batch job {id} needs an output path")
        output = portable_path(value["output"], label=f"batch job {id} output")
        if output == ".":
            raise ValueError(f"batch job {id} output must be below the workspace")
        if kind == "figure":
            if not isinstance(value.get("figure"), str):
                raise ValueError(f"batch job {id} needs a figure id or declaration path")
            suffix = Path(output).suffix.lower().removeprefix(".")
            format = value.get("format", "html" if suffix == "htm" else suffix)
            if format not in {"html", "png", "svg", "pdf"}:
                raise ValueError(f"batch job {id} needs a html, png, svg or pdf output")
            return cls(id, kind, output, figure=value["figure"], format=format)
        lists = {}
        for name in ("targets", "formats"):
            items = value.get(name, [])
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise ValueError(f"batch job {id} {name} must be a list of strings")
            lists[name] = tuple(items)
        profile = value.get("profile")
        if profile is not None and not isinstance(profile, str):
            raise ValueError(f"batch job {id} profile must be text")
        return cls(id, kind, output, profile=profile, **lists)

    @property
    def writes(self) -> tuple[str, ...]:
        """Every path this job can replace, so two jobs never share one."""

        if self.kind == "figure":
            return self.output, self.output + ".receipt.json", self.output + ".usage.json"
        return self.output, self.output + ".previous"


@dataclass(frozen=True)
class JobResult:
    id: str
    kind: str
    status: str
    detail: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "status": self.status, **self.detail}


@dataclass(frozen=True)
class BatchResult:
    """Results in declaration order, whatever order the jobs finished in."""

    jobs: tuple[JobResult, ...]

    @property
    def success(self) -> bool:
        return all(job.status == "pass" for job in self.jobs)

    def to_dict(self) -> dict[str, Any]:
        passed = sum(job.status == "pass" for job in self.jobs)
        return {"schema": "docforge.batch-result.v1", "success": self.success, "passed": passed,
                "failed": len(self.jobs) - passed, "jobs": [job.to_dict() for job in self.jobs]}


def load_batch(workspace: str | os.PathLike[str], path: str | os.PathLike[str]) -> tuple[BatchJob, ...]:
    """Read and check the whole batch file before any job runs."""

    record = loads_strict(confined_path(Path(workspace), path, allow_missing=False).read_bytes())
    if not isinstance(record, dict) or record.get("schema") != BATCH_SCHEMA or set(record) != {"schema", "jobs"}:
        raise ValueError(f"a batch file has schema {BATCH_SCHEMA!r} and a jobs list")
    if not isinstance(record["jobs"], list) or not 0 < len(record["jobs"]) <= MAX_JOBS:
        raise ValueError(f"a batch needs 1 to {MAX_JOBS} jobs")
    jobs = tuple(BatchJob.from_dict(item) for item in record["jobs"])
    _check(jobs)
    return jobs


def _check(jobs: tuple[BatchJob, ...]) -> None:
    if len({job.id for job in jobs}) != len(jobs):
        raise ValueError("batch job ids must be unique")
    # A case-insensitive file system would merge names that differ in case only.
    claimed: dict[str, str] = {}
    for job in jobs:
        for path in job.writes:
            if (other := claimed.setdefault(path.casefold(), job.id)) != job.id:
                raise ValueError(f"batch jobs {other} and {job.id} write the same output {path!r}")
    for path, owner in claimed.items():
        pieces = path.split("/")
        for end in range(1, len(pieces)):
            other = claimed.get("/".join(pieces[:end]), owner)
            if other != owner:
                raise ValueError(f"the output of batch job {owner} is inside the output of {other}")


def _figure(root: Path, job: BatchJob, registry: str, lock: str) -> dict[str, Any]:
    from .figures import load_figure, render_figure, resolve_figure, write_figure

    source = job.figure if job.figure.lower().endswith(".json") else f"figures/{validate_id(job.figure)}.json"
    spec = load_figure(confined_path(root, source, allow_missing=False))
    figure = resolve_figure(spec, workspace=root, lock=lock, registry=registry)
    output = confined_path(root, job.output)
    _check_replaceable(output)
    written = write_figure(render_figure(figure, format=job.format), output, force=True)
    return {"figure": str(figure.ref), "output": job.output, "digest": written.digest}


def _check_replaceable(path: Path) -> None:
    """Replace only an unmodified earlier export, never an input or an edited file."""

    from .contracts import Receipt, digest_bytes

    if not os.path.lexists(path):
        return
    try:
        receipt = Receipt.from_dict(loads_strict(path.with_name(path.name + ".receipt.json").read_bytes()))
        known = receipt.kind == "figure.render" and digest_bytes(path.read_bytes()) in {item.digest for item in receipt.outputs}
    except (OSError, KeyError, TypeError, ValueError):
        known = False
    if not known:
        raise ValueError(f"{path.name} exists and is not an unmodified docforge figure export; it was left as it is")


def _compile(root: Path, job: BatchJob, spec: Any, strict: bool) -> dict[str, Any]:
    from .compile import BuildRequest, compile_targets

    request = BuildRequest(targets=job.targets, formats=job.formats or None, profile=job.profile, strict=strict)
    result = compile_targets(root, spec, request, output_dir=confined_path(root, job.output))
    detail: dict[str, Any] = {"output": job.output, "run_id": result.pipeline.run_id,
                              "publication_status": result.pipeline.publication_status}
    if not result.success:
        errors = [item.message for item in result.pipeline.diagnostics if item.severity == "error"]
        raise _JobFailed(errors[0] if errors else "the compile pipeline failed", detail)
    detail["artifacts"] = [{"path": item.path, "sha256": item.sha256} for item in result.pipeline.artifacts]
    return detail


class _JobFailed(RuntimeError):
    def __init__(self, message: str, detail: Mapping[str, Any]) -> None:
        super().__init__(message)
        self.detail = detail


def _message(error: BaseException, root: Path) -> str:
    text = str(error) or type(error).__name__
    for spelling in {str(root), root.as_posix()}:
        text = text.replace(spelling + os.sep, "").replace(spelling + "/", "").replace(spelling, "<workspace>")
    return f"{type(error).__name__} (the message names a machine path and is withheld)" if is_path_text(text) else text


def run_batch(
    workspace: str | os.PathLike[str], jobs: tuple[BatchJob, ...], *, spec: str | os.PathLike[str] | None = None,
    registry: str = "docforge.data.json", lock: str = "docforge.data.lock.json", workers: int = 1, strict: bool = False,
    on_result: Callable[[JobResult], None] | None = None,
) -> BatchResult:
    """Run *jobs* with at most *workers* at a time and report each of them.

    Figure exports run in parallel. Compile jobs run one after another once
    the figures are finished: renderers and the publication directory checks
    were not designed to run side by side in one process.
    """

    if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
        raise ValueError(f"workers must be between 1 and {MAX_WORKERS}")
    jobs = tuple(jobs)
    _check(jobs)
    root = Path(workspace).resolve(strict=True)
    loaded = None
    if any(job.kind == "compile" for job in jobs):
        from .compile import load_spec

        loaded = load_spec(root, spec)

    def run(job: BatchJob) -> JobResult:
        try:
            detail = _figure(root, job, registry, lock) if job.kind == "figure" else _compile(root, job, loaded, strict)
            result = JobResult(job.id, job.kind, "pass", detail)
        except Exception as error:  # noqa: BLE001 - one job's failure is that job's result
            detail = dict(error.detail) if isinstance(error, _JobFailed) else {"output": job.output}
            result = JobResult(job.id, job.kind, "fail", {**detail, "error": _message(error, root)})
        if on_result is not None:
            on_result(result)
        return result

    results: dict[str, JobResult] = {}
    figures = [job for job in jobs if job.kind == "figure"]
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="docforge-batch") as pool:
        results.update((result.id, result) for result in pool.map(run, figures))
    for job in jobs:
        if job.kind == "compile":
            results[job.id] = run(job)
    return BatchResult(tuple(results[job.id] for job in jobs))


__all__ = ["BATCH_SCHEMA", "BatchJob", "BatchResult", "JobResult", "load_batch", "run_batch"]
