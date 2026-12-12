# Shared contracts (`docforge.contracts`)

`docforge.contracts` holds the few rules that the data, figure, HTML, audit
and argument packages must agree on: how a resource is named and referenced,
what a digest and a version are, what a receipt looks like, how layered
configuration resolves, how a missing capability is reported, and how an
inspection handle is spelled in generated HTML.  It also documents how a new
CLI command is added.

It does not define figure, audit, argument, data-lock or HTML document
schemas.  Those belong to the packages that own them.  The design decisions
are recorded in [ADR 0002](adr/0002-scientific-compiler-contracts.md).

The package imports only the standard library, `docforge.pipeline.models`
and `docforge.publish`.  Every Python block on this page is executed by
`tests/test_contracts_docs.py`, in order, in one namespace.

## Ids and references

A logical id is chosen by the author and stays the same while the content
around it changes.  Grammar: lowercase ASCII, starting with a letter,
alphanumeric runs joined by single `.`, `_` or `-`, at most 128 characters
(`ID_PATTERN`, `MAX_ID_LENGTH`).  A display number ("Figure 3"), a parser
offset and a file path are never identities.  The grammar cannot detect every
misuse: `raw.csv` is a valid id, so choosing meaningful ids remains the
author's job.

The same grammar is used for receipt kinds, binding and pin roles and
capability names, such as `data.transform`.

A `ResourceRef` points at a resource.  Its text form is the only serialized
form:

```
kind:id[/part][@sha256:<hex>][#selector]
```

| Field | Meaning |
| --- | --- |
| `kind` | One of `RESOURCE_KINDS`: `data`, `figure`, `claim`, `relation`, `obligation`, `document`, `occurrence`, `receipt`. An unknown kind is rejected; adding one is a reviewed change to that set. |
| `id` | The logical id. |
| `part` | Optional sub-resource such as a panel or series: `/`-separated logical ids. |
| `version` | Optional pinned version, a digest (see below). Without it the reference means "whatever the resolver pins". |
| `selector` | Optional location inside the resource. Everything after the first `#` is kept verbatim. Its grammar belongs to the model that owns the kind. It must be non-empty, one line, and encodable as UTF-8: control characters, line and paragraph separators (U+2028, U+2029) and unpaired surrogates are refused. |

```python
from docforge.contracts import OccurrenceId, ResourceRef, digest_bytes, validate_id

assert validate_id("result.metric", label="datum id") == "result.metric"

ref = ResourceRef.parse("figure:response_curve/panel_a")
assert (ref.kind, ref.id, ref.part) == ("figure", "response_curve", "panel_a")

version = digest_bytes(b"example payload")
pinned = ResourceRef("data", "result.metric", version=version, selector="/rows/3/energy")
assert str(pinned) == f"data:result.metric@{version}#/rows/3/energy"
assert ResourceRef.parse(str(pinned)) == pinned
assert str(pinned.unpinned()) == "data:result.metric#/rows/3/energy"
assert str(pinned.without_selector()) == f"data:result.metric@{version}"

for bad in ("table:t1", "data:Result", "data:x#", "figure:Figure 3"):
    try:
        ResourceRef.parse(bad)
    except ValueError:
        pass
    else:
        raise AssertionError(bad)
```

`parse` trims and normalizes nothing, so `str(ResourceRef.parse(text)) == text`
for every accepted text, and every accepted text can be encoded as UTF-8.
`ref.with_version(digest)` pins a reference and `ref.unpinned()` removes the
version again; both keep the selector.  `ref.without_selector()` gives the
reference to the whole resource or part and keeps the version.  Use
`parse_ref(value)` where either a `ResourceRef` or its text may arrive, and
`is_known_kind(kind)` to test a kind without parsing.

### Occurrences

A document occurrence is one use of a resource in a document.  The same datum
can appear in the abstract, in a table and in the supplement; those are three
occurrences of one resource.  An `OccurrenceId` is
`occurrence:<document_id>/<anchor>`, where the anchor is one or more
`/`-separated logical ids supplied by the adapter from a stable explicit
source anchor.  A character offset or a body-child index is not an anchor.

