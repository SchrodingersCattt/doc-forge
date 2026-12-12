"""Static HTML projection of a ``SemanticDocument`` under the ``docforge.html.v1`` contract.

``render_document`` and ``render_resource_page`` build a page in memory;
``render_source`` reads a Markdown or LaTeX file first.  ``write_html``
publishes a page with a ``.sha256`` sidecar after re-checking the staged
bytes, and ``check_html_contract`` checks any page against the contract.
See ``docs/html-contract.md``.
"""

from __future__ import annotations

from .contract import check_html_contract
from .metadata import build_metadata, is_path_text, metadata_entries, resolve_state
from .render import (
    ATTR_DOCUMENT,
    ATTR_KIND,
    ATTR_SOURCE,
    DOCUMENT_ELEMENT_ID,
    NODE_ATTR_OCCURRENCE,
    NODE_ATTR_REF,
    NODE_ATTR_STATE,
    RESOURCE_ELEMENT_ID,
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
from .source import document_id_from_name, render_source
from .write import HtmlWriteResult, checksum_path, verify_html_file, write_html

__all__ = [
    "ATTR_DOCUMENT", "ATTR_KIND", "ATTR_SOURCE", "DOCUMENT_ELEMENT_ID", "NODE_ATTR_OCCURRENCE", "NODE_ATTR_REF",
    "NODE_ATTR_STATE", "RESOURCE_ELEMENT_ID", "HandleInfo", "HtmlResult", "HtmlWriteResult", "block_dom_id",
    "build_metadata", "check_html_contract", "check_image_path", "check_link", "checksum_path",
    "content_security_policy", "document_id_from_name", "html_capabilities", "is_path_text", "label_dom_id",
    "metadata_entries", "render_document", "render_resource_page", "render_source", "resolve_state",
    "sanitize_fragment", "script_json", "verify_html_file", "write_html",
]
