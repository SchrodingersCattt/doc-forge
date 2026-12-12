"""Check that numbers and DOIs in a draft occur in a supplied source pack.

The gate is deliberately simple and regex based.  It reports a numeric value
or DOI in the draft when the caller's source pack does not contain the same
value; an optional repair step replaces reported values with a placeholder.

This is an occurrence check, not claim verification: a value is attested
when the same value occurs anywhere in the sources, whatever it is said
about there.  A pass means "every checked value occurs in the sources",
nothing more.  See ``docs/gates.md`` for the exact rules.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Iterator

from ..output import validate_output_path
from ..publish import VerificationError, _same_file, publish_file, staged_output

RULE_NUMBER = "evidence.unattested-number"
RULE_DOI = "evidence.unattested-doi"
DEFAULT_PLACEHOLDER = "[未提供]"
TEXT_SUFFIXES = frozenset({".txt", ".md", ".csv", ".json", ".tex", ".tsv"})
YEAR_MODES = ("skip", "check")
YEAR_RANGE = (1900, 2099)

# Unit atoms recognised after a number.  Single letters that are common in
# prose labels (A, S, d, l) are left out on purpose; add them with the
# ``units`` config key when a source pack needs them.
DEFAULT_UNITS = (
    "%", "％", "‰", "wt%", "at%", "vol%", "ppm", "ppb",
    "°C", "℃", "°F", "°", "K", "mK",
    "fg", "pg", "ng", "µg", "μg", "ug", "mg", "g", "kg",
    "pL", "nL", "µL", "μL", "uL", "mL", "ml", "L",
    "pm", "nm", "µm", "μm", "um", "mm", "cm", "m", "km", "Å", "Å",
    "fs", "ps", "ns", "µs", "μs", "us", "ms", "s", "min", "h",
    "Hz", "kHz", "MHz", "GHz", "THz",
    "meV", "eV", "keV", "MeV", "J", "kJ", "MJ", "cal", "kcal",
    "mW", "W", "kW", "MW", "mV", "V", "kV", "mA", "µA", "μA", "nA", "Ω", "kΩ",
    "mol", "mmol", "µmol", "μmol", "nmol", "M", "mM", "µM", "μM", "nM", "pM",
    "Pa", "hPa", "kPa", "MPa", "GPa", "bar", "mbar", "atm", "Torr",
    "Da", "kDa", "dB", "rpm",
)

# Harmless spelling variants, applied after NFKC normalisation (which already
# maps ℃ to °C, ％ to %, µ to μ and superscript digits to ASCII digits).
UNIT_ALIASES = {
    "ml": "mL", "μl": "μL", "ul": "μL", "ug": "μg", "um": "μm", "us": "μs",
    "uL": "μL", "uM": "μM",
}

COMPARATORS = {
    "<=": "≤", "⩽": "≤", "≤": "≤", ">=": "≥", "⩾": "≥", "≥": "≥",
    "<": "<", ">": ">", "=": "=", "≈": "≈", "~": "≈", "∼": "≈", "±": "±", "+/-": "±",
}

DOI_RE = re.compile(r"(?<![A-Za-z0-9])10\.[0-9]{4,9}/[-._;()/:A-Za-z0-9]+")

_SP = r"[ \t   ]"
_MANTISSA = r"(?:[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?![0-9]|\.[0-9])"
_UNCERTAINTY = r"(?:\([0-9]{1,4}\))?"
_EXPONENT = (
    r"(?:[eE][-+−]?[0-9]+"
    rf"|{_SP}?[×xX·*]{_SP}?10(?:\^\{{?[-+−]?[0-9]+\}}?|[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+))?"
)
_LABEL = r"(?<![A-Za-z0-9_])(?P<label>[A-Za-z](?:_\{?[A-Za-z0-9]+\}?|[0-9])?)"
_OPS = "|".join(re.escape(op) for op in sorted(COMPARATORS, key=len, reverse=True))
_POWER = r"(?:\^?\{?[-−]?[0-9]\}?|[⁻]?[¹²³])?"

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`)(?:(?!\n[ \t]*\n)[\s\S])+?(?<!`)\1(?!`)")
_LINK_TARGET_RE = re.compile(r"\]\((?:<[^>\n]*>|[^()\s]*(?:\([^()\s]*\)[^()\s]*)*)(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\s*\)")
_REF_DEFINITION_RE = re.compile(r"^ {0,3}\[[^\]\n]+\]:[ \t]*\S+.*$", re.MULTILINE)
_URL_RE = re.compile(r"(?:\b(?:https?|ftp)://|\bwww\.)[^\s<>\"'`]+")
_HEADING_NUMBER_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+(?P<num>(?:[0-9]+\.)*[0-9]+\.?)(?=[ \t]|$)", re.MULTILINE)
_CITATION_RE = re.compile(
    r"\[[ \t]*[0-9]+(?:[ \t]*[-–—,;][ \t]*[0-9]+)*[ \t]*\]"
    r"|\[@[^\]\n]*\]|\[\^[^\]\n]*\]"
    r"|\\(?:[cC]ite[A-Za-z]*|ref|eqref|autoref|[cC]ref|label|url|href|includegraphics|input|include)\*?(?:\[[^\]\n]*\])*\{[^{}\n]*\}"
)
_XREF_ITEM = r"\(?S?[0-9]+[A-Za-z]?(?:\.[0-9]+)*[A-Za-z]?\)?"
_XREF_ITEM_RE = re.compile(_XREF_ITEM)
_XREF_SEP_RE = re.compile(r"[ \t]*(?:[-–—,&]|and|to)[ \t]*")
_COMPARATOR_AFTER_RE = re.compile(rf"{_SP}*(?:{_OPS})")
_XREF_WORDS = (
    r"(?<![A-Za-z])(?i:(?:Supplementary|Extended[ \t]Data)[ \t]+)?"
    r"(?i:Figures?|Figs?\.?|Tables?|Tabs?\.|Equations?|Eqs?\.?|Sections?|Secs?\.|Sects?\.|Schemes?|Charts?|Chapters?|Appendix|Algorithms?)"
    r"|§§?"
)

# Mask codes, in increasing priority.
_MASK_LABEL = 1  # numbers ignored, DOIs still checked
_MASK_LINK = 2   # numbers ignored, DOIs reported but never rewritten
_MASK_CODE = 3   # numbers and DOIs ignored


@dataclass(frozen=True)
class EvidenceConfig:
    """Options for :func:`check_evidence` and :func:`repair_unattested`."""

    placeholder: str = DEFAULT_PLACEHOLDER
    units: tuple[str, ...] = ()
    years: str = "skip"
    reference_labels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.placeholder, str) or not self.placeholder.strip() or "\n" in self.placeholder:
            raise ValueError("evidence placeholder must be a non-empty single-line string")
        for key in ("units", "reference_labels"):
            if any(not isinstance(item, str) or not item.strip() for item in getattr(self, key)):
                raise ValueError(f"evidence {key} must be non-empty strings")
        if self.years not in YEAR_MODES:
            raise ValueError(f"evidence years must be one of {', '.join(YEAR_MODES)}")


@dataclass(frozen=True)
class EvidenceFinding:
    path: str
    line: int
    rule: str
    message: str
    token: str
    start: int
    end: int
    replaceable: bool = True


@dataclass(frozen=True)
class _Token:
    start: int
    end: int
    text: str
    label: str
    op: str
    value: str
    unit: str
    significant: bool


@dataclass
class _Attested:
    values: dict[str, set[tuple[str, str, str]]] = field(default_factory=dict)
    dois: set[str] = field(default_factory=set)


def load_evidence_config(path: Path | None = None) -> EvidenceConfig:
    """Load evidence options from JSON.

    Keys (``placeholder``, ``units``, ``years``, ``reference_labels``) live
    at the top level, or under ``evidence`` when the file is shared with other
    gates.  Unknown keys are an error so that a typo never silently falls
    back to a default.
    """

    if path is None:
        return EvidenceConfig()
    payload: Any = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("evidence gate config must be a JSON object")
    section = payload.get("evidence", payload)
    if not isinstance(section, dict):
        raise ValueError("evidence gate config 'evidence' must be a JSON object")
    unknown = sorted(set(section) - {"placeholder", "units", "years", "reference_labels"})
    if unknown:
        raise ValueError(f"unknown evidence gate config keys: {', '.join(unknown)}")
    lists = {}
    for key in ("units", "reference_labels"):
        value = section.get(key, [])
        if not isinstance(value, list):
            raise ValueError(f"evidence {key} must be a list of strings")
        lists[key] = tuple(value)
    return EvidenceConfig(
        placeholder=section.get("placeholder", DEFAULT_PLACEHOLDER),
        units=lists["units"],
        years=section.get("years", "skip"),
        reference_labels=lists["reference_labels"],
    )


def _token_re(units: Iterable[str]) -> re.Pattern[str]:
    atoms = sorted({*DEFAULT_UNITS, *units}, key=len, reverse=True)
    atom = "(?:" + "|".join(re.escape(item) for item in atoms) + ")"
    unit = rf"{atom}{_POWER}(?:{_SP}?[/·⋅]{_SP}?{atom}{_POWER})*"
    number = rf"(?:(?<![A-Za-z0-9_.)\]])[-−](?=\.?[0-9]))?(?<![A-Za-z0-9_.])(?:{_MANTISSA}){_UNCERTAINTY}{_EXPONENT}"
    return re.compile(
        rf"(?:(?:{_LABEL}{_SP}*)?(?P<op>{_OPS}){_SP}*)?"
        rf"(?P<num>{number})"
        # Without a unit the number must not run into a word or a file
        # extension (``3D``, ``2nd``, ``0012.png``).
        rf"(?:{_SP}?(?P<unit>{unit})(?![A-Za-z0-9_])|(?![A-Za-z_]|\.[A-Za-z]))"
    )


def _xref_re(extra: Iterable[str]) -> re.Pattern[str]:
    words = _XREF_WORDS + "".join(f"|{re.escape(item)}" for item in sorted(extra, key=len, reverse=True))
    return re.compile(rf"(?:{words})[ \t ~]*(?P<item>{_XREF_ITEM})")


def _reads_as_value(text: str, item: re.Match[str], first: str, pattern: re.Pattern[str]) -> bool:
    """Return whether a number that continues a cross-reference list is a value."""

    token = pattern.match(text, item.start() + re.search(r"[0-9]", item.group()).start())
    if token is None:
        return False  # runs into a word (``3a``) or follows ``S``: a label
    num, unit = token.group("num"), token.group("unit")
    # A single letter right after the number is a panel letter only when the
    # first label has one too (``Figures 3g and 3h``, but ``Figure 2 and 85K``).
    panel = (
        bool(re.search(r"[0-9][A-Za-z]", first))
        and re.fullmatch(r"[A-Za-z]", unit or "") is not None
        and token.start("unit") == token.end("num")
    )
    if unit and not panel:
        return True
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", num):
        return True  # uncertainty, exponent or thousands separator
    if "." in num and "." not in first:
        return True  # ``Table 1 and 12.345``; ``Figs. 2.1-2.3`` stays a list
    return _COMPARATOR_AFTER_RE.match(text, token.end()) is not None


def _xref_spans(text: str, extra: Iterable[str], pattern: re.Pattern[str]) -> Iterator[tuple[int, int]]:
    """Yield cross-reference spans such as ``Figure 3`` or ``Figs. 2-4``.

    A list (``and``, ``to``, ``,``, ``&``, a dash) continues only with another
    label number, so ``Figure 2 and 85 K`` masks ``Figure 2`` and still
    checks ``85 K``.
    """

    for head in _xref_re(extra).finditer(text):
        first, end = head.group("item"), head.end()
        while (sep := _XREF_SEP_RE.match(text, end)) and (item := _XREF_ITEM_RE.match(text, sep.end())):
            if _reads_as_value(text, item, first, pattern):
                break
            end = item.end()
        yield head.start(), end


def _canon_unit(raw: str) -> str:
    unit = unicodedata.normalize("NFKC", raw)
    unit = re.sub(r"[\s^{}]", "", unit).replace("−", "-").replace("⋅", "·")
    return UNIT_ALIASES.get(unit, unit)


def _canon_value(raw: str) -> tuple[str, bool]:
    """Return a canonical value string and whether it needs checking on its own."""

    text = unicodedata.normalize("NFKC", raw).replace("−", "-")
    text = re.sub(r"[\s   ]", "", text)
    exponent = 0
    exp_match = re.search(r"(?:[eE]|[×xX·*]10\^?\{?)([-+]?[0-9]+)\}?$", text)
    if exp_match:
        exponent = int(exp_match.group(1))
        text = text[: exp_match.start()]
    uncertainty = ""
    unc_match = re.search(r"\(([0-9]+)\)$", text)
    if unc_match:
        uncertainty = unc_match.group(1)
        text = text[: unc_match.start()]
    grouped = "," in text
    mantissa = text.replace(",", "")
    if uncertainty:
        # The written digits carry the precision of the uncertainty: keep them.
        value = f"{mantissa}({uncertainty})" + (f"e{exponent}" if exponent else "")
        return value, True
    try:
        number = Decimal(mantissa).scaleb(exponent).normalize()
    except InvalidOperation:
        return mantissa, False
    value = format(number, "f")
    if value in {"-0", "+0"}:
        value = "0"
    digits = mantissa.lstrip("+-")
    significant = bool(exponent or exp_match or grouped or "." in digits or len(digits) >= 3)
    return value, significant


def _tokens(text: str, pattern: re.Pattern[str], config: EvidenceConfig) -> list[_Token]:
    tokens: list[_Token] = []
    for match in pattern.finditer(text):
        label = match.group("label") or ""
        op = COMPARATORS.get(match.group("op") or "", "")
        if op == "=" and not label:
            op = ""  # an unlabelled "= 5 mg" states the same thing as "5 mg"
        raw_num = match.group("num")
        unit = _canon_unit(match.group("unit")) if match.group("unit") else ""
        value, significant = _canon_value(raw_num)
        if not (unit or op or label):
            digits = raw_num.lstrip("-−")
            if (
                config.years == "skip"
                and re.fullmatch(r"[0-9]{4}", digits)
                and digits == raw_num
                and YEAR_RANGE[0] <= int(digits) <= YEAR_RANGE[1]
            ):
                significant = False
        else:
            significant = True
        start = match.start("num")
        end = match.end("unit") if match.group("unit") else match.end("num")
        tokens.append(_Token(start, end, text[match.start():end], label, op, value, unit, significant))
    return tokens


def _strip_doi(raw: str) -> str:
    doi = raw.rstrip(".,;:")
    while doi.endswith(")") and doi.count("(") < doi.count(")"):
        doi = doi[:-1].rstrip(".,;:")
    return doi


def _mask(text: str, config: EvidenceConfig, pattern: re.Pattern[str]) -> bytearray:
    """Mark characters that the number scan must ignore in a Markdown/TeX draft."""

    mask = bytearray(len(text))

    def mark(start: int, end: int, code: int) -> None:
        for index in range(start, end):
            if mask[index] < code:
                mask[index] = code

    offset = 0
    fence: str | None = None
    fence_start = 0
    fenced: list[tuple[int, int]] = []
    for line in text.splitlines(keepends=True):
        match = _FENCE_RE.match(line)
        if fence is None and match:
            fence, fence_start = match.group(1), offset
        elif fence is not None and match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence) and not line[match.end():].strip():
            fenced.append((fence_start, offset + len(line)))
            fence = None
        offset += len(line)
    if fence is not None:
        fenced.append((fence_start, len(text)))  # an unclosed fence runs to the end
    # Blank fenced blocks out before looking for inline code, so a fence can
    # never pair with a stray backtick in the prose that follows it.
    scan = text
    for start, end in fenced:
        mark(start, end, _MASK_CODE)
        scan = scan[:start] + re.sub(r"[^\n]", " ", scan[start:end]) + scan[end:]
    for match in _INLINE_CODE_RE.finditer(scan):
        mark(match.start(), match.end(), _MASK_CODE)
    for regex in (_LINK_TARGET_RE, _REF_DEFINITION_RE, _URL_RE):
        for match in regex.finditer(text):
            mark(match.start(), match.end(), _MASK_LINK)
    for match in _HEADING_NUMBER_RE.finditer(text):
        mark(match.start("num"), match.end("num"), _MASK_LABEL)
    for match in _CITATION_RE.finditer(text):
        mark(match.start(), match.end(), _MASK_LABEL)
    for start, end in _xref_spans(text, config.reference_labels, pattern):
        mark(start, end, _MASK_LABEL)
    return mask


def _attested(source_text: str, pattern: re.Pattern[str], config: EvidenceConfig) -> _Attested:
    found = _Attested()
    doi_spans = []
    for match in DOI_RE.finditer(source_text):
        found.dois.add(_strip_doi(match.group(0)).lower())
        doi_spans.append((match.start(), match.end()))
    for token in _tokens(source_text, pattern, config):
        if any(start <= token.start < end for start, end in doi_spans):
            continue
        found.values.setdefault(token.value, set()).add((token.label, token.op, token.unit))
    return found


def _is_attested(token: _Token, attested: _Attested) -> bool:
    forms = attested.values.get(token.value)
    if not forms:
        return False
    if not (token.unit or token.op or token.label):
        return True  # a bare value is attested by the same value anywhere
    return any(
        unit == token.unit and (not token.op or op == token.op) and (not token.label or label == token.label)
        for label, op, unit in forms
    )


def _line(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def check_evidence(
    text: str,
    source_text: str,
    *,
    path: str = "<draft>",
    config: EvidenceConfig | None = None,
) -> list[EvidenceFinding]:
    """Return numbers and DOIs in *text* that *source_text* does not attest."""

    config = config or EvidenceConfig()
    pattern = _token_re(config.units)
    attested = _attested(source_text, pattern, config)
    mask = _mask(text, config, pattern)
    findings: list[EvidenceFinding] = []
    for match in DOI_RE.finditer(text):
        doi = _strip_doi(match.group(0))
        start, end = match.start(), match.start() + len(doi)
        level = max(mask[start:end])
        mark_end = match.end()
        for index in range(start, mark_end):
            mask[index] = max(mask[index], _MASK_LABEL)
        if level >= _MASK_CODE or doi.lower() in attested.dois:
            continue
        replaceable = level < _MASK_LINK
        message = f"DOI {doi} does not appear in the sources"
        if not replaceable:
            message += " (inside a link or URL; never rewritten)"
        findings.append(EvidenceFinding(path, _line(text, start), RULE_DOI, message, doi, start, end, replaceable))
    for token in _tokens(text, pattern, config):
        if not token.significant or max(mask[token.start:token.end]):
            continue
        if _is_attested(token, attested):
            continue
        shown = re.sub(r"\s+", " ", token.text.strip())
        findings.append(
            EvidenceFinding(path, _line(text, token.start), RULE_NUMBER, f"value {shown!r} does not appear in the sources", shown, token.start, token.end)
        )
    findings.sort(key=lambda item: item.start)
    return findings


def apply_placeholder(text: str, findings: Iterable[EvidenceFinding], placeholder: str = DEFAULT_PLACEHOLDER) -> str:
    """Replace each replaceable finding span in *text* with *placeholder*.

    A space is inserted when the placeholder ends with ``]`` and the next
    character is ``(``, ``[`` or ``:``, so the result can never become
    Markdown link, reference-link or link-definition syntax.
    """

    out = text
    for finding in sorted((item for item in findings if item.replaceable), key=lambda item: item.start, reverse=True):
        replacement = placeholder
        if placeholder.endswith("]") and out[finding.end:finding.end + 1] in {"(", "[", ":"}:
            replacement += " "
        out = out[: finding.start] + replacement + out[finding.end:]
    return out


def repair_unattested(
    text: str,
    source_text: str,
    *,
    path: str = "<draft>",
    config: EvidenceConfig | None = None,
) -> tuple[str, list[EvidenceFinding]]:
    """Return *text* with unattested values replaced, plus every finding.

    The findings include values that were reported but not rewritten (DOIs
    inside link targets or URLs); callers must still treat any finding as a
    gate failure.
    """

    config = config or EvidenceConfig()
    findings = check_evidence(text, source_text, path=path, config=config)
    return apply_placeholder(text, findings, config.placeholder), findings


def read_text_strict(path: Path) -> str:
    """Decode *path* as UTF-8 (an optional BOM is dropped) or raise ValueError."""

    try:
        return path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path}: not valid UTF-8 ({exc.reason} at byte {exc.start})") from exc


def _directory_text_files(path: Path) -> list[Path]:
    return sorted(item for item in path.rglob("*") if item.is_file() and item.suffix.lower() in TEXT_SUFFIXES)


def select_source_files(paths: Iterable[Path], *, exclude: Iterable[Path] = ()) -> tuple[list[Path], list[Path]]:
    """Return ``(files, skipped)``: the source files to read and the excluded ones.

    *exclude* names files that must never count as evidence, such as the
    draft being checked.  A file inside a source directory that is, or
    aliases, an excluded file is skipped and returned in ``skipped``; naming
    one directly is an error.  Other errors are those of :func:`read_sources`.
    """

    excluded = [Path(item) for item in exclude]

    def is_excluded(path: Path) -> bool:
        return any(_same_file(path, item) for item in excluded)

    files: list[Path] = []
    skipped: list[Path] = []
    for path in paths:
        if path.is_dir():
            found = _directory_text_files(path)
            kept = []
            for child in found:
                (skipped if is_excluded(child) else kept).append(child)
            if not kept:
                extra = " besides excluded files" if found else ""
                raise ValueError(f"source directory has no text files{extra} ({', '.join(sorted(TEXT_SUFFIXES))}): {path}")
            files.extend(kept)
        elif path.is_file():
            if is_excluded(path):
                raise ValueError(f"source file is excluded from the sources (it is the file being checked): {path}")
            if path.suffix.lower() not in TEXT_SUFFIXES:
                raise ValueError(f"unsupported source file type {path.suffix or '(none)'}: {path}; supported: {', '.join(sorted(TEXT_SUFFIXES))}")
            files.append(path)
        else:
            raise FileNotFoundError(f"source path not found: {path}")
    return files, skipped


def read_sources(paths: Iterable[Path], *, exclude: Iterable[Path] = ()) -> str:
    """Concatenate the text of source files and directories.

    A missing path, a directly named file whose suffix is not in
    ``TEXT_SUFFIXES``, a directory without any such file, and a file that is
    not valid UTF-8 are errors.  Inside a directory, files with other
    suffixes (PDF, images, office files) are skipped.  Pass the draft in
    *exclude* so that it can never attest itself; see
    :func:`select_source_files`.
    """

    files, _ = select_source_files(paths, exclude=exclude)
    return "\n".join(read_text_strict(path) for path in files)


def _evidence_path_error(draft: Path, sources: Iterable[Path], output: Path | None, config: Path | None) -> str | None:
    """Return why the ``gate evidence`` paths are unsafe, or None.

    Identity checks use the shared helpers: a ``--sources`` file must not be
    the draft, and *output* must pass :func:`docforge.output.validate_output_path`
    against the draft, the config, each source file and each text file inside
    a source directory (path, symlink, case and hard-link aliases).
    """

    sources = list(sources)
    for source in sources:
        if source.is_file() and _same_file(source, draft):
            return f"--sources must not name the draft itself: {source}"
    if output is None:
        return None
    if output.is_dir():
        return f"--output is a directory: {output}"
    try:
        validate_output_path(output, label="--output")
    except ValueError as exc:
        return str(exc)
    inputs: list[tuple[str, Path]] = [("--output must not be the draft itself", draft)]
    if config is not None:
        inputs.append(("--output must not be the --config file", config))
    for source in sources:
        for item in _directory_text_files(source) if source.is_dir() else [source]:
            inputs.append((f"--output must not overwrite a source file: {item}", item))
    for problem, item in inputs:
        try:
            validate_output_path(output, label="--output", sources=[item])
        except ValueError:
            return problem
    return None


def _publish_repaired(path: Path, text: str) -> None:
    """Publish the repaired draft at *path* via a staged file and ``os.replace``.

    The staged bytes are checked against *text* before they replace *path*;
    a failure leaves an existing *path* unchanged.
    """

    data = text.encode("utf-8")

    def verify(staged: Path) -> None:
        if staged.read_bytes() != data:
            raise VerificationError(f"staged repaired draft does not match the repaired text: {path}")

    with staged_output(path) as staged:
        staged.write_bytes(data)
        publish_file(staged, path, verify=verify, overwrite=True)
