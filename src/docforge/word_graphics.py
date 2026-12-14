"""Shared dimensions for figures with a saved physical size."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping


# Sizes are integer Open XML English Metric Units (36,000 EMU per millimetre).
FigureSizes = Mapping[Path, tuple[int, int]]


def fit_figure_size(size: tuple[int, int], *, width: int, height: int) -> tuple[int, int]:
    """Fit a saved size inside the available area without enlarging it."""
    scale = min(1, width / size[0], height / size[1])
    return max(1, round(size[0] * scale)), max(1, round(size[1] * scale))