```python
occurrence = OccurrenceId("main", "abstract/value-1")
assert str(occurrence) == "occurrence:main/abstract/value-1"
assert OccurrenceId.parse(str(occurrence)) == occurrence
assert occurrence.to_ref() == ResourceRef("occurrence", "main", part="abstract/value-1")
assert OccurrenceId.from_ref(occurrence.to_ref()) == occurrence
```

`OccurrenceId.from_ref` refuses a reference of another kind, one without an
anchor, and one that carries a version or selector.  `parse_occurrence(value)`
accepts an `OccurrenceId` or its text.

## Digests, canonical JSON and versions

A digest is the string `sha256:<64 lowercase hex>`.  Other spellings (bare
hex, upper case, another algorithm) are rejected, not normalized.  `Digest`
is a type alias for `str`.

| Function | Result |
| --- | --- |
| `is_digest(value)` / `parse_digest(value, label=...)` | Test, or validate and return. |
| `digest_bytes(payload)` | Digest of bytes. Text must be encoded by the caller. |
| `digest_file(path)` | Digest of a file, read in chunks. |
| `canonical_json(value)` / `digest_json(value)` | Strict JSON text, and the digest of its UTF-8 bytes. |
| `digest_from_hex(hex)` / `digest_hex(digest)` | Convert to and from the bare hex used by `ArtifactRef.sha256`. |
| `version_id(payload_digest, provenance_digest=None, schema="")` | Identity of one artifact version. |

`canonical_json` is strict and unredacted: sorted keys, no whitespace,
non-ASCII characters written as themselves.  It accepts `dict` with string
keys, `list`/`tuple`, `str`, `int`, `float`, `bool` and `None`.  NaN,
infinities, non-string keys and any other type raise an error that names the
JSON path of the offending value.  `1` and `1.0` are different payloads, and
so are `0.0` and `-0.0`.  Strings are not Unicode-normalized.

This is not `docforge.pipeline.models.canonical_json`.  That function serves
build manifests: it replaces path-like strings with `<absolute-path>` and
stringifies unknown objects, so it must not be used to hash scientific
payloads.

```python
from docforge.contracts import canonical_json, digest_json, is_digest, version_id

assert canonical_json({"unit": "eV", "energy": 1.25}) == '{"energy":1.25,"unit":"eV"}'
assert digest_json({"a": 1, "b": 2}) == digest_json({"b": 2, "a": 1})
assert digest_json({"value": 1}) != digest_json({"value": 1.0})

try:
    canonical_json({"rows": [{"energy": float("nan")}]})
except ValueError as error:
    assert "$.rows[0].energy" in str(error)

payload = digest_bytes(b"1.25 eV")
recorded = version_id(payload, provenance_digest=digest_bytes(b"receipt of run a"))
rerun = version_id(payload, provenance_digest=digest_bytes(b"receipt of run b"))
assert is_digest(recorded) and recorded != rerun != version_id(payload)
```

A version identifies the actual payload together with its relevant
provenance.  The same bytes produced by a different run are a different
version, which is how a recomputed value that rounds to the same displayed
number can still invalidate what depends on it.  A digest proves that bytes
are identical.  It does not prove that they are correct, that anything was
executed, or that anyone reviewed them.

## Receipts

`Receipt` is one envelope, schema `docforge.receipt.v1` (`RECEIPT_SCHEMA`),
for data transforms and imports, figure renders, audit checks and reviews.
The allowed actor types and statuses are exported as `ACTOR_TYPES` and
`RECEIPT_STATUSES`.  `utc_timestamp()` returns the current time in the form
`created_at` accepts.

