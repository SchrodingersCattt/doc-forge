# Scientific arguments (`docforge.arguments`)

`docforge.arguments` lets an author state, explicitly and coarsely, which
statement rests on which evidence and how statements relate, and gives the
tooling deterministic checks on those statements: do the anchors still point
at one block of the document, is each piece of evidence still the version
that was assessed, and does an attributed review exist for exactly those
versions.

What the checks do **not** establish:

- **No claim extraction.** Nothing is read out of the prose. A claim exists
  because the author declared it in the sidecar file; a sentence that is not
  declared is not a claim to this package, and a declared claim is not
  checked against what the sentence says.
- **A connective alone establishes nothing.** A relation exists only because
  the author declared it. A word such as "therefore" can be named as the place
  where the relation is shown to the reader, but the word does not create the
  relation, its absence does not remove one, and a causal claim may have no
  connective at all.
- **No judgment of scientific validity.** The checks do not decide whether
  evidence supports a claim, whether a `cause` relation describes a real
  cause, or whether a review was right. A valid chain of calculations is not
  proof of a mechanism. Scientific judgments are recorded as attributable
  reviews; the checks verify only that such a review exists, for which
  versions, and who gave it.

When evidence changes, the claims resting on it become *candidates for
reassessment*. Their text, their conclusion and their recorded versions are
never changed by a check.

Every Python block on this page is executed by `tests/test_arguments_docs.py`,
in order, in one namespace, inside an empty working directory.

## The argument graph

The graph is a sidecar file written by the author, schema
`docforge.arguments.v1`, by default `docforge.arguments.json`. A `.yaml` or
`.yml` file is read and written with PyYAML (the `pipeline` extra) when it is
installed; YAML is loaded with a safe loader and a repeated key is refused, as
it is in JSON.

```json
{
  "schema": "docforge.arguments.v1",
  "claims": [
    {
      "id": "rise",
      "kind": "observation",
      "statement": "The signal rises with temperature.",
      "scope": "between 280 K and 320 K",
      "assumptions": ["the sensor response is linear"],
      "limitations": ["one sample"],
      "anchors": [{"document": "main", "label": "par:rise", "quote": "signal rises"}],
      "evidence": [{"ref": "data:series.signal", "role": "supports", "version": null}]
    }
  ],
  "relations": [
    {
      "id": "r1", "type": "inference", "source": "rise", "target": "active",
      "anchor": {"document": "main", "label": "par:rise", "quote": "signal rises", "connective": "therefore"},
      "note": "optional free text"
    }
  ]
}
```

**Claim** (`Claim`):

