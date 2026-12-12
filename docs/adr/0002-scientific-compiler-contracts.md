# ADR 0002: Minimal contracts for the scientific compiler

## Status

Accepted for slice V0 of issue 81. It fixes the shared vocabulary that the later slices (unified compilation, data binding, figures, audit, arguments) build on. Those slices add their own schemas; they do not change the rules below without amending this ADR.

## Decision

Six models stay distinct: the document tree, the data provenance graph, the figure model, the argument graph, the pipeline graph and the audit model. They do not share objects and there is no universal graph. They point at each other with `ResourceRef` text. The rules live in `docforge.contracts`; [docs/contracts.md](../contracts.md) is the reference.

**Id.** A logical id is chosen by the author and is stable across edits: lowercase ASCII, starting with a letter, alphanumeric runs joined by single `.`, `_` or `-`, at most 128 characters. Display numbers, parser offsets and file paths are never identities.

**Reference.** `kind:id[/part][@sha256:<hex>][#selector]`. The kinds are `data`, `figure`, `claim`, `relation`, `obligation`, `document`, `occurrence` and `receipt`; an unknown kind is rejected and adding one is a reviewed change. `part` names a sub-resource such as a panel. The selector is opaque at this level; its grammar belongs to the model that owns the kind. It must be one line of text that can be encoded as UTF-8, so every accepted reference can be hashed and written.

**Occurrence.** One use of a resource in a document is its own identity, `occurrence:<document_id>/<anchor>`, separate from the resource it shows. The anchor comes from a stable explicit source anchor supplied by the adapter.

**Digest.** `sha256:<64 lowercase hex>` over bytes, or over strict canonical JSON (sorted keys, no whitespace, no redaction, no coercion; `1` and `1.0` differ). A digest proves byte identity. It does not prove correctness, execution or review.

**Version.** The identity of one artifact version is the digest of `{payload, provenance, schema}`: the payload digest, the digest of its relevant provenance (or none) and the schema name. The same bytes with different provenance are different versions.

**Receipt.** One envelope, `docforge.receipt.v1`, for transforms, imports, renders, checks and reviews: kind, subject, input and output bindings with digests, actor, parameters, evidence level, status, policy and limitations. Its digest excludes the creation time. A stored receipt that does not match its digest is refused. The evidence levels are `recorded` (captured while the actor ran), `imported` (produced elsewhere or entered by hand), `replayed` (executed again and compared), `unknown` and `unavailable`. `recorded` and `replayed` receipts must bind at least one digest; `unknown` and `unavailable` receipts cannot have status `pass`. A string that starts like an absolute path is refused in parameters, limitations, policy and actor fields; this is a prefix test on the whole string, with the false positives and misses listed in the reference.

**Snapshot.** `docforge.snapshot.v1` is the set of pinned inputs of one build, unique by role and id, with an order-independent digest. Every backend output of a build reports the same snapshot digest.

**Configuration precedence.** `backend-default < project < target < override`, fixed. A backend's options are a frozen dataclass; its fields are the allowed keys and its defaults the backend defaults. Unknown keys and overrides outside the permitted set are errors. A schema whose annotations cannot be fully checked is refused. The merged values are constructed as the dataclass so its own validation runs, and the resolved values, the layer each came from and a digest go into the build manifest. The digest is computed over the unredacted values, so it changes whenever any value changes. String values are recorded verbatim. Only a path-typed value is treated as a path: a relative one is recorded as POSIX text, an absolute one is shown as `<absolute-path>` and its key is listed under `redacted`, which tells the reader that the shown values are not the digest preimage and that the digest is specific to the machine layout.

**Capability.** A backend states `supported`, `degraded`, `unsupported` (it can never do this) or `unavailable` (it could, but a tool or input is missing now). Every status except `supported` becomes a warning diagnostic with a distinct code. Nothing reports a missing capability as passed.

**HTML handles.** Generated HTML marks an inspectable element with a fixed class (`df-data` for bound scientific content, `df-figure`, `df-claim`, `df-relation`, plus `df-panel` and `df-mark`), `data-df-ref`, `data-df-occurrence` and `data-df-state` (`current`, `stale`, `unknown`, `unavailable`). Inspection metadata sits in one JSON script element with id `df-metadata`. The schema name is `docforge.html.v1`.

**CLI extension point.** A new top-level command is one module in `docforge.cli.commands` with a `register(subparsers)` function that adds one sub-command and sets its `handler`. `docforge.cli` discovers the modules; a reused command name, a missing `register` or a missing handler is an error at start-up.

## Non-goals

This ADR does not freeze the figure, panel or plot-data schema, the audit obligation and gate schema, the argument and claim schema, the data lock and selector grammar, or the HTML document structure beyond the handle names above. It does not define collaboration, sessions or permissions.

The contracts do not authenticate actors, sandbox execution or judge scientific validity. A receipt records what its caller states; whether it satisfies a requirement is decided by the audit model.

## Compatibility

[ADR 0001](0001-semantic-document-hub.md) stands. `SemanticDocument` remains the only document tree; `DocumentSpec` and `PipelineSpec` remain the build declarations; `PipelineRunner` and `Registry` remain the only runner and target registry. `docforge.contracts` adds no second tree, registry or runner. It reuses `confined_path`, `Diagnostic` and the staged publication helpers.

`Capability` does not replace `FormatCapabilities`, which describes what node kinds a document format can carry. `docforge.contracts.canonical_json` does not replace `docforge.pipeline.models.canonical_json`, which redacts path-like text for build manifests and is unsuitable for hashing scientific payloads. Existing manifests, sidecars and their bare-hex `sha256` fields are unchanged; `digest_from_hex` and `digest_hex` convert between the two spellings.

Existing commands and their exit codes are unchanged. They are still dispatched by name; only commands registered through the extension point use a `handler`.
