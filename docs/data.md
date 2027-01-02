# Scientific data (`docforge.data`)

`docforge.data` is the data layer of the scientific compiler (issue 81,
section 3; roadmap slice V2, data half).  It declares the data files of a
workspace, addresses values inside them with selectors, formats quantities,
records which version of each file a document may use, resolves `data:`
references against those versions, and answers lineage questions: where did
this value come from, and what depends on it.

Vocabulary:

- A **datum** has a stable logical identity: the artifact id in `data:<id>`
  plus a selector.
- A **version** identifies the actual payload together with its relevant
  provenance (see [Versions and the lock](#versions-and-the-lock)).
- A **document occurrence** is one use of a datum in a document.  It is a
  separate identity (`occurrence:<document>/<anchor>`, see
  [contracts](contracts.md#occurrences)) owned by the binding packages.

The Markdown/TeX binding syntax, the HTML projection and figures are other
packages; they call the resolver, the lock and the usage records described
here.  Every Python block on this page is executed, in order, in one
namespace, by `tests/test_data_docs.py`.

## The registry

The registry is the one listing of a workspace's data artifacts:
`docforge.data.json` in the workspace root by default, schema
`docforge.data.v1`.  YAML (`.yaml`/`.yml`) is read when PyYAML is installed.
The producer helpers below write its entries, so an author normally edits
only ids, roles, descriptions and units.

| Field | Meaning |
| --- | --- |
| `id` | Logical id; the reference is `data:<id>`. |
| `path` | Workspace-relative payload path.  Absolute paths, `..` that leaves the workspace, and links or junctions are refused. |
| `format` | `json`, `table` (CSV with a header row; TSV for `.tsv`/`.tab`), `npy`, `npz`, `jsonl` and `cif` ([interoperability.md](interoperability.md)), or a format added with `register_format`. |
| `key` | For a table: the column(s) whose values identify a record.  Required for `table`, refused for `json`. |
| `role` | Open label.  Conventional values (`CONVENTIONAL_ROLES`): `observation`, `analysis`, `plot-data`, `asset`.  Default `analysis`. |
| `description` | One line of text. |
| `units` | Unit of a bare number by location: a column name for a table, a JSON Pointer for JSON. |
| `receipt` | Workspace-relative path of the `docforge.receipt.v1` record that produced or imported the payload; absent when nobody can say. |

The registry also holds `conversions`: declared display conversions
`{"from", "to", "factor", "offset"}` (`to = from * factor + offset`).

```python
from decimal import Decimal
from pathlib import Path

from docforge.data import (
    Conversion, DataArtifact, DataRegistry, read_registry, write_registry,
)

workspace = Path("workspace")
(workspace / "raw").mkdir(parents=True)
(workspace / "raw" / "samples.csv").write_text(
    "sample,temperature,energy,label\n"
    "a1,300,1.25,x\n"
    "a1,350,1.50,y\n"
    "b2,300,2.50,z\n",
    encoding="utf-8",
)
registry = DataRegistry(conversions=(Conversion("eV", "meV", Decimal(1000)),))
write_registry(workspace, registry)
assert read_registry(workspace) == registry
```

`register_format(name, loader)` adds a payload format for the current
process.  A loader is a Python function the consumer registers; nothing in a
data file names code to run.  The `docforge data` command sees only the
built-in `json` and `table` and the shipped `npy`, `npz`, `jsonl` and `cif`.

## Selectors

The selector is the part of a `data:` reference after `#`.  The grammar is
chosen by the artifact's format, and a selector of the other grammar is
refused (`data.selector_format`).

| Artifact | Selector | Selects |
| --- | --- | --- |
| JSON | RFC 6901 JSON Pointer, `/results/barrier/value` (`~1` is `/`, `~0` is `~`) | the value at that location |
| table | `row[sample=a1,temperature=300]/energy` | one cell |
| table | `row[sample=a1,temperature=300]` | one record |
| table | `column/energy` | one column, in file order |

Row conditions name declared key columns only and compare values as exact
strings.  Names or values containing `,`, `]`, `=` or `"`, or with outer
spaces, are written in double quotes with `"` doubled; `row_selector(key,
column)` builds the text.  There is no fuzzy matching and no positional row
index: a row number changes when a file is sorted or a row is inserted, so
it is not an identity.

Refusals, each a `DataError` with a stable code: no match
(`data.selector_no_match`), several matching records
(`data.selector_ambiguous`), a condition on a non-key column
(`data.selector_key`), an unknown column (`data.selector_column`), a pointer
that continues into a scalar (`data.selector_scalar`), malformed text
(`data.selector_syntax`).  A table whose key repeats, or with a ragged row,
cannot be loaded at all (`data.corrupt`).

## Quantities, units and formatting

A resolved number is a `Quantity`: an exact `Decimal` value, a unit string
(`""` for none) and an optional standard uncertainty in the same unit.
Numbers keep the digits written in the data file; they never pass through
binary floating point before rounding.

Unit strings must fit this grammar (`validate_unit`); anything else is
`data.unit_invalid`:

```
unit        := numerator [ "/" denominator ]
numerator   := "1" | product          ("1" only before "/")
denominator := factor | "(" product ")"
product     := factor { ("·" | " ") factor }
factor      := symbol [ exponent ]
symbol      := ["°"] letter+ | "°" | "%" | "‰" | "′" | "″"
exponent    := "^" ["-"] integer | superscript integer (⁻¹, ², ...)
```

A unit is checked, not interpreted: the package has no unit database, so
`kJ/mol` and `kJ·mol^-1` are different strings.  Display in another unit is
possible only through a conversion declared in the registry, in the declared
direction, applied to value and uncertainty (the offset to the value only).
An undeclared conversion is `data.conversion_undeclared`; conversions are
not chained or inverted.

`format_quantity(q, decimals=None, sig_figs=None, uncertainty="plus-minus",
unit=True, conversions=())`:

- Rounding is **round-half-to-even** on the exact decimal digits (`0.125` to
  two places is `0.12`, `0.135` is `0.14`).
- `uncertainty="plus-minus"` gives `(1.234 ± 0.005) eV`, `"parenthesis"`
  gives `1.234(5) eV`, `"none"` omits it.  A non-zero uncertainty that
  rounds to zero is refused.
- `unit=False` omits the unit; a unit string converts and then requires
  `decimals` or `sig_figs`.
- Fixed notation only, up to 10^±30.  `quantity_parts` returns the pieces
  for adapters that typeset them.

```python
from docforge.data import Quantity, format_quantity

q = Quantity("1.2345", "eV", "0.0051")
assert format_quantity(q, decimals=3) == "(1.234 ± 0.005) eV"
assert format_quantity(q, decimals=3, uncertainty="parenthesis") == "1.234(5) eV"
assert format_quantity(q, unit="meV", decimals=0, conversions=registry.conversions) == "(1234 ± 5) meV"
assert format_quantity(Quantity("0.125"), decimals=2) == "0.12"
```

## Recording provenance when data is produced

`import_artifact(workspace, *, id, path, format, key=(), role="observation",
description="", units=None, actor=None, note="", registry=...)` registers a
file that already exists.  It writes an **imported** receipt at
`<path>.receipt.json`: evidence `imported`, status `not_applicable`, the
payload digest as its output, `note` as a parameter, and the limitation that
how the bytes were produced is not recorded.  It never writes a `recorded`
receipt.  A registry entry written by hand without a receipt has evidence
`unknown`.  Nothing reconstructs a receipt after the fact.

`recorded_run(workspace, *, id, kind="data.transform", parameters=None,
code=(), registry=..., description=None)` wraps one analysis step:

- `run.input(ref_or_path, role="input")` reads the bytes and returns their
  digest. For a registered input it parses the declared format, verifies
  the receipt when present, and binds `data:<id>@<version>`. An explicit
  version must match the observed version or the call raises
  `data.version_mismatch`. Other files are recorded by workspace-relative
  path and digest under `unregistered_inputs`.
- `run.write_json(id, path, payload, role=..., description=..., units=...)`
  and `run.write_table(id, path, rows, key=..., columns=None, ...)` queue
  outputs.  Table rows are mappings; key cells are non-empty text; other
  cells are numbers, text or `None`.  Each table is parsed back before the
  run may finish, and a cell that would not read back as written (text that
  looks like a number, an empty string, a boolean) is refused.
- On a clean exit, the helper stages the payloads, a `recorded` receipt per
  output at `<path>.receipt.json`, and the updated registry. Before installing
  them it checks the code files, unregistered input digests, and each
  registered input's declared format, payload, receipt and version against
  the current registry. A changed input fails the run with `data.input_changed`.
  The receipt binds the declared inputs, the
  one output and its digest, actor `docforge.data.recorded_run` with the
  docforge version, and parameters `{"run", "arguments", "code", "python",
  "unregistered_inputs"}`.
- If the block raises, nothing is written: no payload, no receipt, no
  registry change.  The lock is never touched.

```python
from docforge.data import import_artifact, recorded_run

import_artifact(
    workspace, id="raw.samples", path="raw/samples.csv", format="table",
    key=["sample", "temperature"], units={"energy": "eV"}, note="exported from the instrument",
)
(workspace / "analysis").mkdir()
(workspace / "analysis" / "summarize.py").write_text("# analysis code\n", encoding="utf-8")

with recorded_run(workspace, id="summarize", parameters={"method": "mean"}, code=["analysis/summarize.py"]) as run:
    run.input("data:raw.samples")
    run.write_json(
        "result.summary", "results/summary.json",
        {"barrier": {"value": 1.2345, "unit": "eV", "uncertainty": 0.0051}, "count": 3},
    )

try:
    with recorded_run(workspace, id="broken") as run:
        run.write_json("result.broken", "results/broken.json", {"value": 1})
        raise RuntimeError("the analysis failed")
except RuntimeError:
    pass
assert not (workspace / "results" / "broken.json").exists()
assert read_registry(workspace).ids == ("raw.samples", "result.summary")
```

To explain a recorded step in the HTML inspector, optionally pass
`description=OperationDescription("Reduce observations", "analysis", docstring_from="analysis/reduce.py")`
(import `OperationDescription` from `docforge.data`). The stage is one of
`analysis`, `plot-data`, or `render`. Supply either `summary` or
`docstring_from`; the latter reads only the first paragraph of the module
docstring from a declared, digest-matched UTF-8 Python file (up to 256 KiB).
This parses text without importing or running the file. The optional
`operation_description` receipt entry explains the step but does not add
inputs or prove anything beyond the existing receipt. To display it, the
target must explicitly grant it as described in [Workspace](workspace.md).

`recorded_run`, `import_artifact` and `write_registry` coordinate through
an operating-system lock on `.docforge-data-writer.lock` in the workspace.
The file stays in place across runs. Closing the writer releases the lock.
Overlapping analyses can publish disjoint registrations. A simultaneous
publication returns `data.registry_busy`, and a run whose output declaration
was concurrently registered or changed returns `data.registry_changed`.
Retry the operation against the updated workspace.

Payloads, receipts and the registry participate in one `publish_files`
operation, with the registry installed last. A replacement error triggers
best-effort rollback of the entire group. A reader or an interrupted process
can observe intermediate files during the sequential replacements.

The receipt covers the inputs the analysis declared. Python can also read
undeclared files. The Python version forms part of the receipt parameters,
so running the same step on another interpreter gives a different version.

## Versions and the lock

A version is

```
version_id(payload digest, provenance = receipt digest or None,
           schema = "docforge.data.v1:" + canonical JSON of {format, key, units})
```

so new bytes, a new receipt, or a changed declaration each give a new
version, even when every rounded number a document shows is the same.  A
receipt counts as an artifact's provenance only if it verifies against its
own digest and binds `data:<id>` with the current payload digest as an
output.

The lock, `docforge.data.lock.json` (schema `docforge.datalock.v1`),
stores the accepted version of each artifact: payload digest, receipt digest
(or `null`), version, size, path, format, key, units, plus the digest of the
declared conversions.  Reading a lock recomputes each version from its
fields and refuses a hand-edited one (`data.lock_invalid`).  `lock.digest`
identifies the lock for a build snapshot.

- `candidate_lock(workspace, registry)` reads every registered payload (the
  bytes on disk, committed or not) and returns the lock they would have.  A
  missing or corrupt artifact cannot be accepted: `data.lock_blocked` names
  each one.
- `diff_lock(accepted, candidate)` lists added, removed and changed ids
  (with the changed fields) and whether the conversions changed.
- `write_lock(workspace, lock)` accepts a lock.  It is the only function
  that writes one; nothing advances a lock silently.
- `verify_lock(workspace, registry, lock)` reports each artifact as one of
  `LOCK_STATES`:

| State | Meaning |
| --- | --- |
| `current` | Bytes, receipt and declaration are the locked version. |
| `stale` | A dependency changed or a declared local dependency is unavailable (`changed` names it). |
| `missing` | The payload file does not exist.  It stays missing; nothing is reconstructed from the lock. |
| `unlocked` | Registered but not in the lock. |
| `corrupt` | The payload does not parse, or its receipt is missing, does not verify (`data.receipt_invalid`) or does not record these bytes (`data.receipt_mismatch`). |
| `removed` | In the lock but no longer registered. |

```python
from docforge.data import candidate_lock, diff_lock, read_lock, verify_lock, write_lock

registry = read_registry(workspace)
candidate = candidate_lock(workspace, registry)
assert diff_lock(None, candidate).added == ("raw.samples", "result.summary")
write_lock(workspace, candidate)
lock = read_lock(workspace)
assert verify_lock(workspace, registry, lock).ok
```

For a result produced by `recorded_run`, lock verification, lock acceptance
and pinned resolution also check the recorded digest of each declared local
code file and raw input. A changed or missing local file makes its results
and their dependents stale. Imported receipts can report archived inputs
whose bytes are unavailable locally. Trace displays these with unknown
freshness. To verify a historical lock, restore the recorded inputs, code,
outputs and receipts together, or open a workspace containing those bytes.

## Resolving references

`DataResolver(workspace, registry, lock, mode="pinned" | "draft")`:

- `pinned` (publication): an artifact resolves only when its current files
  are exactly the locked version.  Stale (`data.stale`), unlocked
  (`data.unlocked`), missing (`data.missing`) and corrupt artifacts raise.
- `draft`: stale and unlocked artifacts resolve from the current bytes and
  report that `state`; missing and corrupt ones still raise.
- In both modes a reference that pins `@version` must name the locked
  version and the version on disk; otherwise `data.version_mismatch`.

A resolver reads each artifact once and reuses it, so one document sees one
set of bytes; it writes nothing.  Format resolved quantities with
`resolver.conversions`: in pinned mode it raises `data.stale` when the
declared conversions are not the ones the lock accepted, because a changed
factor changes displayed numbers without changing any data file.

`resolve(ref)` returns a `ResolvedDatum`:

| Attribute | Meaning |
| --- | --- |
| `ref` | Canonical reference pinned to the version read: `data:<id>@<version>[#selector]`. |
| `kind`, `value` | One of `VALUE_KINDS`, see below. |
| `keys` | For table selections, the key of the selected record, or of every record for a column. |
| `selector`, `artifact` | The selector and the `DataArtifact`. |
| `payload_digest`, `version`, `locked_version` | Digests; `locked_version` is `None` when unlocked and differs from `version` only for a stale datum in draft mode. |
| `state`, `dom_state` | `current`, `stale` or `unlocked`; `dom_state` maps it to the HTML handle states (`unlocked` → `unknown`). |
| `receipt`, `evidence` | The verified receipt or `None`; its evidence level, `unknown` without a receipt. |

Value kinds:

| Kind | Selected value | `value` |
| --- | --- | --- |
| `quantity` | a number, or an object whose members are among `value`, `unit`, `uncertainty` and include `value` | `Quantity`; a bare number takes the declared unit of its location.  An object unit that contradicts the declared unit is `data.unit_conflict`. |
| `text` | a string | `str` |
| `boolean` | `true` / `false` | `bool` |
| `array` | a JSON array | the list as-is (for figures; not formatted inline) |
| `record` | a JSON object, or `row[...]` | `dict` |
| `column` | `column/<name>` | tuple of cells in file order |

`null` or an empty cell is refused (`data.value_empty`); a table reference
without a selector is `data.selector_required`.

`resolve_table(ref)` takes a table reference without a selector and returns a
`ResolvedTable`: `columns`, `key`, `units`, and `records`, one `(key,
record)` pair per row in file order, with the same version, state and
receipt attributes.  This is the plot-data input of figures; a figure names
the record a mark draws with `row_selector(key)`.

`to_inspection()` returns the JSON record an HTML inspector shows: `ref`,
`artifact`, `role`, `path` (workspace-relative), `kind`, the exact `value`
(numbers with a fraction as decimal text, never a rounded float), `unit`,
`uncertainty`, `keys`, `selector`, `version`, `locked_version`,
`payload_digest`, `state`, `evidence`, `receipt` (path, digest, kind,
status, actor, parameters, limitations) and `upstream` (the receipt's input
bindings).  It holds no absolute path.

```python
from docforge.data import DataResolver, row_selector

resolver = DataResolver(workspace, registry, lock)
barrier = resolver.resolve("data:result.summary#/barrier")
assert barrier.kind == "quantity" and barrier.evidence == "recorded"
assert format_quantity(barrier.quantity, decimals=2) == "(1.23 ± 0.01) eV"
assert format_quantity(barrier.quantity, unit="meV", decimals=0, conversions=resolver.conversions) == "(1234 ± 5) meV"
assert str(barrier.ref) == f"data:result.summary@{lock.get('result.summary').version}#/barrier"

cell = resolver.resolve("data:raw.samples#" + row_selector({"sample": "a1", "temperature": "350"}, "energy"))
assert (cell.quantity.value, cell.quantity.unit, cell.evidence) == (Decimal("1.50"), "eV", "imported")

table = resolver.resolve_table("data:raw.samples")
assert [key for key, _record in table.records][0] == {"sample": "a1", "temperature": "300"}

record = barrier.to_inspection()
assert record["value"] == {"value": "1.2345", "unit": "eV", "uncertainty": "0.0051"}
assert record["upstream"][0]["ref"].startswith("data:raw.samples@sha256:")

from docforge.data import DataError

try:
    resolver.resolve("data:raw.samples#row[sample=a1]/energy")
except DataError as error:
    assert error.code == "data.selector_ambiguous"
```

### A recomputed value that rounds the same

```python
summary = workspace / "results" / "summary.json"
summary_receipt = workspace / "results" / "summary.json.receipt.json"
old_files = {path: path.read_bytes() for path in (summary, summary_receipt)}

with recorded_run(workspace, id="summarize", parameters={"method": "mean"}, code=["analysis/summarize.py"]) as run:
    run.input("data:raw.samples")
    run.write_json(
        "result.summary", "results/summary.json",
        {"barrier": {"value": 1.2346, "unit": "eV", "uncertainty": 0.0051}, "count": 3},
    )

draft = DataResolver(workspace, registry, lock, mode="draft").resolve("data:result.summary#/barrier")
assert format_quantity(draft.quantity, decimals=2) == "(1.23 ± 0.01) eV"   # same text
assert draft.version != barrier.version and draft.state == "stale"           # different version
assert verify_lock(workspace, registry, lock).get("result.summary").changed == ("payload", "receipt")
try:
    DataResolver(workspace, registry, lock).resolve("data:result.summary#/barrier")
except DataError as error:
    assert error.code == "data.stale"
```

Editing a payload by hand instead would leave its receipt describing other
bytes: the artifact is then `corrupt` (`data.receipt_mismatch`) in every
mode until the step is run again or the file is re-imported.

### Historical replay

Resolving against an older accepted lock gives that lock's versions, as long
as their bytes (and receipts) are present, for example after checking out an
older revision.  No other lock is consulted or changed.

```python
for path, content in old_files.items():
    path.write_bytes(content)
replayed = DataResolver(workspace, registry, lock).resolve(f"data:result.summary@{barrier.version}#/barrier")
assert replayed.quantity == barrier.quantity and replayed.version == barrier.version
assert replayed.state == "current" and read_lock(workspace) == lock
```

## Lineage: trace and impact

Cycle detection follows input pins whose payload and, when pinned, version
match an available artifact. An older version of a reused artifact ID appears
as an unavailable terminal hop. A cycle among matching inputs raises
`data.lineage_cycle` and names the IDs involved.

`trace(ref)` returns a `Trace`, starting at the queried version and
following its inputs breadth-first. A hop carries the state
(`present`, `missing` or `unavailable`), evidence, receipt kind and digest,
actor, parameters, payload digest, version and inputs. Each `TraceInput`
reports whether it is registered and whether its recorded digest matches the
available payload or file (`current`, or `None` when unknown). Changed inputs
and missing declared local files mark the hop as `outdated`. An artifact
without a receipt has evidence `unknown`. Unregistered inputs show their
references or paths and `registered: false`. A missing payload has evidence
`unavailable`.

Pinned resolution, lock verification and candidate locks walk registered
receipt inputs transitively. They compare both payload digests and any
recorded versions, so importing the same bytes with changed provenance can
invalidate a derived result. Recompute the affected results before accepting
a release lock. Draft resolution exposes their old values with a stale state.
When the recorded input version is unavailable, trace ends that edge with an
`unavailable` hop containing the recorded identity. An explicitly requested
unavailable version raises `data.version_mismatch`.

`impact(ref, usage)` returns an `Impact`: the `derived` artifacts reachable
through receipt inputs (with depth, and `outdated` when the receipt recorded
an older input digest), and the `consumers` from usage records that use the
artifact or anything derived from it.  With a selector on `ref`, direct uses
of the artifact are narrowed to selectors that can overlap; derived uses are
all reported (a transform's selectors cannot be mapped back).  A consumer
whose use pins a version other than the current one is `outdated`.

`trace(workspace, registry, ref)` and `impact(workspace, registry, ref,
usage)` are shortcuts.

### Usage records (`docforge.usage.v1`)

The binding and figure packages record their consumers in usage files:

```json
{
  "schema": "docforge.usage.v1",
  "records": [
    {"consumer": "occurrence:main/abstract/value-1", "uses": ["data:result.summary@sha256:...#/barrier"]},
    {"consumer": "figure:response/panel_a", "uses": ["data:raw.samples#column/energy"]}
  ]
}
```

`consumer` is any `ResourceRef` text (typically a figure, a panel or an
occurrence); `uses` is a non-empty list of distinct `data:` references, each
optionally pinned and with a selector.  `UsageRecord`, `UsageSet`,
`read_usage(workspace, path)` and `write_usage(workspace, usage, path)` read
and write them; `impact` accepts any number of `UsageSet` or `UsageRecord`
items.

```python
from docforge.data import UsageRecord, UsageSet, impact, trace, write_usage

hops = trace(workspace, registry, "data:result.summary").hops
assert [hop.artifact for hop in hops] == ["result.summary", "raw.samples"]
assert hops[1].evidence == "imported" and hops[0].inputs[0].current is True

usage = UsageSet((
    UsageRecord("occurrence:main/abstract/value-1", (f"data:result.summary@{barrier.version}#/barrier",)),
    UsageRecord("figure:response/panel_a", ("data:raw.samples#row[sample=a1,temperature=300]/energy",)),
    UsageRecord("figure:response/panel_b", ("data:raw.samples#row[sample=b2,temperature=300]/energy",)),
))
write_usage(workspace, usage, "usage/main.json")
result = impact(workspace, registry, "data:raw.samples#row[sample=a1,temperature=300]", [usage])
assert [item.id for item in result.derived] == ["result.summary"]
assert {item.consumer for item in result.consumers} == {"occurrence:main/abstract/value-1", "figure:response/panel_a"}
```

## Command line

```
docforge data status|lock|verify|show|trace|impact
    [--workspace DIR] [--registry FILE] [--lock FILE] [--json]
```

Paths after `--registry`, `--lock` and `--usage` are workspace-relative.

| Command | Does |
| --- | --- |
| `status` | Prints each artifact's lock state; exit 0. |
| `lock [--accept]` | Prints the diff between the accepted lock and the candidate; writes the candidate only with `--accept`. |
| `verify` | Like `status`, exit 1 unless every artifact is `current` and the conversions match. |
| `show REF [--draft]` | Resolves REF (pinned unless `--draft`) and prints its inspection record. |
| `trace REF` | Upstream lineage. |
| `impact REF [--usage FILE ...]` | Derived artifacts and recorded consumers. |

Exit codes: 0 success; 1 when the state of the data refuses the request
(`verify` finds something not current; stale, unlocked, missing or corrupt
data; a wrong pinned version; a lineage cycle); 2 for usage errors (bad
arguments, reference or selector text, paths, an unreadable registry, lock
or usage file).  Errors print `error [<code>]: <message>`.

## Errors

Every refusal is a `DataError` (a `ValueError`) with a stable `code` and a
`diagnostic` (`docforge.pipeline.models.Diagnostic`).  The diagnostic
message passes through the pipeline's path redaction, which also replaces a
selector that starts with `/`; read the artifact id from
`diagnostic.details["artifact"]`.

## Limitations

- A digest proves byte identity, not correctness.  `recorded` says the
  helper observed the digests while the step ran; it does not authenticate
  the actor, and a consistent receipt written by hand cannot be told apart
  from a real one.  A receipt that has been edited is detected.
- `recorded_run` records declared inputs only (no sandbox, no replay).
- Units are checked strings, not physics; conversions are only those
  declared.  Formatting is fixed notation within 10^±30.
- Table cells are typed per cell (JSON number grammar → number, empty →
  missing, otherwise text); key cells are text; cells carry no uncertainty.
- A resolver or lineage graph reads the whole payload of each artifact it
  touches; there is no streaming or remote payload fetching, and an external
  archived asset is not fetched.
- Inspection checks decoded selector keys on the result and its upstream
  data references. It checks selectors belonging to other resource kinds as opaque
  text. It refuses values, keys or producer metadata containing recognized
  machine paths with `data.inspection_private`. JSON pointer selectors appear
  in inspection records as URI fragments, for example `#/mean`.
- `register_format` is per process.

## Static operation declarations

Import `describe_script` and `OperationDescription` from
`docforge.provenance`. A single declared Python source supplies a
first-paragraph module docstring by default. An explicit description
takes precedence. Missing, oversized or unsupported annotations do not
prevent a legacy run from completing. Direct extraction reports errors.
The parser reads at most 256 KiB plus one byte, checks the code pin
when supplied and never imports the source.

```python
"""Aggregate observations by sample."""
OPERATION = {"title": "Average observations", "stage": "analysis",
             "inputs": ["observations"], "outputs": ["summary"],
             "parameters": {"group": "sample identifier"}}
```

One literal dictionary may override title, summary, stage (import,
analysis, plot-data, render), inputs, outputs and parameters.
The `docforge.operation.v1` declaration records intent in
`operation_declaration`. Only actual receipt bindings form edges.
Target grants continue to govern summaries separately from data.
The activity key uses the receipt digest. An operation node reveals
only the allowed description and code basenames, never the declared
parameters or code body.
