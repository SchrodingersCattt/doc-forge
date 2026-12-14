"""Read a native source, resolve explicit data bindings and project inspectable occurrences."""

from __future__ import annotations

import re
import unicodedata
import warnings
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Callable, Iterable, Mapping

from ..api import read
from ..contracts import (
    Actor, Binding, Digest, OccurrenceId, Receipt, ResourceRef, digest_bytes, is_absolute_path, parse_digest,
    utc_timestamp, validate_id,
)
from ..data import DataError, DataResolver, ResolvedDatum, UsageRecord, parse_pointer, quantity_parts
from ..pipeline.models import Diagnostic, confined_path
from ..semantic import BlockNode, InlineNode, SemanticDocument
from ._markdown import literal as markdown_literal, readback_signature
from ._markers import Marker, markdown_markers, tex_markers


EXEMPTION_KIND = "binding.exemption"
DF_REF = "df-ref"
DF_OCCURRENCE = "df-occurrence"
DF_STATE = "df-state"
_SOURCE_FORMATS = {".md": "markdown", ".markdown": "markdown", ".tex": "latex"}
_PRIVATE_TEXT = re.compile(r"[A-Za-z]:[\\/]|\\\\[^\\\s]|file:[\\/]|(?:^|[\s=])~[\\/]", re.IGNORECASE)
_TEX_ESCAPE = {
    "\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "$": r"\$", "&": r"\&", "#": r"\#",
    "%": r"\%", "_": r"\_", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
    "<": r"\textless{}", ">": r"\textgreater{}", "-": "{-}",
    "±": r"\ensuremath{\pm}", "−": r"\ensuremath{-}", "×": r"\ensuremath{\times}",
    "μ": r"\ensuremath{\mu}", "µ": r"\ensuremath{\mu}", "·": r"\ensuremath{\cdot}",
}
_REVIEWERS = ("human", "agent")
_UNAVAILABLE = "[unavailable]"
_STAGE_ERROR = "binding.markdown_literal"


@dataclass(frozen=True)
class BoundOccurrence:
    """One author-identified use, with the value and the resource version actually shown."""

    occurrence: OccurrenceId
    ref: ResourceRef | None
    state: str
    display: str
    line: int | None
    code: str = ""
    span: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "occurrence": str(self.occurrence), "ref": str(self.ref) if self.ref else None,
            "state": self.state, "display": self.display,
            **({"line": self.line} if self.line is not None else {}),
            "code": self.code or None,
        }


@dataclass(frozen=True)
class BindingResult:
    """An immutable result envelope. Treat the projected IR as a rendering input."""

    document: SemanticDocument
    inspection: Mapping[str, Any]
    usage: tuple[dict[str, Any], ...]
    occurrences: tuple[BoundOccurrence, ...]
    diagnostics: tuple[Diagnostic, ...]
    source_revision: Digest
    resolved_source: str
    format: str

    @property
    def ok(self) -> bool:
        return all(item.severity != "error" for item in self.diagnostics)


def _occurrence(text: str | OccurrenceId, document_id: str) -> OccurrenceId:
    if isinstance(text, OccurrenceId):
        occurrence = text
    elif isinstance(text, str) and text.startswith("occurrence:"):
        occurrence = OccurrenceId.parse(text)
    else:
        occurrence = OccurrenceId(document_id, text)
    if occurrence.document_id != document_id:
        raise ValueError("occurrence belongs to a different document")
    return occurrence


def review_exemption(
    occurrence: OccurrenceId | str, *, source_revision: Digest, reviewer: Actor, reason: str,
) -> Receipt:
    """Make an attributed exemption for one occurrence in one source revision."""

    occurrence = occurrence if isinstance(occurrence, OccurrenceId) else OccurrenceId.parse(occurrence)
    if not isinstance(reviewer, Actor) or reviewer.type not in _REVIEWERS:
        raise ValueError("a binding exemption requires a human or agent reviewer")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("a binding exemption needs a reason")
    return Receipt(
        kind=EXEMPTION_KIND, subject=str(occurrence), actor=reviewer, evidence="imported", status="pass",
        inputs=(Binding("source", f"document:{occurrence.document_id}", source_revision),),
        parameters={"reason": reason},
        limitations=("the reviewer identity is attributed as stated",),
        created_at=utc_timestamp(),
    )


