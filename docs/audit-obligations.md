# Audit obligations

`docforge.obligations` makes an aggregate result (a mean, a fit, a summary
panel) carry an **obligation**: the observations it was reduced from must be
present and mapped, the checks the consumer's policy names must pass, and
where the policy says so a diagnostic view must exist and a named role must
have reviewed the current versions.  A generated plot or a hand-written
`verified: true` does not satisfy an obligation.

The core is domain-agnostic.  It compares identities, versions, sets and
digests, and calls the validators a consumer registered.  It does not know
how to compute or judge a physical quantity or a statistic, and it does not
decide whether a policy is adequate: it checks the declared contract, not
scientific correctness.

Use `docforge.obligations` or `docforge obligations` to evaluate scientific
evidence policies. Use `docforge.audit(path)` or `docforge audit PATH` to
verify DOCX package structure and relationships. The policy schema is
`docforge.audit.policy.v1` and the receipt kinds are `audit.check`,
`audit.view`, `audit.review` and `audit.exception`.

## The flow

1. The consumer writes a **policy** and an **artifact map** (which file holds
   which resource).
2. `run_checks` runs coverage and registered checks and writes their pass or
   fail receipts. `docforge obligations run` runs the built-in checks.
   `record_view` takes a receipt captured during production or inspection.
   A person or agent records a review with `record_review`, and an authorized
   approver records an exception with `record_exception`.
3. `evaluate` judges the stored receipts against the current evidence.  It
   writes nothing.
4. `plan` lists every unmet requirement and what to do.  `AuditGate` refuses
   unmet required obligations in strict mode and only warns in draft mode.

Evaluation and the gate replay built-in checks for read-only verification.
Explicit check execution is the step that runs consumer validators and writes
check receipts.

For a scientific workspace, `docforge obligations run --spec docforge.pipeline.json`
uses the evidence resolver and receipt store used by compilation. The `plan`,
`status` and `gate` commands accept the same option. For a standalone audit,
continue to provide `--policy` and `--artifacts` with an optional `--receipts`.
See [Scientific workspace compilation](workspace.md).

## Policy (`docforge.audit.policy.v1`)

JSON, or YAML when PyYAML is installed (read with a safe loader).  Repeated
keys, unknown keys, unknown requirement kinds, malformed references, roles
that are not defined and an empty obligation list are errors that name the
obligation.