| Field | Meaning |
| --- | --- |
| `kind` | The operation, for example `data.transform`. Logical-id grammar, open vocabulary. |
| `subject` | `ResourceRef` text the receipt is about. |
| `inputs`, `outputs` | `Binding(role, ref, digest)` items: what was actually read and written. `digest` is required. Order is content. A `(role, ref)` pair may appear once per list. |
| `actor` | `Actor(type, id, version="")` with type `tool`, `human` or `agent`. |
| `parameters` | Strict JSON data (see `canonical_json`). |
| `evidence` | One of `EVIDENCE_LEVELS`. |
| `status` | `pass`, `fail` or `not_applicable`. |
| `policy` | Optional policy id/version the work was judged against. |
| `limitations` | Plain statements of what the receipt does not show. Each is one trimmed, non-empty line of text. |
| `created_at` | Optional ISO-8601 time with a UTC offset. Not part of the digest. |

Evidence levels:

| Level | Meaning |
| --- | --- |
| `recorded` | The actor captured inputs, parameters and outputs while it ran. |
| `imported` | Evidence produced elsewhere or entered by hand, taken on trust. |
| `replayed` | A recorded operation was executed again and its outputs compared. |
| `unknown` | A result exists but nobody can say how it was produced. |
| `unavailable` | Evidence was required and could not be obtained. |

`receipt.digest` is `digest_json` of the content without `created_at`, so the
same work recorded twice has the same digest.  `to_dict()` adds `schema` and
`digest`.  `Receipt.from_dict()` recomputes the digest and refuses a record
whose stored digest differs, as well as an unknown schema, unknown or missing
fields, malformed references and digests.

Three rules keep a receipt from saying more than was recorded:

- `recorded` and `replayed` receipts must bind at least one input or output
  digest.  There is no helper that builds a `recorded` receipt from a
  finished output; the caller passes the digests it observed.
- A receipt whose evidence is `unknown` or `unavailable` cannot have status
  `pass`.  `Receipt.for_unavailable(subject, kind, reason)` builds the honest
  "no evidence" record: status `not_applicable`, no bindings, the reason as
  its limitation.
- A string that starts the way an absolute path starts is refused in
  `parameters` (values and object keys, at any depth), in each entry of
  `limitations` (and therefore in the `for_unavailable` reason), in `policy`
  and in the actor's `id` and `version`.  Store a workspace-relative path or
  a resource reference instead.

The path rule is a prefix test on the whole string (`is_absolute_path`) and
nothing more.  It refuses a string that begins with `/`, with two
backslashes, or with a drive letter, a colon and a separator.  That includes
text that is not a path: `/`, `/regex/`, a LaTeX row terminator, and a
JSON-pointer-like selector such as `/rows/3`, which must therefore be stored
inside reference text (`data:result.metric#/rows/3`) and not as a bare
parameter value.  It does not catch a `file://` URL, `~/x`, a rooted Windows
path without a drive (`\Users\x`), a path after leading whitespace, or a path
inside a longer sentence.  Selector text in `subject` and in binding
references is not checked for paths.

The free-text fields (`limitations`, `policy`, actor `id` and `version`) are
single lines: control characters, line separators and unpaired surrogates are
refused, as is leading or trailing whitespace.  Together with the reference
grammar and strict `parameters` this means every receipt that can be
constructed has a digest and can be written.

`Receipt` is a frozen dataclass, but `parameters` is a `dict`.  Do not mutate
it after construction; `digest` is computed from the current content.  For
the same reason a receipt is not hashable; key by `receipt.digest`.

`write_receipt(receipt, root, relative_path, overwrite=False)` confines the
path under `root`, stages the file beside its destination, reads it back and
checks its digest, then moves it into place.  The file is UTF-8 JSON with
sorted keys, two-space indentation and a trailing newline.
`read_receipt(root, relative_path)` verifies the record again.

