"""Observation coverage: does every expected case have an observation?

Coverage compares identities.  The expected population is a set of case ids;
the observations are keyed records; an optional exclusions table lists cases
that were left out of the reduction, each with a reason.  The number of rows,
files or images never enters the verdict: six rows for five cases is a
duplicate, not extra coverage.

The check is always computed over every id.  Only the *listing* of ids in a
report is cut short for large populations, and the report says so.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ..contracts import Digest, digest_json


MAX_LISTED = 50

# Categories whose ids are listed in a report, in the order they are reported.
LISTED_CATEGORIES = (
    "missing", "unexpected", "duplicates", "excluded", "excluded_without_reason", "population_duplicates",
    "exclusion_duplicates",
)
# A coverage report passes only when all of these counts are zero.
_FAILING_COUNTS = (
    "missing", "unexpected", "duplicates", "excluded_without_reason", "population_duplicates",
    "exclusion_duplicates", "invalid_population_ids", "invalid_observation_ids", "invalid_exclusion_ids",
)
_EXPLANATIONS = {
    "missing": "expected case(s) have no observation and no exclusion",
    "unexpected": "case(s) are observed or excluded but are not in the expected population",
    "duplicates": "case(s) have more than one observation record",
    "excluded_without_reason": "excluded case(s) give no reason",
    "population_duplicates": "case(s) are listed more than once in the expected population",
    "exclusion_duplicates": "case(s) have more than one exclusion record",
}


def case_id(value: object) -> str | None:
    """Return the identity text of a case id, or ``None`` when *value* cannot be one.

    A case id is a non-blank string or an integer.  An integer is written as
    its decimal text, so ``7`` read from JSON and ``"7"`` read from a table
    name the same case.  Nothing else is normalized: ``"07"``, ``"7 "`` and
    ``"7"`` are three different ids.
    """

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value
    return None


def quote_id(identity: str) -> str:
    """One-line ASCII rendering of an id for messages (control and non-ASCII characters are escaped)."""

    return json.dumps(identity, ensure_ascii=True)


@dataclass(frozen=True)
class CoverageReport:
    """Result of comparing an expected population with observation records.

    ``counts`` holds the exact number in every category.  ``listed`` holds at
    most ``max_listed`` ids per category, sorted; ``truncated`` names the
    categories whose listing was cut.  ``identity_digest`` is computed from
    every id in every category, so two reports with equal counts but
    different cases have different digests.

    The three artifact digests say which versions of the population,
    observation and exclusion artifacts were compared; an explicit id list
    has no artifact and an empty digest.
    """

    counts: Mapping[str, int]
    listed: Mapping[str, tuple[Any, ...]]
    truncated: tuple[str, ...]
    min_count: int
    max_listed: int
    identity_digest: Digest
    population_digest: str = ""
    observations_digest: str = ""
    exclusions_digest: str = ""
    passed: bool = field(init=False)

    def __post_init__(self) -> None:
        clean = all(self.counts[name] == 0 for name in _FAILING_COUNTS)
        object.__setattr__(self, "passed", clean and self.counts["included"] >= self.min_count)

    def problems(self) -> tuple[str, ...]:
        """One line per reason the coverage does not pass, naming the cases involved."""

        lines: list[str] = []
        for name, explanation in _EXPLANATIONS.items():
            count = self.counts[name]
            if not count:
                continue
            shown = ", ".join(quote_id(item) for item in self.listed[name])
            suffix = f" (first {len(self.listed[name])} of {count} listed)" if name in self.truncated else ""
            lines.append(f"{count} {explanation}: {shown}{suffix}")
        for source in ("population", "observation", "exclusion"):
            count = self.counts[f"invalid_{source}_ids"]
            if count:
                lines.append(f"{count} {source} record(s) have no usable case id (a non-blank string or an integer)")
        if self.counts["included"] < self.min_count:
            lines.append(
                f"{self.counts['included']} expected case(s) are observed and not excluded; "
                f"at least {self.min_count} are required"
            )
        return tuple(lines)

    def metrics(self) -> dict[str, Any]:
        """The values a receipt records: exact counts, the minimum and the identity digest."""

        return {"counts": dict(self.counts), "min_count": self.min_count, "identity_digest": self.identity_digest}

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "counts": dict(self.counts),
            "listed": {
                name: [list(item) if isinstance(item, tuple) else item for item in items]
                for name, items in self.listed.items()
            },
            "truncated": list(self.truncated),
            "max_listed": self.max_listed,
            "min_count": self.min_count,
            "identity_digest": self.identity_digest,
            "population_digest": self.population_digest,
            "observations_digest": self.observations_digest,
            "exclusions_digest": self.exclusions_digest,
        }


def compute_coverage(
    population: Iterable[Any],
    observations: Iterable[Any],
    *,
    key: str,
    exclusions: Iterable[Any] | None = None,
    exclusion_key: str = "",
    reason_key: str = "reason",
    allow_excluded: bool = False,
    min_count: int = 1,
    max_listed: int = MAX_LISTED,
    population_digest: str = "",
    observations_digest: str = "",
    exclusions_digest: str = "",
) -> CoverageReport:
    """Compare the expected *population* with the keyed *observations*.

    * ``missing``: expected, not observed and not excluded.
    * ``unexpected``: observed or excluded, but not in the population.
    * ``duplicates``: observed more than once.
    * ``excluded``: expected and listed in *exclusions* with a reason.  Such a
      case may also have an observation record (a failed run that is kept for
      inspection); it does not count as included.
    * ``excluded_without_reason``: expected and listed without a reason.
    * ``exclusion_duplicates``: listed more than once in the exclusions.
    * ``population_duplicates``: listed more than once in the population.
    * ``included``: expected, observed and not excluded.  ``min_count``
      applies to this number.

    *exclusions* are read only when ``allow_excluded`` is true.  A record
    without a usable id (see ``case_id``) is counted, never skipped.
    """

    if isinstance(min_count, bool) or not isinstance(min_count, int) or min_count < 1:
        raise ValueError(f"coverage min_count must be an integer of at least 1: {min_count!r}")
    if isinstance(max_listed, bool) or not isinstance(max_listed, int) or max_listed < 1:
        raise ValueError(f"coverage max_listed must be an integer of at least 1: {max_listed!r}")
    invalid = {"population": 0, "observation": 0, "exclusion": 0}

    expected_counts: Counter[str] = Counter()
    for value in population:
        identity = case_id(value)
        if identity is None:
            invalid["population"] += 1
        else:
            expected_counts[identity] += 1

    observed_counts: Counter[str] = Counter()
    records = 0
    for record in observations:
        records += 1
        identity = case_id(record.get(key)) if isinstance(record, Mapping) else None
        if identity is None:
            invalid["observation"] += 1
        else:
            observed_counts[identity] += 1

    reasons: dict[str, list[str]] = {}
    if allow_excluded and exclusions is not None:
        for record in exclusions:
            identity = case_id(record.get(exclusion_key or key)) if isinstance(record, Mapping) else None
            if identity is None:
                invalid["exclusion"] += 1
                continue
            reason = record.get(reason_key)
            reason = reason.strip() if isinstance(reason, str) else ""
            reasons.setdefault(identity, []).append(reason)

    expected, observed, excluded_ids = set(expected_counts), set(observed_counts), set(reasons)
    full: dict[str, list[Any]] = {
        "missing": sorted(expected - observed - excluded_ids),
        "unexpected": sorted((observed | excluded_ids) - expected),
        "duplicates": sorted(identity for identity, count in observed_counts.items() if count > 1),
        "excluded": sorted((identity, items[0]) for identity, items in reasons.items()
                           if len(items) == 1 and items[0] and identity in expected),
        "excluded_without_reason": sorted(identity for identity, items in reasons.items()
                                          if "" in items and identity in expected),
        "population_duplicates": sorted(identity for identity, count in expected_counts.items() if count > 1),
        "exclusion_duplicates": sorted(identity for identity, items in reasons.items() if len(items) > 1),
    }
    counts = {
        "expected": len(expected),
        "records": records,
        "observed": len(observed),
        "included": len((expected & observed) - excluded_ids),
        **{name: len(items) for name, items in full.items()},
        "invalid_population_ids": invalid["population"],
        "invalid_observation_ids": invalid["observation"],
        "invalid_exclusion_ids": invalid["exclusion"],
    }
    identity_digest = digest_json({
        "expected": sorted(expected),
        "observed": [[identity, observed_counts[identity]] for identity in sorted(observed)],
        "exclusion_records": [[identity, sorted(items)] for identity, items in sorted(reasons.items())],
        **{name: [list(item) if isinstance(item, tuple) else item for item in items] for name, items in full.items()},
    })
    return CoverageReport(
        counts=counts,
        listed={name: tuple(items[:max_listed]) for name, items in full.items()},
        truncated=tuple(name for name in LISTED_CATEGORIES if len(full[name]) > max_listed),
        min_count=min_count,
        max_listed=max_listed,
        identity_digest=identity_digest,
        population_digest=population_digest,
        observations_digest=observations_digest,
        exclusions_digest=exclusions_digest,
    )


__all__ = ["LISTED_CATEGORIES", "MAX_LISTED", "CoverageReport", "case_id", "compute_coverage", "quote_id"]
