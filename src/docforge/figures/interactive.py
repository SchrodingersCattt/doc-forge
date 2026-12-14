"""Declarative, data-only interactive representation for figure providers."""

from __future__ import annotations

import json
import math
from typing import Any, Mapping


def validate_panel(panel: Mapping[str, Any]) -> None:
    """Only known renderer kinds and JSON data cross the provider boundary."""
    json.dumps(panel, allow_nan=False)
    kind = panel.get("kind")
    if kind not in ("line", "scatter", "bar", "heatmap", "image", "scene"):
        raise ValueError("unsupported interactive renderer")
    if not all(
        isinstance(panel.get(k), str) and panel[k] for k in ("id", "title", "resource")
    ):
        raise ValueError("panel requires id, title and resource")
    if kind == "scene":
        if not isinstance(panel.get("scene"), dict):
            raise ValueError("missing scene data")
    elif kind == "image":
        if not isinstance(panel.get("image"), str) or not panel["image"].startswith(
            ("data:image/png;base64,", "data:image/jpeg;base64,")
        ):
            raise ValueError("only embedded raster images are supported")
    else:
        if not panel.get("series"):
            raise ValueError("missing data series")
        for trace in panel["series"]:
            for point in trace["points"]:
                for name in ("x", "y", "z") if kind == "heatmap" else ("x", "y"):
                    if not math.isfinite(point[name]):
                        raise ValueError("non-finite coordinate")
                selector = point.get("selector")
                if not selector or not (
                    isinstance(selector, str)
                    or isinstance(selector, list)
                    and all(isinstance(k, str) and k for k in selector)
                ):
                    raise ValueError(
                        "each mark needs a selector or contributing selectors"
                    )