def _approved_exemptions(
    exemptions: Iterable[Receipt], document_id: str, revision: Digest, required: set[OccurrenceId],
) -> tuple[set[OccurrenceId], list[Diagnostic]]:
    approved: set[OccurrenceId] = set()
    diagnostics: list[Diagnostic] = []
    expected = (Binding("source", f"document:{document_id}", revision),)
    for exemption in exemptions:
        try:
            if not isinstance(exemption, Receipt) or exemption.kind != EXEMPTION_KIND:
                raise ValueError("expected a binding.exemption receipt")
            occurrence = _occurrence(OccurrenceId.parse(exemption.subject), document_id)
            reason = exemption.parameters.get("reason")
            if (
                exemption.status != "pass" or exemption.evidence != "imported" or exemption.actor.type not in _REVIEWERS
                or exemption.outputs or not isinstance(reason, str) or not reason.strip()
            ):
                raise ValueError("exemption needs an attributed passing review with a reason")
            if exemption.inputs != expected:
                raise ValueError(f"{occurrence}: exemption must bind the current source revision")
            if occurrence not in required:
                raise ValueError(f"{occurrence}: exemption does not name a required occurrence")
            if occurrence in approved:
                raise ValueError(f"{occurrence}: more than one exemption names this occurrence")
            approved.add(occurrence)
        except ValueError as exc:
            diagnostics.append(Diagnostic("error", "binding.exemption_invalid", str(exc)))
    return approved, diagnostics


def _check_markdown_assets(source: Path, text: str, workspace: Path) -> tuple[str, ...]:
    """Confine the local images the legacy semantic source reader opens."""
    from ..markdown.launcher import IMAGE_RE, clean_markdown

    root = workspace if source.parent.is_relative_to(workspace) else source.parent
    directory = source.parent.relative_to(root)
    in_fence = False
    assets = []
    for line in clean_markdown(text, strip_comments=True).splitlines():
        stripped = line.strip()
        if stripped.startswith(chr(96) * 3):
            in_fence = not in_fence
            continue
        image = IMAGE_RE.fullmatch(stripped) if not in_fence else None
        if image is None:
            continue
        path = image["path"].strip()
        if path.startswith(("/", "\\")) or re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", path):
            raise ValueError("a Markdown figure must use a workspace-relative image path")
        try:
            confined_path(root, directory / path)
        except ValueError:
            raise ValueError("a Markdown figure image is outside the authorized workspace or uses a link") from None
        assets.append(path)
    return tuple(assets)


def _parse_projection(source: Path, staged_text: str) -> tuple[SemanticDocument, tuple[Diagnostic, ...]]:
    # A sibling keeps the existing readers' native image lookup behavior. A
    # unique name and finally-cleanup preserve the author's source bytes.
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb", prefix=".docforge-binding-", suffix=source.suffix, dir=source.parent, delete=False,
        ) as target:
            temporary = Path(target.name)
            target.write(staged_text.encode("utf-8"))
        loaded = read(temporary)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return loaded.document, loaded.diagnostics


def _slot_counts(document: SemanticDocument, pattern: re.Pattern[str]) -> Counter[int]:
    counts: Counter[int] = Counter()

    def visit(node: InlineNode) -> None:
        if node.kind == "text":
            counts.update(int(match[1]) for match in pattern.finditer(node.text))
        for child in node.children:
            visit(child)

    for block in document.walk():
        for inline in block.inlines:
            visit(inline)
    return counts