```json
{
  "schema": "docforge.audit.policy.v1",
  "id": "study-audit",
  "version": "1",
  "roles": {"reviewer": ["human:rev-a"], "approver": ["human:lead"]},
  "obligations": [
    {
      "id": "summary-audit",
      "target": "data:summary",
      "severity": "required",
      "exceptions": {"allowed": true, "roles": ["approver"]},
      "requires": [
        {"coverage": {
          "population": {"ref": "data:cases#/cases"},
          "observations": {"ref": "data:observations", "key": "case"},
          "allow_excluded": true,
          "exclusions": {"ref": "data:exclusions", "key": "case", "reason": "reason"},
          "min_count": 2
        }},
        {"check": {"kind": "spread-within", "inputs": {"observations": "data:observations"},
                   "parameters": {"limit": 5}, "must": "pass"}},
        {"view": {"artifact": "figure:per-case", "grain": "per-case", "inputs": ["data:observations"]}},
        {"review": {"roles": ["reviewer"], "inputs": ["data:observations"]}}
      ]
    }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `id`, `version` | Policy identity.  Receipts also bind the policy **digest**, computed from the content (`AuditPolicy.digest`), so reformatting the file changes nothing and any change of content does. |
| `roles` | Role name to the actors holding it, each `human:<id>` or `agent:<id>`.  A tool cannot hold a role. |
| `obligations[].target` | `ResourceRef` text of what is audited. |
| `severity` | `required` blocks a strict gate; `advisory` only warns. |
| `exceptions` | `{"allowed": true, "roles": [...]}` lets holders of those roles waive the obligation for a named target version.  Default: not allowed. |

Requirement kinds:

- `coverage`: `population` is either `{"ids": [...]}` (an explicit list) or
  `{"ref": ..., "key": ...}` (a reference whose values are the ids, or whose
  records carry the id under `key`). Distinct arrays in one JSON file can
  supply the expected population and observations. Overlapping selections
  from the same resource or bytes are refused. `observations` names the per-case records and their key
  column.  With `allow_excluded`, a case may be absent from the observations
  only if the `exclusions` records list it with a non-blank reason.
  `min_count` is the least number of expected cases that are observed and not
  excluded.
- `check`: `kind` is a registered validator, `inputs` maps roles to
  references, `parameters` is JSON data handed to the validator, `must` is
  `pass`.
- `view`: a producer or inspector must attest to the diagnostic or
  observation view at `grain` (an open label such as `per-case`). Their
  receipt identifies the view output and current versions of its `inputs`.
- `review`: a holder of one of `roles` must have reviewed the current
  versions of the target and `inputs`.

## Coverage

`compute_coverage` compares identities, never row or image counts.  It
reports `missing` (expected, not observed, not excluded), `unexpected`
(observed or excluded but not expected), `duplicates` (observed more than
once), `excluded` (with reasons), `excluded_without_reason`,
`population_duplicates`, `exclusion_duplicates`, records without a usable
id, and exact counts. Duplicate exclusion rows fail coverage. A
case id is a non-blank string or an integer; `7` and `"7"` are the same case,
nothing else is normalized.  An excluded or failed case that is simply absent
is `missing`.  The check always covers every id; only the listing in a report
is cut to `max_listed` (default 50) ids per category, and the report says
which categories were cut and gives the full counts.

## Evidence: `EvidenceResolver`

The package reads evidence only through this protocol, so it does not depend
on any data package:

| Method | Returns |
| --- | --- |
| `exists(ref) -> bool` | Whether the resource and any selector can be read. |
| `digest(ref) -> Digest` | `sha256:<hex>` evidence version. A missing or invalid selector raises `EvidenceError`. |
| `records(ref) -> list[Mapping]` | The keyed records the reference selects. |
| `values(ref) -> list` | The scalar values the reference selects. |

A method that cannot answer raises `EvidenceError` (a `ValueError`).  One
resolver instance must describe one consistent state: the digest and the
content of a resource must come from the same bytes and effective mapping.
Records and values are isolated from other callers. The caller compares a
version pinned in a reference with the resolver's version.

`FileEvidenceResolver(workspace, artifacts)` implements it for JSON and CSV
files.  `artifacts` maps reference text without version or selector to
`{"path": ..., "format": "json" | "csv" | "file", "key": ...}`; the file form
is `{"schema": "docforge.audit.artifacts.v1", "artifacts": {...}}`
(`FileEvidenceResolver.from_file`).  Paths are workspace-relative and
confined (no traversal, no links).  Selectors: a JSON pointer into JSON
(`data:cases#/cases`), a column name into CSV (`data:observations#case`).
The version binds the file bytes, format and mapped `key`. For an opaque
`file` entry, the version is the byte digest. Use `payload_digest(ref)` to
read the raw byte digest of any mapped artifact. JSON selection distinguishes
an absent member from a present `null`. The resolver caches each mapped
artifact. Create a new resolver or call `fresh()` to see changes. `AuditGate`
calls `fresh()` on a resolver that supplies it before each validation.
Resolvers made with `from_file` reload the artifact map during that step.
If the map is removed or cannot be read, the gate reports unavailable evidence.

Another resolver (for example one backed by a data lock) only has to provide
the four methods with these error rules.

`docforge.workspace.load_workspace_audit` provides a resolver that binds the
file-evidence version together with the accepted scientific version for each
registered `data:` resource. Independent (unregistered) evidence keeps the
file-evidence version. When a policy pins a version explicitly, use the
digest returned by the resolver that will evaluate the policy. Producer or
inspection receipts for a scientific workspace view use those same evidence
versions for their declared bindings.

## Validators

```python
from docforge.obligations import CheckResult, register_check

def spread_within(inputs, parameters):
    values = [float(record["value"]) for record in inputs["observations"].records()]
    spread = max(values) - min(values)
    return CheckResult(spread <= parameters["limit"], (), {"spread": spread})

register_check("spread-within", spread_within, version="1")
```

