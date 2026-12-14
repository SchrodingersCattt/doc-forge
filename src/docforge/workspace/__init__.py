"""Scientific compilation and local preview over the shared compiler."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Mapping

from ..compile import BuildRequest, BuildResult, compile_targets
from ..pipeline.models import PipelineSpec
from .audit import WorkspaceAudit, load_workspace_audit

if TYPE_CHECKING:
    from ..figures import FigureProvider


def preview(
    workspace: Path | str, spec: PipelineSpec, targets: tuple[str, ...] = (),
    *, profile: str | None = None, output_dir: Path | str | None = None, run_id: str | None = None,
    figure_providers: Mapping[str, FigureProvider] | None = None,
) -> BuildResult:
    """Build the requested scientific HTML targets in draft mode without publishing."""
    if "scientific" not in spec.policy:
        raise ValueError("scientific preview needs policy.scientific in the pipeline specification")
    draft = replace(spec, release=replace(spec.release, required_artifacts=(), warnings_as_errors=False))
    return compile_targets(
        workspace, draft, BuildRequest(targets, profile=profile, formats=("html",), publish=False),
        output_dir=output_dir, run_id=run_id, figure_providers=figure_providers,
    )


__all__ = ["WorkspaceAudit", "load_workspace_audit", "preview"]