def _rewrite_document(
    document: SemanticDocument, source: Path, pattern: re.Pattern[str], resolved: list[BoundOccurrence | None],
    *, placeholder: str = _UNAVAILABLE, single_source: bool = True,
) -> SemanticDocument:
    def inlines(node: InlineNode) -> tuple[InlineNode, ...]:
        if node.kind == "text" and pattern.search(node.text):
            pieces: list[InlineNode] = []
            cursor = 0
            for match in pattern.finditer(node.text):
                if match.start() > cursor:
                    pieces.append(replace(node, text=node.text[cursor:match.start()], id=""))
                occurrence = resolved[int(match[1])]
                if occurrence is not None and occurrence.span and occurrence.ref is not None:
                    pass
                elif occurrence is None or occurrence.ref is None:
                    pieces.append(InlineNode("text", occurrence.display if occurrence else placeholder))
                else:
                    pieces.append(InlineNode("span", occurrence.display, attrs={
                        DF_REF: str(occurrence.ref),
                        DF_OCCURRENCE: str(occurrence.occurrence),
                        DF_STATE: occurrence.state,
                    }))
                cursor = match.end()
            if cursor < len(node.text):
                pieces.append(replace(node, text=node.text[cursor:], id=""))
            return tuple(pieces)
        children = tuple(child for item in node.children for child in inlines(item))
        attrs = tuple((key, pattern.sub(placeholder, value)) for key, value in node.attrs)
        return (replace(node, children=children, text=pattern.sub(placeholder, node.text), attrs=attrs),)

    def block(node: BlockNode) -> BlockNode:
        provenance = node.provenance
        if provenance is not None:
            if single_source:
                provenance = replace(provenance, source=source.name)
            else:
                # The native TeX reader supplies no authored range for an
                # expanded block. Its logical anchor can still be retained.
                provenance = replace(provenance, source="", start=None, end=None) if provenance.anchor else None
        return replace(
            node, children=tuple(block(child) for child in node.children),
            inlines=tuple(child for item in node.inlines for child in inlines(item)), provenance=provenance,
            attrs=tuple((key, pattern.sub(placeholder, value)) for key, value in node.attrs),
        )

    return replace(
        document, blocks=tuple(block(item) for item in document.blocks),
        metadata=replace(document.metadata, title=pattern.sub(placeholder, document.metadata.title)),
    )


def _replace_markers(text: str, markers: list[Marker], replacements: Iterable[str]) -> str:
    parts = []
    cursor = 0
    for marker, replacement in zip(markers, replacements):
        parts.extend((text[cursor:marker.start], replacement))
        cursor = marker.end
    parts.append(text[cursor:])
    return "".join(parts)