```python
from pathlib import Path

from docforge.contracts import Actor, Binding, Receipt, read_receipt, write_receipt

raw = digest_bytes(b"raw observations")
table = digest_bytes(b"derived table")
receipt = Receipt(
    kind="data.transform",
    subject="data:result.metric",
    actor=Actor("tool", "example.transform", "1.2.0"),
    evidence="recorded",
    status="pass",
    inputs=(Binding("source", "data:raw.observations", raw),),
    outputs=(Binding("output", "data:result.metric", table),),
    parameters={"method": "mean", "window": 5},
    limitations=("inputs were read from the working tree",),
)
workspace = Path("workspace")
write_receipt(receipt, workspace, "receipts/result.metric.json")
assert read_receipt(workspace, "receipts/result.metric.json") == receipt

stored = receipt.to_dict()
stored["status"] = "fail"  # edited by hand, digest left as it was
try:
    Receipt.from_dict(stored)
except ValueError as error:
    assert "does not match its digest" in str(error)

missing = Receipt.for_unavailable("data:raw.observations", "data.import", "raw observations are not archived")
assert (missing.evidence, missing.status) == ("unavailable", "not_applicable")
```

Limits: the envelope stores what it is told.  It does not authenticate the
actor, does not check that a `human` actor exists, and cannot tell whether a
caller who writes `recorded` really recorded the digests at execution time.
The digest check detects an edited record; it does not stop someone from
writing a new, internally consistent record.  Deciding whether a receipt
satisfies an obligation is the audit package's job.  The absolute-path rule
is the prefix heuristic described above, with the false positives and the
misses listed there.

## Snapshots

A `Snapshot` (schema `docforge.snapshot.v1`, `SNAPSHOT_SCHEMA`) is the set of
inputs of one build, each fixed to the bytes that were used.  Every backend
output of that build reports the same snapshot digest.

`InputPin(role, id, digest, path="")`: `role` is an open label in logical-id
grammar (`source`, `data`, `figure`, `config`, `toolchain`), `id` a logical
id, `digest` the digest of the input's bytes as built, `path` an optional
workspace-relative location.  `Snapshot(pins)` rejects a repeated
`(role, id)` and stores pins sorted, so its digest does not depend on the
order pins were collected in.  The digest covers role, id and digest of every
pin, not the path.  `Snapshot.from_dict` refuses a record whose digest does
not match its pins.

```python
from docforge.contracts import InputPin, Snapshot

source = InputPin("source", "main", digest_bytes(b"manuscript text"), path="manuscript/main.md")
data = InputPin("data", "result.metric", table, path="data/result.json")
snapshot = Snapshot((source, data))
assert snapshot == Snapshot((data, source)) and snapshot.digest == Snapshot((data, source)).digest
assert Snapshot.from_dict(snapshot.to_dict()) == snapshot
assert snapshot.get("data", "result.metric").digest == table
```

Equal snapshot digests mean equal pinned bytes.  They do not mean that two
backends rendered those bytes with the same fidelity; that is what capability
reports are for.

## Layered configuration

`CONFIG_LAYERS` fixes the precedence, lowest to highest:

```
backend-default < project < target < override
```

A backend declares its options as a frozen dataclass.  Its fields are the
allowed keys and its field defaults are the backend defaults.
`resolve_config(schema, layers, permitted_overrides=None)` merges
`ConfigLayer(name, values, source="")` items and constructs the dataclass
from the result, so the schema's own `__post_init__` checks (including
conditional requirements) run on the final values.

- Layers are given lowest first, each name at most once; any may be omitted.
  Out-of-order or repeated layers raise `ValueError`.
- A key that is not a schema field raises `ValueError` naming the key and the
  layer.
- With `permitted_overrides`, an `override` layer may set only those keys.
- A later layer replaces a key's whole value.  Nested mappings are not merged.
  An absent key is "not set"; a `None` value sets `None`.
- A value of the wrong type raises `ValueError` naming the key.  Three
  conversions are applied because JSON, YAML and command lines cannot express
  the target type: `str` to a path type, `list` to `tuple`, and `int` to
  `float` when the integer has an exact float value.  Nothing else is
  converted: `"300"` is not an `int`, `1` is not a `bool`, a string is not an
  enum member, and a string is never accepted where a container is expected.
