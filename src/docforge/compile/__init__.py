"""Unified compilation: typed backend configs, a build request and a planner.

A compile target is a ``DocumentSpec`` of a ``PipelineSpec``.  ``plan_build``
resolves the configuration of every (target, backend) pair, pins the input
files and appends ordinary stages to the consumer's spec for the existing
``PipelineRunner``.  This package adds no second target registry, document
tree or build runner.
"""

from __future__ import annotations

from .backends import (
    Backend,
    BackendResult,
    BuildContext,
    backend_for,
    get_backend,
    register_backend,
    registered_backends,
    unregister_backend,
)
from .config import (
    MARKDOWN_DOCX_INVOCATION_ARGUMENTS,
    TEX_DOCX_INVOCATION_ARGUMENTS,
    MarkdownDocxConfig,
    TexDocxConfig,
)
from .planner import PLAN_SCHEMA, STAGE_KIND, BuildPlan, PlannedBuild, plan_build
from .profile import CompileProfile, CompileSettings
from .request import BuildRequest
from .service import SPEC_FILE_NAMES, BuildResult, CompileStage, compile_targets, load_spec, run_plan
from .source import SOURCE_FORMATS, DocumentSource, PlanningError

__all__ = [
    "MARKDOWN_DOCX_INVOCATION_ARGUMENTS", "PLAN_SCHEMA", "SOURCE_FORMATS", "SPEC_FILE_NAMES", "STAGE_KIND",
    "TEX_DOCX_INVOCATION_ARGUMENTS",
    "Backend", "BackendResult", "BuildContext", "BuildPlan", "BuildRequest", "BuildResult", "CompileProfile",
    "CompileSettings", "CompileStage", "DocumentSource", "MarkdownDocxConfig", "PlannedBuild", "PlanningError",
    "TexDocxConfig",
    "backend_for", "compile_targets", "get_backend", "load_spec", "plan_build", "register_backend",
    "registered_backends", "run_plan", "unregister_backend",
]
