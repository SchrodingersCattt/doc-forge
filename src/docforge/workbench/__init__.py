"""Optional local workbench: one service layer, and a thin loopback HTTP adapter over it."""

from __future__ import annotations

from .service import Conflict, Workbench, WorkbenchError

__all__ = ["Conflict", "Workbench", "WorkbenchError"]