def _stage_markdown(
    path: Path, text: str, markers: list[Marker], document: SemanticDocument, pattern: re.Pattern[str],
    resolved: list[BoundOccurrence | None], evidence: Mapping[int, tuple[dict[str, Any], str | None]],
    workspace: Path, assets: tuple[str, ...],
) -> tuple[str, list[BoundOccurrence | None], str, bool]:
    protected_starts: set[int] = set()

    def render(values: list[BoundOccurrence | None], placeholder: str) -> str:
        replacements = []
        for index, (marker, item) in enumerate(zip(markers, values)):
            line_start = text.rfind("\n", 0, marker.start) + 1
            line_end = text.find("\n", marker.end)
            record, _ = evidence.get(index, ({}, None))
            shown = "" if item is not None and item.span and item.ref is not None else (
                item.display if item is not None else placeholder
            )
            replacements.append(markdown_literal(
                shown,
                before=text[line_start:marker.start], after=text[marker.end:line_end if line_end >= 0 else len(text)],
                categorical=record.get("kind") == "text" and item is not None and item.ref is not None,
                protect_start=index in protected_starts,
            ))
        return _replace_markers(text, markers, replacements)

    def verified(staged: str, values: list[BoundOccurrence | None], placeholder: str) -> bool:
        try:
            # Substitution must never cause the reader to open a new asset.
            if _check_markdown_assets(path, staged, workspace) != assets:
                return False
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                readback, _ = _parse_projection(path, staged)
        except ValueError:
            # The native parser may include source text or paths in errors.
            return False
        projected = _rewrite_document(document, path, pattern, values, placeholder=placeholder)
        return readback_signature(readback) == readback_signature(projected)

    placeholder = _UNAVAILABLE
    staged = render(resolved, placeholder)
    if not markers or verified(staged, resolved, placeholder):
        return staged, resolved, placeholder, True

    # Isolate a conflicting occurrence so other values can still be staged.
    # A bracketed placeholder may itself conflict with an authored link label.
    accepted = [
        replace(item, ref=None, state="unavailable", display=placeholder, code=_STAGE_ERROR)
        if item is not None and index in evidence else item
        for index, item in enumerate(resolved)
    ]
    staged = render(accepted, placeholder)
    if not verified(staged, accepted, placeholder):
        placeholder = "unavailable"
        accepted = [replace(item, display=item.state) if item is not None else None for item in accepted]
        staged = render(accepted, placeholder)
        if not verified(staged, accepted, placeholder):
            return staged, accepted, placeholder, False
    for index in evidence:
        fallback = accepted[index]
        accepted[index] = resolved[index]
        candidate = render(accepted, placeholder)
        if verified(candidate, accepted, placeholder):
            staged = candidate
            continue
        # A prefix such as "Table " can be authored before the binding.
        protected_starts.add(index)
        protected = render(accepted, placeholder)
        if protected != candidate and verified(protected, accepted, placeholder):
            staged = protected
            continue
        protected_starts.remove(index)
        accepted[index] = fallback
    return staged, accepted, placeholder, True


def _private_ref(ref: ResourceRef) -> bool:
    # Pointer slashes describe structure. Its decoded member names are data
    # and may themselves contain a path. CSV key values can do the same.
    selector = ref.selector
    if selector.startswith("/"):
        try:
            values = parse_pointer(selector)
        except DataError:
            values = (selector[1:],)
    else:
        values = (selector,)
        if re.search(r"(?:[=,]\s*)(?:/|~[\\/])", selector):
            return True
    return any(is_absolute_path(value.strip()) or _PRIVATE_TEXT.search(value) for value in values)