A validator receives `ResolvedInput` objects by role (`ref`, `digest`,
`records()`, `values()`) and the policy parameters, and returns a
`CheckResult` with a real `bool`, one-line diagnostics and deterministic JSON
metrics.  The `version` is recorded in every receipt; changing it makes those
receipts stale.  `register_check` uses the process-wide registry; pass
`registry=CheckRegistry()` to keep registrations local.  Built-in kinds
cannot be replaced. Built-in checks are `coverage` (version `2`),
`digest-match` (inputs have the evidence digests in `expected`, or all the same
digest), `non-empty` (every input selects records or values), and `unique-keys`
(every record has a usable id under `key`, none twice).  Statistics and
thresholds on physical quantities are consumer validators.

## Receipts

Every receipt is a `docforge.contracts.Receipt` whose `subject` is the target
pinned to the version audited, whose `inputs` bind the target (role
`target`) and every declared input with the digest read at that moment, and
whose `parameters` carry the obligation id, requirement index and kind,
policy id, version and digest.  A check receipt also records the check kind,
a digest of the check parameters and the result (metrics and the first
diagnostics); its actor is `tool:<check kind>` with the validator version.
A view receipt binds the view artifact as an output and embeds the original
producer or inspection receipt. A review receipt's actor is the reviewer
and its parameters carry the role and decision. The decision and status
must agree. An exception receipt has status `not_applicable` and carries
role, reason, optional expiry and a scope with the target and the version it
covers. Its target input binding must match that scope.

`ReceiptStore(workspace, directory="audit/receipts")` keeps one file per
requirement (`o.<obligation>.r<index>.json`) and one exception file per
obligation (`o.<obligation>.exception.json`), written atomically and
verified on read.  Only those file names are read.

### Recording a view

Call `record_view(policy, obligation_id, index, resolver, evidence=source)`
and store the returned receipt with `ReceiptStore.write`. Supply a
`docforge.contracts.Receipt` captured during the operation. A recorded or
replayed producer receipt has a versioned tool actor. An imported
`view.inspect` receipt has a human or agent actor and a nonblank
`parameters["statement"]` describing the inspection. Both use status
`pass`, name the view artifact as their subject and output, declare
`parameters["grain"]`, and bind the policy's declared inputs and the view
output using the resolver's evidence versions. Input and output role labels
in the source receipt are chosen by the producer or inspector. Every source
input listed in that receipt must be resolvable at its recorded version,
including inputs beyond the policy's required list.

The gate compares these bindings and grain with the policy and current
versions. If any recorded source input changes, regenerate or inspect the view and
capture new evidence. Rerunning checks leaves the previous view receipt
stale.

## Evaluation

`evaluate(policy, resolver, receipts, *, exceptions=(), registry=None,
only=None, now=None) -> AuditState` gives each requirement one status:

| Status | Meaning | Met |
| --- | --- | --- |
| `satisfied` | A receipt binds the current versions and passes. | yes |
| `waived` | Not met, but a valid exception covers the current target version. | yes |
| `missing` | No receipt. | no |
| `failed` | The receipt binds the current versions and records a failure. | no |
| `stale` | An input digest, the validator version, the check parameters or the policy digest changed. | no |
| `wrong-version` | The receipt is about another resource or target version, or the evidence is not at the version the policy pins. | no |
| `invalid` | The receipt does not verify against its digest, has the wrong kind, claims another slot, binds other inputs than declared, comes from an actor the policy does not permit, more than one receipt claims the slot, or records a built-in pass that re-running does not reproduce. | no |
| `unavailable` | The evidence cannot be read, or the validator is not registered. | no |

Invalidation rule: a change in data, in a validator's version, in parameters
or conditions, in the population (selection) or in the policy makes the
affected receipts stale.  A change to a resource no requirement binds, such
as a figure style file, leaves every receipt valid.

What evaluation re-checks: it re-reads every bound resource, re-runs the
four built-in checks on the bound inputs and requires the recorded pass and
metrics to be reproduced, and verifies each view receipt's embedded evidence
against the current bindings. It never calls a
consumer validator: a passing consumer-check receipt is accepted when its
target version, input digests, validator kind and version, parameters and
policy digest are all current.

Exceptions are judged per obligation.  A valid exception names the
obligation, is given under the current policy, by an actor the policy lists
under a role the obligation permits, gives a reason, has not expired, and its
scope lists the current target version.  An exception for one version does
not cover the next.  Anything else is reported as an exception status
(`invalid`, `stale`, `wrong-version`, `unavailable`) and waives nothing.

## Gate