- Supported annotations: `Any`; `str`, `int`, `float`, `bool`; path types;
  `Literal[...]`; `X | None` / `Optional[X]` and other unions; `tuple[X, ...]`
  and fixed-length `tuple[X, Y]`; `list[X]`, `set[X]`, `frozenset[X]`;
  `Sequence[X]` (a list or tuple, kept as given); `dict[str, X]` and
  `Mapping[str, X]`; the same containers without parameters; and any other
  plain class such as an `Enum` or a dataclass (instance check).  Elements
  are checked against the element annotation.
- Any other annotation is refused: `resolve_config` raises `TypeError` naming
  the field when the schema uses, for example, `Iterable[str]`, `Callable`, a
  type variable or a mapping with non-string keys, whether or not a layer sets
  that field.  A value is never accepted on a check that covers only part of
  the annotation.
- Annotations are read with `typing.get_type_hints`, so a schema that uses
  `from __future__ import annotations` must be defined at module level.

`ResolvedConfig.value` is the constructed instance.  `ResolvedConfig.origins`
maps every key to the layer that supplied it.

`ResolvedConfig.digest` identifies the resolved values.  It is computed over
their canonical JSON with nothing redacted, so two configurations that differ
in any value have different digests.

`to_manifest()` returns `{"values", "origins", "digest", "redacted"}` as JSON
data:

- A `str` value is recorded verbatim, whatever it looks like (`/`,
  `/static/x.js`, `//w:p`, `C:\x`).  Mapping keys inside a value must be
  strings and are recorded verbatim as well.
- Only a path-typed value (a `PurePath`, at the top level or nested in a
  value) is treated as a path.  It is recorded as POSIX text, so
  `templates\base.docx` and `templates/base.docx` give the same record and
  the same digest.
- An absolute path in a path-typed value is shown in `values` as
  `<absolute-path>`, so the manifest does not record a workstation layout.
  `redacted` lists the keys where that happened.  For those keys `values` is
  not what the digest was computed from: the digest still covers the real
  path, so it tells two different absolute paths apart and is specific to the
  machine layout.  `redacted` is empty when `digest == digest_json(values)`.

```python
from dataclasses import dataclass

from docforge.contracts import CONFIG_LAYERS, ConfigLayer, resolve_config


@dataclass(frozen=True)
class ExampleConfig:
    columns: str = "one"
    dpi: int = 300
    template: Path | None = None
    formats: tuple[str, ...] = ("svg",)

    def __post_init__(self) -> None:
        if self.columns not in {"one", "two"}:
            raise ValueError(f"columns must be 'one' or 'two': {self.columns!r}")


assert CONFIG_LAYERS == ("backend-default", "project", "target", "override")
resolved = resolve_config(
    ExampleConfig,
    [
        ConfigLayer("project", {"dpi": 200, "template": "templates/base.docx"}),
        ConfigLayer("target", {"formats": ["svg", "pdf"]}, source="target main"),
        ConfigLayer("override", {"dpi": 600}),
    ],
    permitted_overrides={"dpi"},
)
assert resolved.value == ExampleConfig(dpi=600, template=Path("templates/base.docx"), formats=("svg", "pdf"))
assert resolved.origins == {"columns": "backend-default", "dpi": "override", "template": "project", "formats": "target"}
manifest = resolved.to_manifest()
assert manifest["values"]["template"] == "templates/base.docx" and manifest["values"]["formats"] == ["svg", "pdf"]
assert manifest["redacted"] == [] and manifest["digest"] == digest_json(manifest["values"]) == resolved.digest

elsewhere = resolve_config(ExampleConfig, [ConfigLayer("project", {"template": "/srv/shared/base.docx"})])
record = elsewhere.to_manifest()
assert record["values"]["template"] == "<absolute-path>" and record["redacted"] == ["template"]
other = resolve_config(ExampleConfig, [ConfigLayer("project", {"template": "/srv/other/base.docx"})])
assert other.to_manifest()["values"] == record["values"] and other.digest != elsewhere.digest

try:
    resolve_config(ExampleConfig, [ConfigLayer("target", {"colour": "red"})])
except ValueError as error:
    assert "'colour'" in str(error) and "'target'" in str(error)
```

