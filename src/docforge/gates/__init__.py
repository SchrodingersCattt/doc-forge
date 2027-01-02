"""Project-neutral CI gates for text and TeX source repositories."""

from .abbreviations import AbbreviationFinding, check_abbreviations, load_abbreviation_whitelist
from .captions import (
    CaptionPolicy,
    apply_caption_layout,
    caption_gate,
    measure_captions,
    run_caption_layout,
    validate_caption_policy,
)
from .evidence import (
    EvidenceConfig,
    EvidenceFinding,
    check_evidence,
    load_evidence_config,
    read_sources,
    repair_unattested,
)
from .figures import check_figure_freshness
from .references import ReferenceIssue, audit_references
from .render import counts_as_pass, layout_gate
from .style import StyleFinding, baseline_payload, check_style, load_style_config, unresolved

__all__ = [
    "CaptionPolicy",
    "apply_caption_layout",
    "run_caption_layout",
    "caption_gate",
    "measure_captions",
    "validate_caption_policy",
    "AbbreviationFinding",
    "ReferenceIssue",
    "audit_references",
    "counts_as_pass",
    "layout_gate",
    "check_abbreviations",
    "load_abbreviation_whitelist",
    "StyleFinding",
    "baseline_payload",
    "check_style",
    "load_style_config",
    "unresolved",
    "EvidenceConfig",
    "EvidenceFinding",
    "check_evidence",
    "load_evidence_config",
    "read_sources",
    "repair_unattested",
    "check_figure_freshness",
]