| Field | Meaning |
| --- | --- |
| `id` | Logical id (the `docforge.contracts` grammar). |
| `statement` | Short restatement for inspection. The document prose stays the canonical wording. |
| `kind` | `observation`, `result`, `interpretation`, `mechanism`, `limitation` (`CLAIM_KINDS`), or any other logical id: the vocabulary is open. |
| `scope` | Free text: the conditions under which the claim is asserted. |
| `assumptions`, `limitations` | Lists of free text. |
| `anchors` | Where the claim appears: a list of anchors (below). |
| `evidence` | List of `{ref, role, version}`. `ref` is unversioned `ResourceRef` text of kind `data`, `figure` (a panel is `figure:<id>/<panel>`), `claim` or `receipt`. `role` is `supports`, `qualifies`, `contradicts` or `context`, the author's declaration. `version` is the digest of the evidence version that was last assessed, or `null`. |
| `review` | Optional `{path, digest}`: the review receipt, relative to the receipts root, and its digest (see [Reviews](#reviews)). |

**Anchor** (`Anchor`) has `document`, either `block` or `label`, and optional
`quote` and `block_digest`. `document` is the logical id of a supplied
`SemanticDocument`. Use a source label such as `\label{par:rise}` where the
reader supports labels. An explicitly assigned block id outside the
positional `b1`, `b2`, etc. range also identifies a stable anchor.

For positional ids, store the complete block's `block_digest` when you
declare the anchor. Call `docforge.arguments.block_anchor_digest(block)`
on the source tree. It hashes the block's semantic projection, including
formatting, attributes, and nested content, while excluding node ids and
source positions. The recorded digest must match the named block and be
unique in that document. An optional `quote` is a reader-facing excerpt
that can help locate candidates. It can be used alone with explicit
source labels or stable block ids.

Existing positional anchors with an excerpt or a bare block id need a
source label or a digest of the original reviewed block. Confirm the
block against the reviewed source before recording the digest. Missing
verification yields `argument.anchor.unpinned`, a warning in draft and
an error under `--strict`. The inspector leaves that anchor unattached.

**Relation** (`Relation`): `{id, type, source | text, target, anchor?, note?}`.
Read every relation as "*source* *type* *target*":

| Type | Direction | Carries dependence |
| --- | --- | --- |
| `support` | the source supports the target | yes |
| `inference` | the target is inferred from the source | yes |
| `cause` | the source is stated as the cause of the target | yes |
| `explanation` | the source is stated as the explanation of the target | yes |
| `condition` | the target holds under the source (a claim, or free `text`) | yes |
| `assumption` | the target assumes the source (a claim, or free `text`) | yes |
| `association` | none | no |
| `contrast` | none | no |
| `contradiction` | none | no |

`RELATION_TYPES` and `DEPENDENCE_RELATION_TYPES` export these lists. A
relation of a dependence type makes the target rest on the source: a change to
the source makes the target a candidate for reassessment.

A relation's optional `anchor` is a `RelationAnchor`: an anchor plus
`connective`, the word or phrase in that block where the relation is shown.
It must occur in the block's own text as a whole word, compared without regard
to case (whitespace inside a phrase matches any whitespace). When it occurs
more than once the anchor gives `occurrence` (counted from 1) and `of` (the
number of occurrences it was written for); when the block later holds a
different number of occurrences the anchor is reported as ambiguous, because an
index into changed text cannot be trusted.

### Validation

`ArgumentGraph(...)`, `ArgumentGraph.from_dict` and `load_graph` raise
`ValueError` naming the offending id for: an unknown schema, unknown or
missing fields, wrong types; an invalid claim, relation or document id;
duplicate claim or relation ids; a relation or an evidence entry that names an
unknown claim; a malformed evidence reference, one of another kind, one that
carries `@version` (the version belongs in `version`), a claim cited with a
part or selector, an unknown evidence role or a malformed version digest; the
same evidence cited twice and a claim citing itself; claims citing each other
as evidence in a cycle or a mixed cycle in which an evidence citation and
dependence relations would require a claim to pin itself transitively;
a self-relation; an unknown relation type; a
`condition`/`assumption` without exactly one of `source` and `text`, and
`text` on any other type; the same directed relation declared twice; the same
symmetric relation declared twice in either direction, and a pair declared
both a `contrast` and a `contradiction`; an anchor with an empty document,
with neither or both of `block` and `label`, the same block anchored twice by
one claim; a malformed block digest or a digest supplied with a label;
an empty connective, `occurrence` without `of` (or the reverse), a
non-positive count or an `occurrence` larger than `of`; an empty statement or
an empty assumption or limitation entry; a review path that is absolute or
escapes its root, or a malformed review digest.

```python
from pathlib import Path

from docforge.arguments import (
    Anchor, ArgumentGraph, Claim, Evidence, Relation, RelationAnchor, block_anchor_digest, load_graph,
    read_sources, write_graph,
)
from docforge.contracts import digest_bytes

V1, V2 = digest_bytes(b"series, first run"), digest_bytes(b"series, second run")
F1 = digest_bytes(b"fit figure")

workspace = Path("workspace")
workspace.mkdir()
(workspace / "main.md").write_text(
    "# Results\n\n"
    "The signal rises with temperature, therefore the rate is thermally activated.\n",
    encoding="utf-8",
)

documents = read_sources(workspace, {"main": "main.md"})
results_block_digest = block_anchor_digest(documents["main"].blocks[1])
graph = ArgumentGraph(
    claims=(
        Claim(
            "rise", "The signal rises with temperature.", "observation",
            scope="between 280 K and 320 K",
            anchors=(Anchor("main", block="b2", quote="signal rises", block_digest=results_block_digest),),
            evidence=(Evidence("data:series.signal", "supports"),),
        ),
        Claim(
            "active", "The rate is thermally activated.", "interpretation",
            anchors=(Anchor("main", block="b2", quote="thermally activated", block_digest=results_block_digest),),
            evidence=(Evidence("figure:fit/panel-a", "supports"),),
        ),
    ),
    relations=(
        Relation("r1", "inference", "active", source="rise",
                 anchor=RelationAnchor("main", "therefore", block="b2", quote="signal rises", block_digest=results_block_digest)),
    ),
)
write_graph(graph, workspace)  # docforge.arguments.json, staged and read back before it is moved into place
assert load_graph(workspace) == graph

try:
    Relation("r2", "inference", "rise", source="rise")
except ValueError as exc:
    assert "relation r2: source and target are the same claim" in str(exc)
```

`dumps_graph` serializes deterministically (sorted keys, two-space
indentation, trailing newline), so the same graph always gives the same bytes
and the same `graph.digest`.

## Checks

`check_arguments(graph, *, documents=None, evidence_versions=None,
receipts_root=None, strict=False) -> ValidationReport` runs every check.
`assess_claims(...)` returns the per-claim evidence, upstream and review states
it is based on (`ClaimAssessment`), keyed by claim id in graph order.

- `documents` maps document ids to `SemanticDocument`s (for source files, use
  `read_sources(root, {"main": "main.md"})`, which reads each file with
  `docforge.api.read` and refuses a read that reports an error).
- `evidence_versions` maps unversioned reference text to the current version
  digest. The caller supplies it (later the data and figure packages will).
  It must not contain `claim:` keys: the version of a claim comes from the
  graph (`claim_version`: what the claim says, its recorded evidence versions
  and the relations it rests on).
- `receipts_root` is the directory review receipt paths are relative to.

### Anchors and connectives

Each anchor resolves to exactly one block or is reported. A block id or label
that does not exist is **unresolved**, as is a block that no longer holds
the quote or whose complete content differs from the recorded digest.
A duplicate block id, label, or matching positional block digest is
**ambiguous**. The check can list other candidate blocks for the author
to examine. The inspector attaches only verified anchors.

A connective that does not occur in its block is unresolved; one that occurs a
number of times other than the anchor was written for is ambiguous. A
connective that occurs but lies inside formatted text (emphasis, a link) or
spans several inline nodes is reported as `argument.connective.formatted`: the
anchor is right, but it cannot be wrapped without restructuring formatted
text, so the annotation leaves it out and reports it as unresolved there.

```python
from docforge.arguments import check_arguments, read_sources

documents = read_sources(workspace, {"main": "main.md"})
report = check_arguments(graph, documents=documents)
assert not [item for item in report.diagnostics if item.code.startswith(("argument.anchor", "argument.connective"))]

moved = ArgumentGraph(
    (Claim("rise", "The signal rises.", "observation", anchors=(Anchor("main", block="b1", quote="signal rises"),)),)
)
(finding,) = [item for item in check_arguments(moved, documents=documents).diagnostics
              if item.code.startswith("argument.anchor")]
assert finding.code == "argument.anchor.unresolved" and finding.details["candidates"] == ["b2"]
```

### Evidence freshness

Each evidence entry is in one of four states (`EVIDENCE_STATES`):

| State | Meaning |
| --- | --- |
| `current` | the assessed version equals the current version |
| `stale` | they differ: the claim is a candidate for reassessment; its text and conclusion are not touched |
| `unassessed` | no assessed version is recorded on the claim |
| `unknown` | no current version is available for the reference |

The resolver supplies the version of each exact evidence reference. Supply an
entry for the selected panel or record after confirming that it exists. An
absent entry makes that evidence unknown. Reviews bind typed premises,
including conditions and assumptions, and the versions of transitive dependencies.

### Staleness through relations

A claim rests on the sources of the dependence relations that target it and on
the claims it cites as evidence. When a claim it rests on is not settled — its
evidence is stale, its review is not `current`, its current review does not
accept it, or it rests in turn on an unsettled claim — the claim gets an
`UpstreamIssue`, the warning `argument.upstream.reassess`, and is a candidate
for reassessment; a review that would otherwise be `current` is reported
`stale`. This follows chains and cycles of relations to a fixed point. Graph
validation rejects any dependence cycle that contains an explicit claim
evidence citation, since updating its assessed version would invalidate
its own dependency chain.
`association`, `contrast` and `contradiction` carry nothing.

## Reviews

`record_review(graph, claim_id, *, actor, verdict, evidence_versions, root,
relative_path, note="", overwrite=False)` writes a `docforge.contracts`
receipt and returns the graph with the claim's assessed versions and review
pointer set (the caller saves it). The receipt has kind `argument.review`,
subject `claim:<id>`, evidence level `imported` (a review is an attributed
judgment, not a recorded computation) and status `pass` for the verdict
`accepted`, `fail` for `rejected` and `needs-revision`. Its inputs bind every
evidence reference of the claim to its current version and, in role
`premise`, every claim the claim rests on through a dependence relation to
that claim's current `claim_version`. Its parameters hold the verdict, note,
and digests of the claim's content, anchors and declared premises. The actor
must be an `Actor` of
type `human` or `agent`. Recording is refused when a cited evidence reference
has no current version: nobody can attest to evidence that cannot be
identified.

A changed anchor declaration requires reassessment. If an author updates
only the position of an identical, uniquely matched block in the same
document, its unchanged `block_digest` preserves review freshness. Updating
that digest to match different block content makes the earlier receipt
stale. Existing receipts that omit anchor declarations need a fresh review
for claims with anchors.

A recorded review is in one of five states (`REVIEW_STATES`):

| State | Meaning |
| --- | --- |
| `current` | the receipt verifies and binds the current claim content, anchors, evidence versions and premises. The claim's dependencies are settled. |
| `stale` | the receipt lacks a current binding for the claim's content, anchors, evidence or premises, or an upstream claim needs reassessment. |
| `unknown` | no receipts root was given, or an evidence version is unknown |
| `invalid` | the receipt file is missing or altered, its digest is not the one recorded on the claim (a replaced receipt), or it is not a review of this claim (another kind, subject, actor type or evidence level, an unknown verdict, a verdict that does not fit the status, outputs bound) |
| `missing` | the claim records no review |

```python
from docforge.arguments import assess_claims, record_review
from docforge.contracts import Actor

versions = {"data:series.signal": V1, "figure:fit/panel-a": F1}
reviewer = Actor("human", "reviewer-a")
graph = record_review(graph, "rise", actor=reviewer, verdict="accepted", evidence_versions=versions,
                      root=workspace, relative_path="reviews/rise.json", note="checked the raw series")
graph = record_review(graph, "active", actor=reviewer, verdict="accepted", evidence_versions=versions,
                      root=workspace, relative_path="reviews/active.json")
write_graph(graph, workspace, overwrite=True)

report = check_arguments(graph, documents=documents, evidence_versions=versions, receipts_root=workspace)
assert report.status == "pass"

# New data arrives.  Both claims become candidates for reassessment; nothing in the graph changes.
changed = {"data:series.signal": V2, "figure:fit/panel-a": F1}
states = assess_claims(graph, evidence_versions=changed, receipts_root=workspace)
assert states["rise"].evidence[0].state == "stale" and states["rise"].review.state == "stale"
assert states["active"].evidence[0].state == "current"
assert states["active"].upstream[0].claim == "rise" and states["active"].review.state == "stale"
assert load_graph(workspace) == graph

# A receipt edited by hand no longer matches its digest.
receipt_file = workspace / "reviews" / "rise.json"
receipt_file.write_text(receipt_file.read_text(encoding="utf-8").replace("accepted", "rejected"), encoding="utf-8")
assert assess_claims(graph, evidence_versions=versions, receipts_root=workspace)["rise"].review.state == "invalid"
```

Trust limits: the reviewer identity is recorded as given and is not
authenticated. A receipt and a graph forged together, consistently, by someone
who can write both files cannot be told apart from real ones by a local check;
the receipt digest on the claim detects an altered or replaced receipt, not a
dishonest author.

## Diagnostic codes

Integrity problems are errors. Everything the check could not confirm is a
warning, and an error with `strict=True`. The report status is `fail` with any
error, `warn` with only warnings, otherwise `pass`. `metrics` counts claims,
relations, evidence and review states and lists the claims to reassess.

| Code | Severity |
| --- | --- |
| `argument.anchor.unresolved`, `argument.anchor.ambiguous` | error |
| `argument.connective.unresolved`, `argument.connective.ambiguous` | error |
| `argument.review.invalid` | error |
| `argument.anchor.unchecked` (document not supplied), `argument.anchor.unpinned` (bare block id) | warning / strict error |
| `argument.connective.formatted` | warning / strict error |
| `argument.evidence.stale`, `argument.evidence.unassessed`, `argument.evidence.unknown` | warning / strict error |
| `argument.upstream.reassess` | warning / strict error |
| `argument.review.missing`, `argument.review.stale`, `argument.review.unknown`, `argument.review.rejected` (current but not accepted) | warning / strict error |

`Diagnostic` redacts text that looks like an absolute path, and a selector
such as `#/rows/3` does. Messages and details therefore name evidence without
its selector; `assess_claims(...)` (and `claims check --json`) carry the full
reference text.

## Impact

`claims_affected_by(graph, refs) -> list[AffectedClaim]` answers "which claims
rest on this changed evidence". It returns first the claims that cite a
matching reference, in graph order, then, breadth first, the claims reached
from them through dependence relations (source to target) and through claims
cited as evidence. Each claim appears once with the shortest path that
explains why (`ImpactStep`). A `claim:<id>` reference asks what rests on that
claim. The query changes nothing.

Matching rule (`ref_affects`): versions are ignored; kind and id must be
equal; the parts must be equal or one must enclose the other (a changed figure
affects a cited panel, a changed panel affects a citation of the whole figure,
but not a citation of another panel); selectors are opaque text and match when
they are equal or when either side has none.

`to_usage_records(graph)` emits data usage for each claim with direct or
transitive data evidence. Each use retains its assessed version and selector.
The argument graph carries the full set of typed scientific relationships.

```python
from docforge.arguments import claims_affected_by, to_usage_records

affected = claims_affected_by(graph, ["data:series.signal"])
assert [item.claim for item in affected] == ["rise", "active"]
assert [step.describe() for step in affected[1].path] == [
    "claim rise cites data:series.signal",
    "claim active rests on claim rise (inference, relation r1)",
]
assert to_usage_records(graph)[1] == {"consumer": "claim:active", "uses": [f"data:series.signal@{V1}"]}
```

## Annotations for the HTML projection

`annotate_document(document, document_id, graph, *, evidence_versions=None,
receipts_root=None) -> (SemanticDocument, metadata)` returns a new document in
which, for the anchors of `document_id`:

- a block anchored by a claim carries `df-ref` = `claim:<id>` and, when the
  claim has evidence or premises, `df-state` (`current`, `stale` or
  `unknown`). When several claims anchor one block, `df-ref` names the first in
  graph order and `df-claims` lists all, space separated. A block that already
  carries `df-ref` keeps it and lists the claims in `df-claims` only;
- a relation connective that sits inside one plain text inline is wrapped in a
  `span` inline with `df-ref` = `relation:<id>`, splitting the text node
  around it. Relations naming the same occurrence share one span and are
  listed in `df-relations`. Overlapping connectives: only the first is
  wrapped.

Nothing else changes: every other node is kept as is and the plain text of
every block is the same. An anchor that does not resolve is left out of the
tree. `metadata` is JSON data for the HTML inspector,
`{"resources": {"claim:<id>": {...}, "relation:<id>": {...}}}`, with
statement, kind, scope, assumptions, limitations, anchor states, evidence
states, upstream claim references under `upstream`, detailed
`upstream_issues` and review state for each claim, and type, source,
target, note and anchor state for each relation. Review notes are not
included.

The HTML backend turns `df-ref` and `df-state` into `data-df-ref` and
`data-df-state` with the `df-claim` / `df-relation` classes of
`docforge.contracts.dom`. No `df-occurrence` is emitted: a positional block id
is not a stable occurrence identity.

The annotated tree is a projection for rendering. Its `semantic_hash()`
differs from the source document's, and it must not be written back to the
Markdown or TeX source.

```python
from docforge.arguments import annotate_document

annotated, metadata = annotate_document(documents["main"], "main", graph, evidence_versions=versions,
                                        receipts_root=workspace)
block = annotated.blocks[1]
assert dict(block.attrs)["df-claims"] == "claim:rise claim:active"
assert [node.plain() for node in block.inlines] == [
    "The signal rises with temperature, ", "therefore", " the rate is thermally activated.",
]
assert block.plain() == documents["main"].blocks[1].plain()
assert metadata["resources"]["relation:r1"]["type"] == "inference"
```

## Command line

```
docforge claims check  [--workspace DIR] [--graph FILE] [--source ID=PATH ...] [--versions FILE] [--strict] [--json]
docforge claims impact [--workspace DIR] [--graph FILE] [--json] REF [REF ...]
docforge claims list   [--workspace DIR] [--graph FILE] [--versions FILE] [--json]
```

Every path is relative to `--workspace` (default: the current directory) and
confined to it; review receipts are read relative to it as well. `--graph`
defaults to `docforge.arguments.json`. `--source` names a Markdown or TeX
source per document id, read with `docforge.api.read`. `--versions` is a JSON
object mapping unversioned reference text to the current version digest.
`check` exits 1 when the report has an error (with `--strict`, any finding),
0 otherwise; `impact` lists each affected claim with its path; `list` shows
claims with their evidence, upstream and review states, and the relations.
Invalid input (a malformed graph, a path outside the workspace, an unknown
claim) exits 2 with a message on standard error. The CLI does not record
reviews; use `record_review`.

## Limitations

- Anchors are coarse: a block, never a sentence or character range. Block ids
  from the readers are positional. Use a source label or record the
  block digest when writing the anchor. Fine-grained anchoring and span
  remapping are out of scope.
- Current evidence versions must be supplied by the caller; this package does
  not compute them.
- The checks verify references, versions and the presence of a matching,
  verifiable review receipt. They do not judge whether evidence supports a
  claim, and they do not authenticate reviewers.
- A connective inside formatted text is not wrapped.
- A label is found through the label spans the reader produces; a reader that
  drops a label makes the anchor unresolved.