`AuditGate(policy, resolver, receipts, *, mode="strict", scope=None,
exceptions=(), registry=None, name="audit")` implements the pipeline `Gate`
protocol.  `resolver` and `receipts` may also be callables that build them
from the pipeline `StageContext`:

```python
from docforge.obligations import AuditGate, FileEvidenceResolver, ReceiptStore
from docforge.pipeline import Registry

registry = Registry()
registry.register_gate("audit", AuditGate(
    policy,
    lambda context: FileEvidenceResolver(context.source_root, artifacts),
    lambda context: ReceiptStore(context.source_root),
    mode="strict",
))
```

Add the gate to the pipeline spec so `PipelineRunner` evaluates it before
publication. [Auditable pipelines](pipeline.md)

```json
{"schema": "docforge.pipeline.v1", "gates": [{"id": "scientific-evidence", "kind": "audit"}]}
```

In `strict` mode every unmet requirement of a `required` obligation is an
`error` and the gate fails; unmet `advisory` obligations are warnings.  In
`draft` mode the same findings are warnings and the gate passes with status
`warn`, so a draft preview stays available.  Codes: `audit.missing`,
`audit.failed`, `audit.stale`, `audit.wrong_version`, `audit.invalid`,
`audit.unavailable`, `audit.waived` (info), and
`audit.exception_<status>` for an exception that does not count (an error in
strict mode when its obligation blocks).  Each diagnostic names the
obligation, requirement, target and what to do; `details` adds `needs`,
`action`, `findings` (for coverage, the cases involved) and `resources`.
`gate_report(policy, state, mode=...)` builds the same report from a state.
Both this helper and `plan` require the policy used to evaluate the state.

## Plan and run

`plan(policy, state) -> AuditPlan` lists one `AuditTask` per unmet
requirement, required first: obligation, target, what the requirement needs
(which cases, which check, which view at which grain, which review by which
role and actors), why it is unmet, what to do, findings and affected
resources.

`run_checks(policy, resolver, *, store, only=None, registry=None)` runs
coverage and other checks and writes their receipts. It returns one
`RunOutcome` per check: `pass` or `fail` (receipt written), or `unavailable`,
`wrong-version`, `error` (nothing written).  The only code it calls on behalf
of a policy is the validator callables in the registry it is given.

## Example

```python
import json
from pathlib import Path

from docforge.contracts import Actor
from docforge.obligations import (
    AuditGate, AuditPolicy, CheckRegistry, CheckResult, FileEvidenceResolver, ReceiptStore,
    evaluate, plan, record_review, run_checks,
)

workspace = Path("audit-example")
(workspace / "data").mkdir(parents=True, exist_ok=True)
(workspace / "data" / "summary.json").write_text('{"mean": 2.0}\n')
(workspace / "data" / "cases.json").write_text('{"cases": ["c1", "c2", "c3"]}\n')
(workspace / "data" / "observations.csv").write_text("case,value\nc1,1.0\nc2,2.0\nc3,3.0\n")

policy_document = {
    "schema": "docforge.audit.policy.v1", "id": "study-audit", "version": "1",
    "roles": {"reviewer": ["human:rev-a"]},
    "obligations": [{
        "id": "summary-audit", "target": "data:summary",
        "requires": [
            {"coverage": {"population": {"ref": "data:cases#/cases"},
                          "observations": {"ref": "data:observations", "key": "case"}}},
            {"check": {"kind": "spread-within", "inputs": {"observations": "data:observations"},
                       "parameters": {"limit": 5}}},
            {"review": {"roles": ["reviewer"], "inputs": ["data:observations"]}},
        ],
    }],
}
artifacts = {
    "data:summary": {"path": "data/summary.json"},
    "data:cases": {"path": "data/cases.json"},
    "data:observations": {"path": "data/observations.csv", "key": "case"},
}
(workspace / "policy.json").write_text(json.dumps(policy_document, indent=2))
(workspace / "artifacts.json").write_text(
    json.dumps({"schema": "docforge.audit.artifacts.v1", "artifacts": artifacts}, indent=2)
)
policy = AuditPolicy.from_dict(policy_document)


def spread_within(inputs, parameters):
    values = [float(record["value"]) for record in inputs["observations"].records()]
    spread = max(values) - min(values)
    return CheckResult(spread <= parameters["limit"], (), {"spread": spread})


checks = CheckRegistry()
checks.register("spread-within", spread_within, version="1")
store = ReceiptStore(workspace)

outcomes = run_checks(policy, FileEvidenceResolver(workspace, artifacts), store=store, registry=checks)
assert [item.outcome for item in outcomes] == ["pass", "pass"]

state = evaluate(policy, FileEvidenceResolver(workspace, artifacts), store, registry=checks)
print(plan(policy, state).to_text())  # one task: the review is missing

strict = AuditGate(policy, FileEvidenceResolver(workspace, artifacts), store, registry=checks)
draft = AuditGate(policy, FileEvidenceResolver(workspace, artifacts), store, registry=checks, mode="draft")
assert strict.validate().status == "fail"
assert draft.validate().status == "warn"

store.write(record_review(
    policy, "summary-audit", 2, FileEvidenceResolver(workspace, artifacts),
    reviewer=Actor("human", "rev-a"), role="reviewer",
))
assert strict.validate().status == "pass"

# Changing the observations makes every receipt that binds them stale.
(workspace / "data" / "observations.csv").write_text("case,value\nc1,1.5\nc2,2.0\nc3,3.0\n")
state = evaluate(policy, FileEvidenceResolver(workspace, artifacts), store, registry=checks)
assert [item.status for item in state.requirements()] == ["stale", "stale", "stale"]
```