def _safe_integers(value: Any) -> Any:
    if type(value) is int and abs(value) >= 1 << 53:
        return str(value)
    if isinstance(value, dict):
        return {key: _safe_integers(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_integers(item) for item in value]
    return value


def _inspection(datum: ResolvedDatum, authorize: Callable[[ResourceRef], bool] | None) -> dict[str, Any]:
    record = datum.to_inspection()
    record.pop("path", None)
    upstream = []
    omitted = False
    for binding in datum.receipt.inputs if datum.receipt else ():
        ref = ResourceRef.parse(binding.ref)
        if _private_ref(ref) or (authorize is not None and not authorize(ref)):
            omitted = True
            continue
        upstream.append(str(ref))
    record["upstream"] = list(dict.fromkeys(upstream))
    # The shared HTML contract expects a DOM state and a URI-fragment selector.
    record["state"] = datum.dom_state
    if datum.selector:
        record["selector"] = "#" + datum.selector
    producer = record.get("receipt")
    if isinstance(producer, dict):
        producer.pop("path", None)
        record["operation"] = producer.get("kind")
        if omitted or authorize is not None:
            producer.pop("parameters", None)
            producer.pop("limitations", None)
        else:
            record["parameters"] = producer.get("parameters")
    return _safe_integers(record)


def _span_literals(datum: ResolvedDatum, resolver: DataResolver, options: dict[str, int | bool | str]) -> tuple[str, ...]:
    """Formatted strings a formula span may equal, after conversion and rounding."""

    if datum.kind != "quantity":
        text, _unit = _display(datum, resolver, options)
        return (text,)
    formatted = quantity_parts(datum.quantity, conversions=resolver.conversions, **options)
    values = [formatted.value, formatted.text]
    if formatted.uncertainty:
        if formatted.notation == "plus-minus":
            values.append(f"{formatted.value} ± {formatted.uncertainty}")
        else:
            values.append(f"{formatted.value}({formatted.uncertainty})")
        if formatted.unit:
            values.append(f"{formatted.value} {formatted.unit}")
    return tuple(dict.fromkeys(values))


def _display(
    datum: ResolvedDatum, resolver: DataResolver, options: dict[str, int | bool | str],
) -> tuple[str, str | None]:
    if datum.kind == "quantity":
        formatted = quantity_parts(datum.quantity, conversions=resolver.conversions, **options)
        return formatted.text, formatted.unit or None
    if options:
        raise ValueError("formatting options apply to quantities")
    if datum.kind == "boolean":
        return "true" if datum.value else "false", None
    if datum.kind != "text":
        raise ValueError("bind a scalar value or choose one keyed cell")
    if not datum.value or any(unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in datum.value):
        raise ValueError("bound text must be one nonempty printable line")
    return datum.value, None


def read_bound_source(
    source: Path | str, *, document_id: str, resolver: DataResolver, strict: bool = True,
    required: Iterable[OccurrenceId | str] = (), exemptions: Iterable[Receipt] = (),
    authorize: Callable[[ResourceRef], bool] | None = None,
    _source_revision: Digest | None = None,
    _source_location: Callable[[int, int], tuple[str, Digest, int] | None] | None = None,
) -> BindingResult:
    """Resolve this document's explicit scalar occurrences against the caller's data snapshot.

    Strict callers use the projection for inspection and only publish when
    the result is ok. The source and data lock remain read-only.
    """

    validate_id(document_id, label="document id")
    path = Path(source).resolve()
    fmt = _SOURCE_FORMATS.get(path.suffix.casefold())
    if fmt is None:
        raise ValueError("bindings require a Markdown (.md, .markdown) or LaTeX (.tex) source")
    payload = path.read_bytes()
    revision = parse_digest(_source_revision) if _source_revision is not None else digest_bytes(payload)
    text = payload.decode("utf-8-sig")
    required_ids = {_occurrence(item, document_id) for item in required}
    approved, diagnostics = _approved_exemptions(exemptions, document_id, revision, required_ids)
    severity = "error" if strict else "warning"
    if not strict:
        diagnostics = [replace(item, severity="warning") for item in diagnostics]
    markers = list(markdown_markers(text) if fmt == "markdown" else tex_markers(text))
    prefix = "Dfbinding" + parse_digest(revision).split(":")[1][:20] + "X"
    while prefix in text:
        prefix += "X"
    pattern = re.compile(prefix + r"([0-9]+)Z")
    staged = _replace_markers(text, markers, (f"{prefix}{index}Z" for index in range(len(markers))))
    assets = _check_markdown_assets(path, staged, resolver.workspace) if fmt == "markdown" else ()
    document, source_diagnostics = _parse_projection(path, staged)
    diagnostics.extend(source_diagnostics)
    counts = _slot_counts(document, pattern)
    resolved: list[BoundOccurrence | None] = [None] * len(markers)
    references: dict[str, Any] = {}
    occurrence_metadata: dict[str, Any] = {}
    usage: list[dict[str, Any]] = []
    evidence: dict[int, tuple[dict[str, Any], str | None]] = {}

    identities: list[OccurrenceId | None] = []
    for marker in markers:
        try:
            identities.append(_occurrence(marker.anchor, document_id))
        except ValueError:
            identities.append(None)
    repeated = Counter(occurrence for occurrence in identities if occurrence is not None)
    newlines = [match.start() for match in re.finditer("\n", text)] if _source_location is None else []

    def coordinates(marker: Marker) -> dict[str, Any]:
        if _source_location is None:
            return {"line": bisect_right(newlines, marker.start) + 1}
        origin = _source_location(marker.start, marker.end)
        if origin is None:
            return {}
        name, file_revision, authored_line = origin
        return {"source": name, "source_file_revision": file_revision, "line": authored_line}

    locations = [coordinates(marker) for marker in markers]
    for index, (marker, occurrence, location) in enumerate(zip(markers, identities, locations, strict=True)):
        line = location.get("line")
        details = dict(location)
        if occurrence is not None:
            details["occurrence"] = str(occurrence)

        def problem(code: str, message: str, *, state: str = "unavailable", ref: ResourceRef | None = None) -> None:
            diagnostics.append(Diagnostic(severity, code, message, details=details))
            if occurrence is not None:
                resolved[index] = BoundOccurrence(occurrence, ref, state, f"[{state}]", line, code)
                if ref is not None:
                    references.setdefault(str(ref), {"state": state})

        if marker.problem:
            problem("binding.syntax", marker.problem)
            continue
        if occurrence is None:
            problem("binding.occurrence", "use a valid author occurrence id for this document")
            continue
        if repeated[occurrence] > 1:
            problem("binding.duplicate", f"{occurrence} is declared more than once")
            continue
        if counts[index] != 1:
            problem("binding.location", f"{occurrence} is outside an unambiguous prose or table-cell location")
            continue
        try:
            ref = ResourceRef.parse(marker.ref)
            if ref.kind != "data" or ref.part:
                raise ValueError("expected a data reference")
        except ValueError:
            problem("binding.reference", "provide a valid data reference for this occurrence")
            continue
        if _private_ref(ref) or (authorize is not None and not authorize(ref)):
            problem("binding.unauthorized", "this occurrence is not authorized for data publication", state="unauthorized")
            continue
        try:
            datum = resolver.resolve(ref)
            if _private_ref(datum.ref) or (authorize is not None and not authorize(datum.ref)):
                problem("binding.unauthorized", "the resolved version is not authorized for data publication", state="unauthorized")
                continue
            record = _inspection(datum, authorize)
            span = str(marker.options.get("span", ""))
            format_options = {key: value for key, value in marker.options.items() if key != "span"}
            display, unit = _display(datum, resolver, format_options)
            literals = _span_literals(datum, resolver, format_options)
        except DataError as exc:
            if exc.code == "data.inspection_private":
                problem("binding.unauthorized", "inspection data for this occurrence is private", state="unauthorized")
            elif exc.code in ("data.stale", "data.unlocked", "data.version_mismatch"):
                state = "unknown" if exc.code == "data.unlocked" else "stale"
                diagnostics.append(Diagnostic(
                    severity, "binding." + exc.code.removeprefix("data."),
                    "resolve this occurrence against its matching accepted evidence version",
                    details=details,
                ))
                resolved[index] = BoundOccurrence(occurrence, ref, state, f"[{state}]", line, exc.code)
                references.setdefault(str(ref), {"state": state})
            else:
                problem("binding." + exc.code.removeprefix("data."), "check this occurrence's data and selector", ref=ref)
            continue
        except (ValueError, ArithmeticError):
            problem("binding.format", "use a scalar value and supported quantity formatting options", ref=ref)
            continue
        if fmt == "markdown":
            if "—" in display:
                problem(_STAGE_ERROR, "the native Markdown reader normalizes em dashes; use a value supported by the reader")
                continue
            if display.count("`") > 1:
                problem(_STAGE_ERROR, "the native Markdown reader has no reliable literal encoding for multiple backticks")
                continue
        state = datum.dom_state
        code = ""
        from ..html.typeset import normalize_math_text

        if span and normalize_math_text(span) not in {normalize_math_text(item) for item in literals}:
            state = "unavailable"
            code = "binding.math_mismatch"
            shown = literals[0] if literals else display
            diagnostics.append(Diagnostic(
                severity, code,
                f"formula span {span!r} is not the formatted evidence value {shown!r}",
                details={**details, "span": span, "formatted": shown},
            ))
        elif state != "current":
            code = "binding.stale" if state == "stale" else "binding.unlocked"
            diagnostics.append(Diagnostic(
                severity, code, f"this occurrence uses {state} evidence", details=details,
            ))
        resolved[index] = BoundOccurrence(occurrence, datum.ref, state, display, line, code, span)
        evidence[index] = record, unit

    placeholder = _UNAVAILABLE
    if fmt == "markdown":
        rendered_source, resolved, placeholder, verified = _stage_markdown(
            path, text, markers, document, pattern, resolved, evidence, resolver.workspace, assets,
        )
        if not verified:
            diagnostics.append(Diagnostic(
                "error", _STAGE_ERROR, "move the affected bindings into ordinary Markdown prose or table cells",
            ))
    else:
        rendered_source = _replace_markers(text, markers, (
            "{" + "".join(_TEX_ESCAPE.get(char, char) for char in (item.display if item else placeholder)) + "}"
            for item in resolved
        ))

    satisfied: set[OccurrenceId] = set()
    for index, (record, unit) in evidence.items():
        item = resolved[index]
        assert item is not None
        if item.ref is None:
            diagnostics.append(Diagnostic(
                severity, _STAGE_ERROR,
                "this value changes native Markdown parsing at this location; move the binding to ordinary prose or a table cell",
                details={**locations[index], "occurrence": str(item.occurrence)},
            ))
            continue
        if item.state == "current" and not item.span:
            satisfied.add(item.occurrence)
        references[str(item.ref)] = record
        occurrence_metadata[str(item.occurrence)] = {
            "ref": str(item.ref), "state": item.state, "display": item.display, "display_unit": unit,
            "source_revision": revision, **locations[index],
        }
        usage.append(UsageRecord(str(item.occurrence), (str(item.ref),)).to_dict())

    if payload.startswith(b"\xef\xbb\xbf"):
        rendered_source = "\ufeff" + rendered_source
    projected = _rewrite_document(
        document, path, pattern, resolved, placeholder=placeholder, single_source=_source_location is None,
    )
    rendered_spans: set[str] = set()
    if fmt == "markdown":
        from ._mathbind import attach_math_spans

        projected, span_diagnostics, rendered_spans = attach_math_spans(
            projected, text, markers, resolved, severity=severity,
        )
        diagnostics.extend(span_diagnostics)
    for index, item in enumerate(resolved):
        if item is None or not item.span or item.ref is None or item.code == "binding.math_mismatch":
            continue
        if item.state == "current" and str(item.occurrence) in rendered_spans:
            satisfied.add(item.occurrence)
            continue
        if item.state != "current":
            continue
        diagnostics.append(Diagnostic(
            severity, "binding.math_unrendered",
            f"{item.occurrence} was validated, but formula span {item.span!r} has no inspection handle",
            details={"occurrence": str(item.occurrence), "span": item.span},
        ))
        occurrence_metadata[str(item.occurrence)]["state"] = "unavailable"
        resolved[index] = replace(item, state="unavailable", code="binding.math_unrendered")
    attempted = set(repeated)
    for occurrence in sorted(required_ids - satisfied, key=str):
        if occurrence not in attempted and occurrence in approved:
            continue
        diagnostics.append(Diagnostic(
            severity, "binding.required", f"required occurrence {occurrence} has no current binding",
            details={"occurrence": str(occurrence)},
        ))
    return BindingResult(
        projected,
        {"resources": references, "occurrences": occurrence_metadata},
        tuple(usage), tuple(item for item in resolved if item is not None),
        tuple(diagnostics), revision, rendered_source, fmt,
    )
