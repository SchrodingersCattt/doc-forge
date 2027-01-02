"""The workbench operations as Python methods returning JSON data.

Each method loads the current declarations and calls the existing compiler,
figure, data, audit and argument services.  Opening, inspecting or previewing
reads files and renders; only ``save_*`` writes a source and only ``build``
writes a publication.  No method runs a consumer script or a shell command.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Mapping

from ..contracts import digest_bytes, digest_file, portable_path
from ..pipeline.models import DocumentSpec, PipelineSpec, confined_path
from .configs import form
from .sources import (
    Conflict, WorkbenchError, anchors_lost, decode, describe_blocks, find_block, match_newlines, replace_bytes,
)

_TEXT_SUFFIXES = frozenset({".md", ".markdown", ".tex", ".bib"})
_MEDIA = {".html": "text/html; charset=utf-8", ".pdf": "application/pdf", ".png": "image/png",
          ".svg": "image/svg+xml", ".json": "application/json",
          ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
SURFACES = ("documents", "figures", "data", "audit", "claims", "configs", "builds")


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise WorkbenchError("request.invalid", f"{label} must be text")
    return value


class Workbench:
    """Operations on one local workspace.  ``spec`` is workspace-relative; by default it is discovered."""

    def __init__(self, root: Path | str, *, spec: str | None = None) -> None:
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("the workbench root must be a directory")
        self.spec_path = None if spec is None else portable_path(spec)
        self.output = self.root / "dist"
        self._write_lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._last_build: dict[str, Any] | None = None

    # -- declarations -------------------------------------------------

    def spec(self) -> PipelineSpec:
        from ..compile import load_spec

        path = None if self.spec_path is None else confined_path(self.root, self.spec_path, allow_missing=False)
        return load_spec(self.root, path)

    @staticmethod
    def _source(document: DocumentSpec):
        from ..compile import SOURCE_FORMATS, DocumentSource

        if document.source.get("format") not in SOURCE_FORMATS:
            return None
        return DocumentSource.from_mapping(document.id, document.source)

    def _sources(self, spec: PipelineSpec) -> dict[str, list[dict[str, str]]]:
        """The editable text files of each target; nothing else can be read or saved as a source."""

        found: dict[str, list[dict[str, str]]] = {}
        for document in spec.documents:
            source = self._source(document)
            entries: list[dict[str, str]] = []
            if source is not None:
                entries = [{"role": role, "path": path} for role, path in source.files()]
                entries += [{"role": role, "path": path} for role, path in (("si", source.si), ("bib", source.bib)) if path]
                entries += [{"role": "resource", "path": path} for path in source.resources
                            if Path(path).suffix.casefold() in _TEXT_SUFFIXES]
            found[document.id] = entries
        return found

    def _source_path(self, path: Any) -> tuple[str, Path]:
        name = portable_path(_text(path, "path"))
        declared = {item["path"] for entries in self._sources(self.spec()).values() for item in entries}
        if name not in declared:
            raise WorkbenchError("source.undeclared", f"{name} is not a declared document source", status=404)
        location = confined_path(self.root, name, allow_missing=False)
        if not location.is_file():
            raise WorkbenchError("source.missing", f"{name} is not a regular file", status=404)
        return name, location

    def overview(self) -> dict[str, Any]:
        spec = self.spec()
        return {"root": self.root.name, "surfaces": [*SURFACES, "changes"], "scientific": "scientific" in spec.policy,
                "changes": self.changes()["state"]}

    # -- documents ----------------------------------------------------

    def documents(self) -> dict[str, Any]:
        spec = self.spec()
        sources = self._sources(spec)
        return {"documents": [
            {"id": item.id, "outputs": list(item.outputs), "depends_on": list(item.depends_on), "sources": sources[item.id]}
            for item in spec.documents
        ]}

    def read_source(self, path: str) -> dict[str, Any]:
        name, location = self._source_path(path)
        payload = location.read_bytes()
        text = decode(payload, name)
        return {"path": name, "digest": digest_bytes(payload), "text": text, "blocks": describe_blocks(text)}

    def save_source(self, path: str, base_digest: str, text: str, *, allow_detach: bool = False) -> dict[str, Any]:
        """Replace a source if it still has *base_digest*; otherwise report both versions."""

        name, location = self._source_path(path)
        text = _text(text, "text")
        with self._write_lock:
            payload = location.read_bytes()
            current = decode(payload, name)
            digest = digest_bytes(payload)
            if digest != base_digest:
                raise Conflict("source.stale", "the file changed after it was opened", path=name,
                               base_digest=base_digest, current_digest=digest, current_text=current, submitted_text=text)
            return self._write_source(name, location, digest, current, text, allow_detach)

    def patch_block(
        self, path: str, anchor: str, block_digest: str, text: str, *, allow_detach: bool = False,
    ) -> dict[str, Any]:
        """Replace one anchored block.  Edits elsewhere in the file since it was read do not matter."""

        name, location = self._source_path(path)
        text = _text(text, "text").strip("\r\n")
        with self._write_lock:
            payload = location.read_bytes()
            current = decode(payload, name)
            block = find_block(current, anchor)
            if block.digest != block_digest:
                raise Conflict("anchor.changed", "the anchored block changed after it was read", path=name, anchor=anchor,
                               base_digest=block_digest, current_digest=block.digest, current_text=block.text,
                               submitted_text=text)
            updated = current[:block.start] + match_newlines(text, current) + current[block.end:]
            return self._write_source(name, location, digest_bytes(payload), current, updated, allow_detach)

    def _write_source(
        self, name: str, location: Path, digest: str, before: str, text: str, allow_detach: bool,
    ) -> dict[str, Any]:
        updated = match_newlines(text, before)
        lost = anchors_lost(before, updated)
        if lost and allow_detach is not True:
            raise Conflict("source.detach", "the edit removes anchors or data bindings: " + ", ".join(lost), lost=lost)
        try:
            payload = updated.encode("utf-8")
        except UnicodeEncodeError:
            raise WorkbenchError("source.encoding", "the text is not valid Unicode") from None
        if updated != before:
            replace_bytes(location, payload, base_digest=digest)
        return {"path": name, "digest": digest_bytes(payload), "previous": digest, "changed": updated != before,
                "detached": lost, "blocks": describe_blocks(updated), "text": updated}

    # -- figures ------------------------------------------------------

    def _figure_paths(self, spec: PipelineSpec) -> dict[str, str]:
        found = {}
        if "scientific" in spec.policy:
            from ..workspace.policy import ScientificPolicy

            for target in ScientificPolicy.from_spec(spec).targets.values():
                found.update(target.figures)
        folder = self.root / "figures"
        if folder.is_dir():
            for path in sorted(folder.glob("*.json")):
                name = f"figures/{path.name}"
                if name in found.values() or path.is_symlink() or path.name.endswith((".receipt.json", ".usage.json")):
                    continue
                try:
                    schema = json.loads(path.read_text(encoding="utf-8-sig")).get("schema")
                except (OSError, ValueError, AttributeError):
                    continue
                if schema == "docforge.figure.v1":
                    found.setdefault(path.stem, name)
        return found

    def _figure(self, id: Any):
        from ..figures import FigureSpec

        paths = self._figure_paths(self.spec())
        if not isinstance(id, str) or id not in paths:
            raise WorkbenchError("figure.unknown", "no such saved figure", status=404)
        location = confined_path(self.root, paths[id], allow_missing=False)
        payload = location.read_bytes()
        return paths[id], location, digest_bytes(payload), FigureSpec.from_dict(json.loads(payload.decode("utf-8-sig")))

    def _resolve_figure(self, spec):
        from ..data import load_lock, read_registry
        from ..figures import resolve_figure

        registry, lock = self._data_files()
        if any(panel.kind == "scene" for panel in spec.panels):
            raise WorkbenchError("figure.provider-unavailable",
                                 "a scene panel needs its provider; the workbench does not load provider code", status=422)
        plots = any(panel.dataset for panel in spec.panels)
        return resolve_figure(
            spec, workspace=self.root, registry=read_registry(self.root, registry) if plots else None,
            lock=load_lock(self.root, lock) if plots else None,
        )

    def figures(self) -> dict[str, Any]:
        return {"figures": [{"id": id, "path": path} for id, path in self._figure_paths(self.spec()).items()]}

    def read_figure(self, id: str) -> dict[str, Any]:
        path, _location, digest, spec = self._figure(id)
        return {"id": id, "path": path, "digest": digest, "spec": spec.to_dict()}

    def _edited_figure(self, saved, edited: Any):
        from ..figures import FigureSpec

        spec = FigureSpec.from_dict(edited)
        changed = _scientific_changes(saved.to_dict(), spec.to_dict())
        if changed:
            raise WorkbenchError(
                "figure.not-visual", "only visual settings can be edited here; refused: " + ", ".join(changed),
                status=422, details={"fields": changed},
            )
        return spec

    def save_figure(self, id: str, base_digest: str, spec: Mapping[str, Any]) -> dict[str, Any]:
        """Save visual settings (size, dpi, columns, titles, plot style) of a figure declaration."""

        with self._write_lock:
            path, location, digest, saved = self._figure(id)
            if digest != base_digest:
                raise Conflict("figure.stale", "the figure declaration changed after it was opened", path=path,
                               base_digest=base_digest, current_digest=digest, current_spec=saved.to_dict(), submitted_spec=spec)
            edited = self._edited_figure(saved, spec)
            if edited == saved:
                return {"id": id, "path": path, "digest": digest, "changed": False, "spec": saved.to_dict()}
            payload = (json.dumps(edited.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            replace_bytes(location, payload, base_digest=digest)
        return {"id": id, "path": path, "digest": digest_bytes(payload), "changed": True, "spec": edited.to_dict()}

    def render_figure(
        self, id: str, *, format: str = "svg", spec: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bytes, str]:
        """Render the saved figure, or an unsaved visual edit of it, in memory: ``(record, bytes, type)``."""

        from ..figures import FORMATS, render_figure

        if format not in FORMATS:
            raise WorkbenchError("figure.format", f"figure format must be one of {', '.join(sorted(FORMATS))}")
        _path, _location, digest, saved = self._figure(id)
        figure = self._resolve_figure(saved if spec is None else self._edited_figure(saved, spec))
        artifact = render_figure(figure, format=format)
        record = {
            "id": id, "ref": str(figure.ref), "format": format, "digest": artifact.digest, "base_digest": digest,
            "data": [pin.to_dict() for pin in figure.pins if pin.role != "figure-spec"],
            "capabilities": artifact.receipt.parameters.get("capabilities"), "filename": f"{id}.{format}",
        }
        return record, artifact.payload, _MEDIA["." + format]

    # -- data, audit, claims ------------------------------------------

    def _data_files(self) -> tuple[str, str]:
        spec = self.spec()
        if "scientific" in spec.policy:
            from ..workspace.policy import ScientificPolicy

            policy = ScientificPolicy.from_spec(spec)
            return policy.registry, policy.lock
        return "docforge.data.json", "docforge.data.lock.json"

    def data(self) -> dict[str, Any]:
        from ..data import load_lock, read_registry, verify_lock

        registry_name, lock_name = self._data_files()
        if not confined_path(self.root, registry_name).is_file():
            return {"state": "unavailable", "message": "the workspace has no data registry"}
        report = verify_lock(self.root, read_registry(self.root, registry_name), load_lock(self.root, lock_name))
        return {"state": "available", "current": report.ok, **report.to_dict()}

    def inspect_data(self, ref: str) -> dict[str, Any]:
        """One datum with its upstream trace and everything recorded downstream of it."""

        from ..arguments import to_usage_records
        from ..data import DataError, DataResolver, UsageRecord, impact, load_lock, read_registry, trace

        registry_name, lock_name = self._data_files()
        registry = read_registry(self.root, registry_name)
        ref = _text(ref, "ref")
        usage: list[UsageRecord] = []
        problems: list[str] = []
        spec = self.spec()
        for id in self._figure_paths(spec):
            try:
                usage.extend(self._resolve_figure(self._figure(id)[3]).usage.records)
            except (WorkbenchError, ValueError, OSError) as error:
                problems.append(self.clean(f"figure {id}: {error}"))
        graph = self._graph(spec)
        if graph is not None:
            usage.extend(UsageRecord.from_dict(item) for item in to_usage_records(graph))
        if "scientific" in spec.policy:
            try:
                plan = self.plan({})
                known = set(usage)
                for projection in plan.scientific.targets.values():
                    for item in projection.usage:
                        record = UsageRecord.from_dict(item)
                        if record not in known:
                            known.add(record)
                            usage.append(record)
            except (ValueError, OSError, RuntimeError) as error:
                problems.append(self.clean(f"documents: {error}"))
        try:
            datum: dict[str, Any] = DataResolver(self.root, registry, load_lock(self.root, lock_name)).resolve(ref).to_inspection()
        except DataError as error:
            datum = {"state": "unavailable", "code": error.code, "message": self.clean(str(error))}
        return {"ref": ref, "datum": datum, "trace": trace(self.root, registry, ref).to_dict(),
                "impact": impact(self.root, registry, ref, usage).to_dict(), "incomplete": problems}

    def audit(self) -> dict[str, Any]:
        """Evaluate recorded receipts; missing checks are listed, never run."""

        from ..obligations import CheckRegistry, evaluate, gate_report, plan
        from ..workspace import load_workspace_audit
        from ..workspace.policy import ScientificPolicy

        spec = self.spec()
        if "scientific" not in spec.policy or ScientificPolicy.from_spec(spec).audit is None:
            return {"state": "unavailable", "message": "the pipeline specification declares no scientific audit"}
        audit = load_workspace_audit(self.root, spec)
        state = evaluate(audit.policy, audit.resolver, audit.store, registry=CheckRegistry())
        return {"state": "available", "status": state.to_dict(), "plan": plan(audit.policy, state).to_dict(),
                "gate": gate_report(audit.policy, state, mode="strict").to_dict()}

    def _graph(self, spec: PipelineSpec):
        from ..arguments import DEFAULT_GRAPH_NAME, load_graph

        name = None
        if "scientific" in spec.policy:
            from ..workspace.policy import ScientificPolicy

            name = ScientificPolicy.from_spec(spec).arguments
        name = name or DEFAULT_GRAPH_NAME
        return load_graph(self.root, name) if confined_path(self.root, name).is_file() else None

    def claims(self) -> dict[str, Any]:
        """Claims, relations, evidence freshness, review state and anchor diagnostics."""

        from ..arguments import assess_claims, check_arguments, read_sources
        from ..contracts import parse_ref
        from ..data import DataError, DataResolver, load_lock, read_registry

        spec = self.spec()
        graph = self._graph(spec)
        if graph is None:
            return {"state": "unavailable", "message": "the workspace has no argument graph"}
        versions: dict[str, str] = {}
        registry_name, lock_name = self._data_files()
        resolver = None
        if confined_path(self.root, registry_name).is_file():
            registry = read_registry(self.root, registry_name)
            resolver = DataResolver(self.root, registry, load_lock(self.root, lock_name))
        figures: dict[str, Any] = {}
        for text in sorted({item.ref for claim in graph.claims for item in claim.evidence}):
            ref = parse_ref(text)
            try:
                if ref.kind == "data" and resolver is not None:
                    artifact = registry.get(ref.id)
                    datum = resolver.resolve_table(ref) if artifact.format == "table" and not ref.selector else resolver.resolve(ref)
                    versions[text] = datum.version
                elif ref.kind == "figure" and not ref.selector:
                    if ref.id not in figures:
                        figures[ref.id] = self._resolve_figure(self._figure(ref.id)[3])
                    if not ref.part or any(panel.id == ref.part for panel in figures[ref.id].spec.panels):
                        versions[text] = figures[ref.id].version
            except (DataError, WorkbenchError, ValueError, OSError):
                continue  # The assessment reports evidence without a current version as unknown.
        single = {}
        for document in spec.documents:
            source = self._source(document)
            if source is not None and len(source.files()) == 1:
                single[document.id] = source.files()[0][1]
        report = check_arguments(graph, documents=read_sources(self.root, single) if single else None,
                                 evidence_versions=versions, receipts_root=self.root)
        assessed = assess_claims(graph, evidence_versions=versions, receipts_root=self.root)
        return {"state": "available", "graph": graph.to_dict(), "claims": [item.to_dict() for item in assessed.values()],
                "check": report.to_dict()}

    # -- configs and builds -------------------------------------------

    def _request(self, request: Any):
        from ..compile import BuildRequest

        return BuildRequest.from_dict(request)

    def plan(self, request: Mapping[str, Any]):
        from ..compile import plan_build

        return plan_build(self.spec(), self._request(request), workspace=self.root)

    def configs(self) -> dict[str, Any]:
        """Forms generated from the backend config classes the planner resolves into."""

        from ..compile import CompileSettings, backend_for

        spec = self.spec()
        if "scientific" in spec.policy:
            from ..workspace.backends import register_workspace_backends

            register_workspace_backends()
        settings = CompileSettings.from_policy(spec.policy.get("compile"), documents=[item.id for item in spec.documents])
        forms: dict[str, Any] = {}
        targets = []
        for document in spec.documents:
            source = self._source(document)
            names = []
            for output in document.outputs:
                backend = backend_for(source.format, output) if source is not None else None
                if backend is not None:
                    names.append(backend.name)
                    forms.setdefault(backend.name, form(backend, settings.permitted_overrides))
            targets.append({"id": document.id, "outputs": list(document.outputs), "backends": names})
        return {"targets": targets, "profiles": sorted(settings.profiles), "forms": [forms[name] for name in sorted(forms)]}

    def check_config(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Resolve a structured build request and report the snapshot it would build."""

        plan = self.plan(request)
        return {"snapshot": plan.snapshot.digest, "targets": list(plan.targets), "request": plan.request.to_dict(),
                "builds": [{"target": item.target, "backend": item.backend, "format": item.output_format,
                            "config": item.config.to_manifest()} for item in plan.builds]}

    def release(self) -> dict[str, Any]:
        """The publication on disk, as its manifest records it."""

        manifest = confined_path(self.root, "dist/manifest.json")
        if not manifest.is_file():
            return {"state": "none"}
        value = json.loads(manifest.read_text(encoding="utf-8"))
        snapshots = sorted({stage["provenance"]["compile"]["snapshot"] for stage in value["stages"].values()
                            if "compile" in (stage.get("provenance") or {})})
        return {"state": "published", "run_id": value.get("run_id"), "status": value.get("status"),
                "manifest_digest": digest_file(manifest), "snapshots": snapshots,
                "artifacts": [{key: item.get(key) for key in ("id", "path", "media_type", "size", "sha256")}
                              for item in value["artifacts"]]}

    def builds(self) -> dict[str, Any]:
        return {"release": self.release(), "last": self._last_build, "running": self._build_lock.locked()}

    def build(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Compile through ``run_plan``.  A refused gate leaves the previous publication in place."""

        from ..compile import run_plan

        if not self._build_lock.acquire(blocking=False):
            raise Conflict("build.busy", "a build is already running")
        try:
            plan = self.plan(request)
            before = self.release()
            result = run_plan(plan, self.root, output_dir=self.output)
            after = self.release()
            losses = []
            stages = []
            for name, stage in result.pipeline.stage_results.items():
                record = stage.to_dict()
                compiled = (record.get("provenance") or {}).get("compile", {})
                stages.append({"id": name, "status": record.get("status")})
                for item in (compiled.get("capabilities") or {}).get("capabilities", []):
                    if item["status"] != "supported":
                        losses.append({"stage": name, **item})
                losses += [{"stage": name, "name": "limitation", "status": "declared", "reason": str(item)}
                           for item in compiled.get("limitations", [])]
            diagnostics = [item.to_dict() for item in result.pipeline.diagnostics]
            summary = {
                "success": result.success, "run_id": result.pipeline.run_id, "snapshot": plan.snapshot.digest,
                "publication_status": result.pipeline.publication_status, "stages": stages,
                "diagnostics": json.loads(self.clean_json(diagnostics)), "losses": losses,
                "gate": {"state": "pass" if result.success else "fail",
                         "errors": sum(item.get("severity") == "error" for item in diagnostics),
                         "audit": plan.scientific.to_dict().get("audit") if plan.scientific is not None else None},
                "previous_release_kept": not result.success and before == after and before["state"] == "published",
                "release": after,
            }
            self._last_build = summary
            return summary
        finally:
            self._build_lock.release()

    def artifact(self, id: str) -> tuple[dict[str, Any], bytes, str]:
        """Bytes of one published artifact, checked against the release manifest."""

        found = [item for item in self.release().get("artifacts", []) if item["id"] == id]
        if not found:
            raise WorkbenchError("artifact.unknown", "the current release has no such artifact", status=404)
        item, = found
        payload = confined_path(self.output, item["path"], allow_missing=False).read_bytes()
        digest = digest_bytes(payload)
        if digest.removeprefix("sha256:") != item["sha256"]:
            raise WorkbenchError("artifact.tampered", "the published file differs from its manifest", status=409)
        media = _MEDIA.get(Path(item["path"]).suffix.casefold(), "text/plain; charset=utf-8")
        return {"id": id, "digest": digest, "filename": Path(item["path"]).name}, payload, media

    # -- changes ------------------------------------------------------

    def changes(self) -> dict[str, Any]:
        """List proposals of the optional change store; this page does not decide on them."""

        try:
            from ..changes import ChangeStore
        except ImportError:
            return {"state": "unavailable", "message": "this installation has no change store"}
        entries = []
        for item in ChangeStore(self.root).list():
            entries.append(item.to_dict() if hasattr(item, "to_dict") else {"id": str(item)})
        return {"state": "available", "changes": entries}

    # -- messages -----------------------------------------------------

    def clean(self, text: str) -> str:
        """Remove the absolute workspace path from a message."""

        for form_ in {str(self.root), self.root.as_posix()}:
            text = text.replace(form_ + "/", "").replace(form_ + "\\", "").replace(form_, "<workspace>")
        return text

    def clean_json(self, value: Any) -> str:
        def visit(item: Any) -> Any:
            if isinstance(item, str):
                return self.clean(item)
            if isinstance(item, Mapping):
                return {str(key): visit(entry) for key, entry in item.items()}
            if isinstance(item, (list, tuple)):
                return [visit(entry) for entry in item]
            return item

        return json.dumps(visit(value), ensure_ascii=False, allow_nan=False, default=str)


def _scientific_changes(saved: Mapping[str, Any], edited: Mapping[str, Any]) -> list[str]:
    """Names of edited fields that are not visual settings."""

    visual = {"width_mm", "height_mm", "dpi", "columns", "panels"}
    changed = [key for key in sorted({*saved, *edited}) if key not in visual and saved.get(key) != edited.get(key)]
    if [panel["id"] for panel in saved["panels"]] != [panel["id"] for panel in edited["panels"]]:
        return [*changed, "panels"]
    for old, new in zip(saved["panels"], edited["panels"]):
        changed += [f"{old['id']}.{key}" for key in sorted({*old, *new})
                    if key not in {"title", "style"} and old.get(key) != new.get(key)]
    return changed


__all__ = ["Conflict", "SURFACES", "Workbench", "WorkbenchError"]
