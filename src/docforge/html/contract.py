"""Check a written page against the fixed ``docforge.html.v1`` contract.

``check_html_contract`` re-parses a page and checks the invariants that other
tools and the inspector rely on.  It is used by ``write_html`` on the staged
file before publication, by ``docforge html --check``, and can be used as a
pipeline gate.  It checks structure and safety rules, not the look of the
page and not whether the metadata is scientifically true.

The page is parsed with lxml's HTML parser (libxml2).  That parser is not an
HTML5 parser; the rules below are chosen so that they do not depend on the
differences (they look at attributes, ids and the text of ``script`` and
``style`` elements, not at tree positions a browser might repair).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping

from lxml import etree
from lxml import html as lxml_html

from ..contracts import (
    ATTR_OCCURRENCE,
    ATTR_REF,
    ATTR_STATE,
    HANDLE_CLASSES,
    HTML_SCHEMA,
    METADATA_ELEMENT_ID,
    STATES,
    OccurrenceId,
    ResourceRef,
    handle_attrs,
    parse_digest,
    validate_id,
)
from ..pipeline.models import Diagnostic, ValidationReport
from .assets import INSPECTOR_JS
from .media import check_portable_image_url, verify_local_image, verify_raster_data_url
from .metadata import (
    METADATA_SECTIONS,
    RESERVED_KEYS,
    SECTION_OCCURRENCES,
    SOURCE_REVISION,
    absolute_path_problems,
    build_metadata,
    is_path_text,
    metadata_entries,
    resolve_state,
    stated_states,
)
from .render import (
    ATTR_DOCUMENT, DOCUMENT_ELEMENT_ID, INSPECTOR_ELEMENT_ID, RESOURCE_ELEMENT_ID, figure_ref_matches,
)
from .sanitize import check_link, css_external_reference

# Elements that load or run something, or change how URLs resolve.
_FORBIDDEN_ELEMENTS = frozenset({
    "iframe", "frame", "frameset", "object", "embed", "applet", "link", "base", "form", "portal",
    "audio", "video", "source", "track", "foreignobject", "animate", "set", "animatemotion", "animatetransform",
})
# Attributes whose value is a URL that the browser may load or follow.
_URL_ATTRIBUTES = frozenset({
    "href", "src", "xlink:href", "action", "formaction", "poster", "background", "srcset", "cite", "data",
    "longdesc", "ping",
})
_DATA_IMAGE = re.compile(r"data:image/(?:png|jpeg);base64,[A-Za-z0-9+/]+={0,2}\Z")
_DATA_GIF = re.compile(r"data:image/gif;base64,[A-Za-z0-9+/]+={0,2}\Z")
_SCHEME = re.compile(r"\s*([A-Za-z][A-Za-z0-9+.-]*):")
_HASH_SOURCE = re.compile(r"'sha256-([A-Za-z0-9+/=]+)'")


class _Findings:
    def __init__(self) -> None:
        self.items: list[Diagnostic] = []

    def error(self, code: str, message: str, **details: object) -> None:
        self.items.append(Diagnostic("error", code, message, details=details))

    def warning(self, code: str, message: str, **details: object) -> None:
        self.items.append(Diagnostic("warning", code, message, details=details))


def check_html_contract(source: str | bytes | os.PathLike[str]) -> ValidationReport:
    """Check one page against ``docforge.html.v1`` and return a ``ValidationReport``.

    *source* is a path (``os.PathLike``, or a ``str`` that does not start
    with ``<``), HTML text (a ``str`` starting with ``<`` after white space),
    or the page bytes.  A missing file raises ``FileNotFoundError``.

    Every violation is an error diagnostic, so ``report.ok`` is false when
    any rule fails.  The rules:

    * ``html.contract.encoding`` / ``html.contract.doctype``: the bytes are
      UTF-8 and start with ``<!DOCTYPE html>``.
    * ``html.contract.metadata``: exactly one element has the id
      ``df-metadata``; it is ``<script type="application/json">``; its text
      is a JSON object with ``schema`` ``docforge.html.v1`` whose sections
      (``resources``, ``occurrences``, ``relations``, ``build``) are objects.
    * ``html.contract.root``: exactly one of ``#df-document`` (an
      ``article`` whose ``data-df-document`` equals the metadata
      ``document``) or ``#df-resource`` (whose ``data-df-ref`` equals the
      metadata ``resource``).
    * ``html.contract.duplicate_id``: every ``id`` is unique.
    * ``html.contract.handle``: every ``data-df-ref`` parses as a
      ``ResourceRef``; its element has exactly one handle class and that
      class fits the reference; ``data-df-occurrence`` parses as an
      ``OccurrenceId``, is unique in the page and belongs to the page's
      document; ``data-df-state`` is present and one of the four states;
      handle attributes or classes without ``data-df-ref`` are refused.
    * ``html.contract.unverified_state``: a handle with no metadata entry
      shows ``unknown``.
    * ``html.contract.active_content``: no ``script`` with ``src``, no
      script type other than ``application/json`` and classic script, no
      event-handler or ``style`` attribute, none of ``iframe``, ``object``,
      ``embed``, ``link``, ``base``, ``form``, ``foreignObject``, animation
      and media elements, no ``meta http-equiv`` other than the policy.
    * ``html.contract.url``: links are ``http``, ``https``, ``mailto``,
      fragment or relative; anything that loads (``src``, ``href`` outside
      ``a``) is a ``#fragment``, a relative path or a PNG/JPEG ``data:`` URL.
    * ``html.contract.absolute_path``: no URL attribute, ``data-df-*``
      attribute or metadata string (value or key) holds a machine path.
    * ``html.contract.csp``: one ``Content-Security-Policy`` meta element
      with ``default-src 'none'``, no ``'unsafe-inline'``/``'unsafe-eval'``,
      no host or scheme source other than ``'self'``/``data:`` in
      ``img-src``, and a ``sha256`` hash listed for the text of every
      ``style`` and classic ``script`` element.

    Document text is not checked for paths: a source may mention one.
    """

    if isinstance(source, bytes):
        return _check_html_payload(source)
    if isinstance(source, str) and source.lstrip("﻿ \t\r\n").startswith("<"):
        return _check_html_payload(source.encode("utf-8"))
    if isinstance(source, (str, os.PathLike)):
        path = Path(source)
        return _check_html_payload(path.read_bytes(), asset_root=path.parent)
    raise TypeError(f"check_html_contract takes a path, HTML text or bytes, got {type(source).__name__}")


def _check_html_payload(payload: bytes, *, asset_root: Path | None = None) -> ValidationReport:
    findings = _Findings()
    metrics: dict[str, Any] = {"schema": HTML_SCHEMA}
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as error:
        findings.error("html.contract.encoding", f"the page is not UTF-8 text: {error.reason} at byte {error.start}")
        return _report(findings, metrics)
    if not text.lstrip("﻿").lower().startswith("<!doctype html>"):
        findings.error("html.contract.doctype", "the page does not start with <!DOCTYPE html>")
    try:
        parser = lxml_html.HTMLParser(encoding="utf-8", no_network=True)
        root = lxml_html.document_fromstring(payload, parser=parser)
        # Older libxml2 may silently truncate a script after crossing its
        # input lookahead limit, even though the exact trusted bytes are
        # present. Reparse only that diagnosed case, within a byte limit.
        # MathML diagnostics can fill the libxml error buffer before the
        # lookup limit is reached. Require the exact bytes and a prefix.
        # All structural, network, exact script and CSP checks still run.
        trusted_script = f"<script>{INSPECTOR_JS}</script>".encode("utf-8")
        if (
            len(payload) <= 32 * 1024 * 1024
            and (len(payload) > 10_000_000 or any(error.message == "Huge input lookup" for error in parser.error_log))
            and payload.count(trusted_script) == 1
        ):
            scripts = root.xpath('//script[not(@type)]')
            if len(scripts) == 1 and scripts[0].text and scripts[0].text != INSPECTOR_JS and INSPECTOR_JS.startswith(scripts[0].text):
                root = lxml_html.document_fromstring(
                    payload, parser=lxml_html.HTMLParser(encoding="utf-8", no_network=True, huge_tree=True)
                )
    except (etree.ParserError, etree.XMLSyntaxError, ValueError) as error:
        findings.error("html.contract.parse", f"the page does not parse as HTML: {error}")
        return _report(findings, metrics)
    elements = [node for node in root.iter() if isinstance(node.tag, str)]

    metadata = _check_metadata(root, findings)
    _check_root(root, metadata, findings)
    _check_ids(elements, findings, metrics)
    _check_handles(elements, metadata, findings, metrics)
    _check_active_content(elements, findings, asset_root=asset_root)
    _check_inspector(root, findings)
    _check_csp(root, findings)
    return _report(findings, metrics)


def _report(findings: _Findings, metrics: Mapping[str, Any]) -> ValidationReport:
    if any(item.severity == "error" for item in findings.items):
        status = "fail"
    elif findings.items:
        status = "warn"
    else:
        status = "pass"
    return ValidationReport(status, tuple(findings.items), dict(metrics))


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    record: dict[str, Any] = {}
    for key, value in pairs:
        if key in record:
            raise ValueError(f"duplicate metadata key {key!r}")
        record[key] = value
    return record


def _reject_constant(token: str) -> None:
    raise ValueError(f"{token} is not a JSON number")


def _parse_float(token: str) -> float:
    value = float(token)
    if Decimal(token) != Decimal(repr(value)):
        raise ValueError("a JSON number loses precision in the inspector; supply its exact decimal text")
    return value


def _check_metadata(root: Any, findings: _Findings) -> dict[str, Any]:
    nodes = root.xpath("//*[@id=$name]", name=METADATA_ELEMENT_ID)
    if len(nodes) != 1:
        findings.error(
            "html.contract.metadata",
            f"the page must have exactly one element with id {METADATA_ELEMENT_ID}, found {len(nodes)}",
        )
        if not nodes:
            return {}
    node = nodes[0]
    if node.tag != "script" or (node.get("type") or "").strip().lower() != "application/json":
        findings.error("html.contract.metadata", f"#{METADATA_ELEMENT_ID} must be a <script type=\"application/json\"> element")
        return {}
    try:
        data = json.loads(
            node.text or "", object_pairs_hook=_unique_keys, parse_constant=_reject_constant, parse_float=_parse_float,
        )
    except (ValueError, InvalidOperation, RecursionError) as error:
        findings.error("html.contract.metadata", f"#{METADATA_ELEMENT_ID} does not hold valid JSON: {error}")
        return {}
    if not isinstance(data, dict):
        findings.error("html.contract.metadata", f"#{METADATA_ELEMENT_ID} must hold a JSON object")
        return {}
    if data.get("schema") != HTML_SCHEMA:
        findings.error(
            "html.contract.metadata", f"#{METADATA_ELEMENT_ID} schema is {data.get('schema')!r}, expected {HTML_SCHEMA!r}",
        )
    try:
        for name in METADATA_SECTIONS:
            if not isinstance(data.get(name), dict):
                raise ValueError(f"section {name!r} must be present and a JSON object")
        if "snapshot" not in data:
            raise ValueError("snapshot must be present (a digest or null)")
        if ("document" in data) == ("resource" in data):
            raise ValueError("provide exactly one document id or resource reference")
        if "document" in data:
            validate_id(data["document"], label="metadata document")
        else:
            ResourceRef.parse(data["resource"])
        if SOURCE_REVISION in data:
            if "document" not in data:
                raise ValueError("source_revision is only allowed on a document page")
            parse_digest(data[SOURCE_REVISION], label="source revision")
        problems = absolute_path_problems(data)
        if not problems:
            build_metadata({key: value for key, value in data.items() if key not in RESERVED_KEYS})
    except (ValueError, TypeError, RecursionError) as error:
        findings.error("html.contract.metadata", f"invalid inspection metadata: {error}")
        return {}
    if problems:
        findings.error(
            "html.contract.absolute_path",
            f"#{METADATA_ELEMENT_ID} holds a machine path at {', '.join(problems[:5])}",
            locations=list(problems),
        )
    return data


def _check_root(root: Any, metadata: Mapping[str, Any], findings: _Findings) -> None:
    documents = root.xpath("//*[@id=$name]", name=DOCUMENT_ELEMENT_ID)
    resources = root.xpath("//*[@id=$name]", name=RESOURCE_ELEMENT_ID)
    if len(documents) + len(resources) != 1:
        findings.error(
            "html.contract.root",
            f"the page must have exactly one #{DOCUMENT_ELEMENT_ID} or #{RESOURCE_ELEMENT_ID} element, "
            f"found {len(documents)} and {len(resources)}",
        )
        return
    if documents:
        article = documents[0]
        if article.tag != "article":
            findings.error("html.contract.root", f"#{DOCUMENT_ELEMENT_ID} must be an <article> element")
        if metadata and article.get(ATTR_DOCUMENT) != metadata.get("document"):
            findings.error(
                "html.contract.root",
                f"{ATTR_DOCUMENT} {article.get(ATTR_DOCUMENT)!r} does not match the metadata document "
                f"{metadata.get('document')!r}",
            )
    elif metadata and resources[0].get(ATTR_REF) != metadata.get("resource"):
        findings.error(
            "html.contract.root",
            f"#{RESOURCE_ELEMENT_ID} shows {resources[0].get(ATTR_REF)!r} but the metadata resource is "
            f"{metadata.get('resource')!r}",
        )


def _check_ids(elements: list[Any], findings: _Findings, metrics: dict[str, Any]) -> None:
    seen: dict[str, int] = {}
    for node in elements:
        dom_id = node.get("id")
        if dom_id is not None:
            seen[dom_id] = seen.get(dom_id, 0) + 1
    duplicates = sorted(dom_id for dom_id, count in seen.items() if count > 1)
    for dom_id in duplicates:
        findings.error("html.contract.duplicate_id", f"the id {dom_id!r} is used {seen[dom_id]} times", id=dom_id)
    metrics["ids"] = len(seen)


def _check_handles(elements: list[Any], metadata: Mapping[str, Any], findings: _Findings, metrics: dict[str, Any]) -> None:
    counts = {state: 0 for state in STATES}
    occurrences: set[str] = set()
    document = metadata.get("document") if isinstance(metadata.get("document"), str) else ""
    for node in elements:
        ref_text = node.get(ATTR_REF)
        classes = [token for token in (node.get("class") or "").split() if token in HANDLE_CLASSES]
        where = f"<{node.tag}>" + (f" #{node.get('id')}" if node.get("id") else "")
        if ref_text is None:
            stray = [name for name in (ATTR_OCCURRENCE, ATTR_STATE) if node.get(name) is not None]
            if stray or classes:
                findings.error(
                    "html.contract.handle",
                    f"{where} has handle attributes or classes ({', '.join(stray + classes)}) but no {ATTR_REF}",
                )
            continue
        try:
            ref = ResourceRef.parse(ref_text)
        except ValueError as error:
            findings.error("html.contract.handle", f"{where}: {ATTR_REF} is not a resource reference: {error}")
            continue
        if len(classes) != 1:
            findings.error(
                "html.contract.handle", f"{where}: handle {ref} must have exactly one handle class, found {len(classes)}",
            )
        else:
            try:
                handle_attrs(ref, css_class=classes[0])
            except ValueError as error:
                findings.error("html.contract.handle", f"{where}: {error}")
        occurrence_text = node.get(ATTR_OCCURRENCE)
        if occurrence_text is not None:
            try:
                occurrence = OccurrenceId.parse(occurrence_text)
            except ValueError as error:
                findings.error("html.contract.handle", f"{where}: {ATTR_OCCURRENCE} is not an occurrence id: {error}")
            else:
                if str(occurrence) in occurrences:
                    findings.error("html.contract.handle", f"{where}: occurrence {occurrence} is used by more than one handle")
                occurrences.add(str(occurrence))
                if document and occurrence.document_id != document:
                    findings.error(
                        "html.contract.handle",
                        f"{where}: occurrence {occurrence} does not belong to document {document!r}",
                    )
        state = node.get(ATTR_STATE)
        if state not in STATES:
            findings.error(
                "html.contract.handle", f"{where}: {ATTR_STATE} must be one of {', '.join(STATES)}, got {state!r}",
            )
            continue
        counts[state] += 1
        if ref.kind == "figure":
            _check_figure_version(node, ref, findings)
        entries = metadata_entries(metadata, ref)
        occurrence_entry = metadata.get(SECTION_OCCURRENCES, {}).get(occurrence_text)
        recorded = stated_states([occurrence_entry, *(entry for _, entry in entries)])
        expected, _ = resolve_state(state, recorded, has_entry=bool(entries))
        if state != expected:
            findings.error(
                "html.contract.unverified_state",
                f"{where}: handle {ref} shows {state!r} but the inspection metadata requires {expected!r}",
            )
    metrics["states"] = counts
    metrics["handles"] = sum(counts.values())


def _check_figure_version(node: Any, actual: ResourceRef, findings: _Findings) -> None:
    for ancestor in node.iterancestors("figure"):
        figure_text = ancestor.get(ATTR_REF)
        if figure_text is None:
            continue
        try:
            pinned = ResourceRef.parse(figure_text)
        except ValueError:
            continue  # The enclosing figure is checked independently.
        if pinned.kind == "figure" and pinned.version and not figure_ref_matches(pinned, actual):
            findings.error(
                "html.contract.figure_fragment_mismatch",
                f"figure reference {actual.without_selector()} disagrees with enclosing pinned figure "
                f"{pinned.without_selector()}",
            )
            return


def _check_active_content(elements: list[Any], findings: _Findings, *, asset_root: Path | None) -> None:
    for node in elements:
        tag = node.tag.lower()
        where = f"<{tag}>" + (f" #{node.get('id')}" if node.get("id") else "")
        if tag in _FORBIDDEN_ELEMENTS:
            findings.error("html.contract.active_content", f"the page contains a {where} element")
        if tag == "script":
            kind = (node.get("type") or "").strip().lower()
            if node.get("src") is not None:
                findings.error("html.contract.active_content", f"{where} loads an external script")
            if kind not in ("", "application/json", "text/javascript"):
                findings.error("html.contract.active_content", f"{where} has script type {kind!r}")
        if tag == "meta" and node.get("http-equiv") is not None:
            if node.get("http-equiv").strip().lower() != "content-security-policy":
                findings.error("html.contract.active_content", f"{where} sets http-equiv {node.get('http-equiv')!r}")
        for name, value in node.attrib.items():
            lowered = name.lower()
            if lowered.startswith("on"):
                findings.error("html.contract.active_content", f"{where} has an event-handler attribute {name}")
            elif lowered == "style":
                findings.error("html.contract.active_content", f"{where} has a style attribute")
            elif lowered in _URL_ATTRIBUTES:
                _check_url(where, tag, lowered, value, findings, asset_root=asset_root)
            elif (lowered.startswith(("data-", "aria-")) or lowered == "title") and is_path_text(value):
                findings.error("html.contract.absolute_path", f"{where}: {name} holds a machine path")


def _check_url(
    where: str, tag: str, name: str, value: str, findings: _Findings, *, asset_root: Path | None,
) -> None:
    if name != "href" or tag != "a":
        if "".join(value.split()).startswith(("//", "\\\\")):
            findings.error("html.contract.url", f"{where}: {name} is a network reference")
            return
    if is_path_text(value.strip()):
        findings.error("html.contract.absolute_path", f"{where}: {name} holds a machine path")
        return
    if name == "href" and tag == "a":
        decision = check_link(value)
        if decision.url is None:
            findings.error("html.contract.url", f"{where}: link target is not allowed: {decision.reason}")
        return
    target = "".join(value.split())
    html_image = tag == "img" and name == "src"
    if target.startswith("#") and not html_image:
        return
    if _DATA_IMAGE.fullmatch(target) or (html_image and _DATA_GIF.fullmatch(target)):
        try:
            verify_raster_data_url(target)
        except ValueError as error:
            findings.error("html.contract.image", f"{where}: {error}")
        return
    if html_image:
        try:
            if not target or target != value or target.startswith("#"):
                raise ValueError("image path is empty or is not a portable relative URL")
            if asset_root is not None:
                verify_local_image(asset_root, value)
            else:
                # In-memory pages have no destination at which to check existence.
                check_portable_image_url(value)
        except ValueError as error:
            findings.error("html.contract.image", f"{where}: {error}")
        # Also apply the general URL rules so callers can distinguish a bad
        # scheme or traversal from a missing otherwise portable asset.
    if _SCHEME.match(value) is not None or target.startswith(("/", "\\")) or "\\" in target:
        findings.error("html.contract.url", f"{where}: {name} must be a fragment, a relative path or a PNG/JPEG data: URL")
        return
    if ".." in target.split("?")[0].split("#")[0].split("/"):
        findings.error("html.contract.url", f"{where}: {name} leaves the page's directory")


def _sha256_source(text: str) -> str:
    return base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")


def _check_inspector(root: Any, findings: _Findings) -> None:
    scripts = [node for node in root.iter("script")
               if (node.get("type") or "").strip().lower() != "application/json"]
    if (
        len(scripts) != 1
        or scripts[0].text != INSPECTOR_JS
        or scripts[0].attrib
        or scripts[0].getparent() is not root.find("body")
    ):
        findings.error("html.contract.inspector", "the page must carry exactly one copy of the trusted offline inspector")
    panel_id = INSPECTOR_ELEMENT_ID
    for key, tag in (("", "aside"), ("-title", "h2"), ("-close", "button"), ("-body", "div"), ("-status", "p")):
        nodes = root.xpath("//*[@id=$name]", name=panel_id + key)
        if len(nodes) != 1 or nodes[0].tag != tag:
            findings.error("html.contract.inspector", f"the inspector requires one <{tag}> with id {panel_id + key!r}")
        elif key in ("-title", "-close", "-body") and not nodes[0].xpath("ancestor::*[@id=$id]", id=panel_id):
            findings.error("html.contract.inspector", f"#{panel_id + key} must be inside the inspector panel")
        elif key == "-close" and (nodes[0].get("type") != "button" or nodes[0].get("disabled") is not None):
            findings.error("html.contract.inspector", "the inspector requires an enabled close button")
        elif key in ("", "-status") and nodes[0].getparent() is not root.find("body"):
            findings.error("html.contract.inspector", f"#{panel_id + key} must be in the page body")
    metadata = root.xpath("//*[@id=$name]", name=METADATA_ELEMENT_ID)
    if len(metadata) == 1 and metadata[0].getparent() is not root.find("body"):
        findings.error("html.contract.inspector", "the inspector metadata must be in the page body")
    if len(scripts) == 1:
        after = {node.get("id") for node in scripts[0].itersiblings() if isinstance(node.tag, str)}
        if after.intersection({METADATA_ELEMENT_ID, panel_id, panel_id + "-status"}):
            findings.error("html.contract.inspector", "the inspector script must follow its metadata and controls")


def _check_csp(root: Any, findings: _Findings) -> None:
    metas = [
        node for node in root.iter("meta")
        if (node.get("http-equiv") or "").strip().lower() == "content-security-policy"
    ]
    if len(metas) != 1:
        findings.error("html.contract.csp", f"the page must have exactly one Content-Security-Policy meta element, found {len(metas)}")
        return
    if metas[0].getparent() is not root.find("head"):
        findings.error("html.contract.csp", "the policy must be in the page head before the executable content")
    policy = metas[0].get("content") or ""
    directives: dict[str, list[str]] = {}
    for part in policy.split(";"):
        tokens = part.split()
        if tokens:
            directives.setdefault(tokens[0].lower(), tokens[1:])
    if directives.get("default-src") != ["'none'"]:
        findings.error("html.contract.csp", "the policy must set default-src 'none'")
    lowered = policy.lower()
    for keyword in ("'unsafe-inline'", "'unsafe-eval'", "'unsafe-hashes'", "'strict-dynamic'"):
        if keyword in lowered:
            findings.error("html.contract.csp", f"the policy must not allow {keyword}")
    for name, sources in directives.items():
        allowed = {"'none'", "'self'", "data:"} if name == "img-src" else {"'none'"}
        for token in sources:
            if not _HASH_SOURCE.fullmatch(token) and token.lower() not in allowed:
                findings.error("html.contract.csp", f"the policy directive {name} allows {token!r}")
    for tag, directive in (("style", "style-src"), ("script", "script-src")):
        directive = directive + "-elem" if directive + "-elem" in directives else directive
        listed = {match for token in directives.get(directive, []) for match in _HASH_SOURCE.findall(token)}
        for node in root.iter(tag):
            if tag == "script" and (node.get("type") or "").strip().lower() == "application/json":
                continue
            if tag == "style" and css_external_reference(node.text or ""):
                findings.error(
                    "html.contract.url",
                    f"a <style> element may load a resource: {css_external_reference(node.text or '')[:60]!r}",
                )
            if _sha256_source(node.text or "") not in listed:
                findings.error(
                    "html.contract.csp",
                    f"the text of a <{tag}> element has no matching sha256 hash in {directive}; a browser will not apply it",
                )


__all__ = ["check_html_contract"]
