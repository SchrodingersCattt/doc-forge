"""Static HTML projection of a ``SemanticDocument`` with inspection handles.

``render_document`` and ``render_resource_page`` return the page text and
diagnostics.  This package does not yet write the page to disk, check a
written page against the contract, or provide a CLI command.
"""

from __future__ import annotations

from .metadata import build_metadata, metadata_entries, resolve_state
from .render import (
    NODE_ATTR_OCCURRENCE,
    NODE_ATTR_REF,
    NODE_ATTR_STATE,
    HandleInfo,
    HtmlResult,
    block_dom_id,
    content_security_policy,
    html_capabilities,
    label_dom_id,
    render_document,
    render_resource_page,
)
from .sanitize import check_image_path, check_link, sanitize_fragment, script_json

__all__ = [
    "NODE_ATTR_OCCURRENCE", "NODE_ATTR_REF", "NODE_ATTR_STATE", "HandleInfo", "HtmlResult", "block_dom_id",
    "build_metadata", "check_image_path", "check_link", "content_security_policy", "html_capabilities",
    "label_dom_id", "metadata_entries", "render_document", "render_resource_page", "resolve_state",
    "sanitize_fragment", "script_json",
]