Limits: a configuration with an absolute path has a digest that changes when
the same project is built from another directory or machine, and its
manifest does not show the path; keep configured paths workspace-relative.
A path stored in a plain `str` field is not recognized as a path: it is
recorded verbatim, absolute or not, so declare path options with a path type.
The schema checker rejects unions that mix a path type with `str`; use
`Path` or `Path | None` for a path option. It also rejects `TypedDict` and
protocols without runtime instance checks, naming the field before applying
any configuration layer.
The resolver does not read profile files or parse command lines, and it does
not replace `StyleProfile` or `PipelineSpec`.

## Capabilities

`Capability(name, status, detail="")` is one statement by a backend or
provider.  `CapabilityReport(subject, capabilities)` collects the statements
for one subject: a logical id naming a backend (`html`) or reference text
naming a resource or part (`figure:response_curve/panel_a`), without a
selector.

| Status | Meaning |
| --- | --- |
| `supported` | Done as specified. |
| `degraded` | Done with a stated loss. |
| `unsupported` | This backend can never do it. |
| `unavailable` | It could, but a tool or input is missing right now. |

The four statuses are exported as `CAPABILITY_STATUSES`.  `report.get(name)` returns the statement or `None`.  `None` means "not
stated", never "supported".  `to_diagnostics()` returns one warning
`Diagnostic` per statement that is not `supported`, with code
`capability.degraded`, `capability.unsupported` or `capability.unavailable`.
A `supported` statement produces no diagnostic, so there is no info-level
"pass" entry.  The diagnostics carry `details["category"] == "capability"`;
`to_diagnostics(category="loss")` marks them as losses under the existing
fidelity contract, where `loss_policy=error` refuses to publish.

```python
from docforge.contracts import Capability, CapabilityReport

report = CapabilityReport(
    "figure:response_curve",
    (
        Capability("export.svg", "supported"),
        Capability("export.pdf", "degraded", "raster panel embedded at 300 dpi"),
        Capability("export.png", "unavailable", "rasterizer is not installed"),
    ),
)
assert [item.code for item in report.to_diagnostics()] == ["capability.degraded", "capability.unavailable"]
assert all(item.severity == "warning" for item in report.to_diagnostics())
assert report.get("zoom") is None
```

`Diagnostic` redacts text that looks like an absolute path, and a selector
that starts with `/` looks like one.  Do not put selector text into a
capability `detail`; name the resource or part instead.

## HTML inspection handles

`docforge.contracts.dom` fixes the names an inspectable element carries in
generated HTML, so that every package emitting HTML spells them the same way.
It renders nothing, and the rest of the HTML document structure belongs to
the HTML backend.

| Name | Value |
| --- | --- |
| `HTML_SCHEMA` | `docforge.html.v1` |
| `ATTR_REF` | `data-df-ref`: `ResourceRef` text |
| `ATTR_OCCURRENCE` | `data-df-occurrence`: `OccurrenceId` text |
| `ATTR_STATE` | `data-df-state`: one of `STATES` |
| `STATES` | `current`, `stale`, `unknown`, `unavailable` |
| `CLASS_BY_KIND` | `data` → `df-data`, `figure` → `df-figure`, `claim` → `df-claim`, `relation` → `df-relation` |
| `CLASS_PANEL` | `df-panel`: a figure reference with a part, `figure:<id>/<panel>` |
| `CLASS_MARK` | `df-mark`: a drawn element whose reference is the `data:` record it draws |
| `METADATA_ELEMENT_ID` | `df-metadata`: id of the single `<script type="application/json">` element with inspection metadata |

`handle_attrs(ref, occurrence=None, state=None, css_class=None)` validates
its arguments and returns the attribute mapping.  Without `css_class` the
class comes from `CLASS_BY_KIND`; a kind with no entry raises `ValueError`.
An explicit `css_class` must be one of `HANDLE_CLASSES` and must fit the
reference.