## Command line

```text
docforge obligations plan|run|gate|status --policy FILE --workspace DIR --artifacts FILE
    [--receipts DIR] [--scope REF] [--strict | --draft] [--json]
```

- `plan` prints the tasks and exits 0.
- `run` runs the **built-in** checks and writes their
  receipts.  Consumer validators are registered from Python, so the command
  line reports their checks `unavailable`; it exits 1 when any check
  did not produce a pass or fail receipt.
- `gate` exits 1 when the gate fails (strict is the default).  A policy with
  consumer checks therefore fails a strict command-line gate; evaluate it from
  Python or in a pipeline, where the validators are registered.
- `status` prints every requirement's status and exits 0.
- `--scope REF` limits the command to `obligation:<id>` or to obligations
  whose target is in `REF`; a scope that selects nothing is an error.
- `--receipts DIR` is workspace-relative (default `audit/receipts`).

After the example above:

```sh
docforge obligations gate --policy audit-example/policy.json --workspace audit-example --artifacts audit-example/artifacts.json  # exit 1
docforge obligations gate --policy audit-example/policy.json --workspace audit-example --artifacts audit-example/artifacts.json --draft  # exit 0
docforge obligations status --policy audit-example/policy.json --workspace audit-example --artifacts audit-example/artifacts.json  # exit 0
```

## Updating earlier receipts

Evidence versions for JSON and CSV now include the artifact's format and
mapped `key`. Calculate pinned versions with `FileEvidenceResolver.digest`
and regenerate older checks or reviews against the current versions.
For a view previously recorded from file presence alone, capture a producer
or inspection receipt and pass it to `record_view`. The audit plan identifies
each unmet requirement and its next action.

## Trust model and limitations

- This is a local gate.  If one actor controls the policy, the validators,
  the receipts and the approvals, the gate cannot defend against that actor:
  it can write any policy, register any validator and record any review.
  Stronger trust needs a protected policy, protected execution of the
  validators and separation of authority. The optional
  [release authorization](protected.md) pins the policy digest and requires
  signed independent approvals when an operator controls publication.
- Receipt digests show that a file was not changed after it was written;
  they are not signatures.  Anyone can write a receipt and compute its
  digest.  For the built-in checks evaluation re-runs the check, so a
  hand-written pass does not count.  For a consumer validator it does not:
  a forged pass receipt that binds the current versions, validator version,
  parameters and policy is indistinguishable from a real one here.
- Reviewer and approver identities are recorded as stated, not
  authenticated.  A role check only confirms that the stated identity is
  listed in the policy.
- A validator is identified by its registered kind and version text, not by
  a digest of its code.  Changing the code without changing the version
  leaves old receipts current.
- A view receipt attributes the claimed grain and the input-to-output
  relationship to the producer or inspector. The gate verifies the declared
  bindings. To judge what the view displays, inspect the view and inputs.
- Moving identical bytes to a different workspace-relative path preserves
  their evidence version when the format and key remain the same.
- The command line never runs consumer code, so it cannot evaluate consumer
  checks (they are `unavailable`).