```python
from docforge.contracts import CLASS_PANEL, handle_attrs

attrs = handle_attrs("data:result.metric#/value", occurrence=occurrence, state="stale")
assert attrs == {
    "class": "df-data",
    "data-df-ref": "data:result.metric#/value",
    "data-df-occurrence": "occurrence:main/abstract/value-1",
    "data-df-state": "stale",
}
assert handle_attrs("figure:response_curve/panel_a", css_class=CLASS_PANEL)["class"] == "df-panel"
```

Values are returned unescaped.  A selector may contain `"`, `<` and `&`, so
the caller's HTML serializer must escape every attribute value.

## Path helpers

Records written by these contracts hold workspace-relative POSIX-style paths
only.  The helpers behave the same on every platform.

- `is_absolute_path(text)`: true when the string starts with `/`, with two
  backslashes, or with a drive letter, a colon and a separator.  It is a
  prefix test: it also matches non-path text that starts that way, and it
  misses `file://` URLs, `~/x`, drive-less `\Users\x` and paths inside longer
  text.
- `portable_path(value, label="path")`: the normalized workspace-relative
  form; raises `ValueError` for an absolute, empty or escaping path.
- `absolute_path_locations(value)`: the JSON paths of every string (value or
  key) in JSON data that is an absolute path.
- `ABSOLUTE_PATH_PLACEHOLDER`: the text `<absolute-path>` that a
  configuration manifest shows in place of an absolute path-typed value.

```python
from docforge.contracts import absolute_path_locations, is_absolute_path, portable_path

assert is_absolute_path("C:\\project\\raw.csv") and is_absolute_path("/srv/project/raw.csv")
assert not is_absolute_path("data/raw.csv")
assert portable_path("data\\tables/../raw.csv") == "data/raw.csv"
assert absolute_path_locations({"files": ["data/raw.csv", "/srv/raw.csv"]}) == ("$.files[1]",)
```

## Adding a CLI command

A new top-level command is one module in `src/docforge/cli/commands/`.
`src/docforge/cli/__init__.py` is not edited.  When the parser is built,
`register_commands` imports every module of that package in name order
(names starting with `_` are skipped) and calls its `register(subparsers)`.

The module's `register`:

- adds exactly one top-level sub-command with `subparsers.add_parser(...)`;
- calls `parser.set_defaults(handler=run)`, where `run(args)` takes the parsed
  `argparse.Namespace` and returns the exit code.

`docforge.cli.main` calls the handler inside its existing error handling: a
`ValueError`, `RuntimeError`, `FileNotFoundError` or `FileExistsError` prints
`error: ...` to stderr and exits 2.  A command with nested sub-commands sets
a handler on each nested parser as well; the innermost one is called.

```python
import argparse


def run(args: argparse.Namespace) -> int:
    # Import the feature package here, not at module level.
    print(ResourceRef.parse(args.ref).kind)
    return 0


def register(subparsers) -> None:
    parser = subparsers.add_parser("ref-kind", help="Print the kind of a resource reference")
    parser.add_argument("ref")
    parser.set_defaults(handler=run)


example = argparse.ArgumentParser(prog="example")
register(example.add_subparsers(dest="command", required=True))
parsed = example.parse_args(["ref-kind", "figure:response_curve"])
assert parsed.handler(parsed) == 0
```

Rules the hook enforces, each with a `RuntimeError` naming the module: the
module defines `register`; it adds exactly one command; that command has a
callable `handler`; its name is not already taken (by a built-in command or
by another module).  An import error in a command module is not caught.

The names of the built-in commands (`audit`, `build`, `check`, `convert`,
`export`, `gate`, `pipeline` and the rest of `docforge --help`) are reserved.
A command module cannot add sub-commands or options to a built-in command; it
must use a new top-level name.  The hook does not police a module that
reaches into another command's parser, so that is a rule for review.

Every command module is imported whenever the CLI starts, also for unrelated
commands.  A module must import only the standard library at module level and
import its feature package and optional dependencies inside the handler.
Keep the module thin: it parses arguments and calls library functions.
