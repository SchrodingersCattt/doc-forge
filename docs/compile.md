# Unified compilation (`docforge.compile`, `docforge compile`)

`docforge.compile` builds the documents declared in a `docforge.pipeline.v1`
spec with typed, recorded configuration.  It adds no second target registry,
document tree or build runner:

- the targets are the `documents` of the `PipelineSpec`;
- the renderer options are frozen dataclasses with the defaults of the
  existing `md2docx` / `tex2docx` commands;
- layering uses `docforge.contracts.resolve_config`;
- a plan is a list of ordinary `StageSpec`s appended to the consumer's own
  spec and run by the existing `PipelineRunner`, so the consumer's stages,
  gates, validators, release policy, manifest and atomic publication apply
  unchanged.

The Python API and the command line build the same `BuildRequest` and call the
same functions; the legacy commands and `docforge.api` are not changed.

## Example

A workspace with `text/note.md` and this `docforge.pipeline.json` in its root:

```json
{
  "schema": "docforge.pipeline.v1",
  "documents": [
    {"id": "note", "source": {"format": "markdown", "inputs": ["text/note.md"]}, "outputs": ["docx"]}
  ],
  "policy": {"compile": {
    "permitted_overrides": ["title", "line_numbers"],
    "profiles": {"draft": {"backends": {"markdown-docx": {"title": "Draft"}}}}
  }}
}
```

```bash
docforge compile note --workspace . --plan
docforge compile note --workspace . --profile draft --output-dir ../dist
docforge compile --workspace . --set title="Final title" --output-dir ../dist
```

The same build from Python:

```python
from docforge.compile import BuildRequest, compile_targets, load_spec

spec = load_spec("project")
result = compile_targets("project", spec, BuildRequest(targets=("note",), profile="draft"), output_dir="dist")
assert result.success, result.pipeline.report
print(result.plan.snapshot.digest)
```

## Targets and sources

A target is a `DocumentSpec`.  Its `source` mapping says what it is built
from; an unknown key is refused.  Every path is workspace-relative; an
absolute path, a path that climbs above the workspace, a missing file and a
path through a symbolic link or directory junction are refused when planning.
Markdown image paths are checked as written before dependency discovery resolves
them. Paths in fenced examples remain literal.

| key | formats | meaning |
| --- | --- | --- |
| `format` | all | `markdown` or `latex` (required) |
| `inputs` | markdown | Markdown files, merged in order (required, non-empty) |
| `main` | latex | main TeX file (required) |
| `si`, `bib` | latex | supplement and bibliography; they become the `si` / `bib` options of `tex-docx` and may not also be set in `policy.compile` target values |
| `resources` | all | extra files or directories to pin (every file under a directory is pinned) |
| `citations_from` | all | the dependency whose citation numbers this target reuses (see below) |

`outputs` lists the formats to build. The legacy adapters write `docx`.
Projects that declare `policy.scientific` can also request `html` and
native `pdf`. Request `docx` alongside `pdf` so the PDF renderer consumes
the same staged Word document. See the [scientific workspace guide](workspace.md).
`depends_on` orders the
targets: requesting `si` also builds what it depends on, first.  A target that
is built only as a dependency is built in the requested formats it declares.
With no target named, every document of the spec is built, so every document
must then have a compile `source` and `outputs`.

## Backends and configs

A backend has a name, the source formats it reads, one output format, a config
dataclass and a `build(BuildContext) -> BackendResult` function.  There is at
most one backend per (source format, output format) pair.  A requested format
with no backend is a planning error naming the target and the format.

| backend | source | output | config |
| --- | --- | --- | --- |
| `markdown-docx` | markdown | docx | `MarkdownDocxConfig` |
| `tex-docx` | latex | docx | `TexDocxConfig` |
| `scientific-html` | markdown, latex | html | `HtmlConfig`, with `policy.scientific` |
| `scientific-pdf` | markdown, latex | pdf | `PdfConfig`, with `policy.scientific` and a native PDF renderer |
| `scientific-pptx` | markdown, latex | pptx | `PptxConfig`, with `policy.scientific`; see [interoperability.md](interoperability.md#slides-as-a-compile-target) |

The option names are the `dest` names of the `docforge md2docx` /
`docforge tex2docx` arguments (`--font` is `font_family`, `--style` is
`style_profile`), with the same defaults, choices and conditional rules:
options that need `template`, `metadata` required with `template`,
`standalone_style` only without `template`, positive font sizes, an ASCII
letter `numbering_prefix`.  `tests/test_compile_config.py` compares the fields
with the command-line definitions, so an option added to a command without a
config field fails.  The arguments that describe one invocation are not
options: `inputs`, `output`, `force`, `roundtrip_manifest` (md2docx) and
`main`, `output`, `force` (tex2docx).

`manifest_dir`, `sidecar_dir` and `checksum_path` exist for parity with
`md2docx` but are refused inside a compile build: the publication's own
`manifest.json` and `checksums.sha256` record every output, and the legacy
assembly manifest records machine paths.

`config.to_namespace(...)` returns the `argparse.Namespace` the unchanged
renderers read, and `to_dict()` / `from_mapping()` convert to and from JSON
data.

## Profiles and precedence (`policy.compile`)

```json
{"compile": {
  "permitted_overrides": ["body_font_size", "line_numbers"],
  "backends": {"markdown-docx": {"template": "templates/base.docx", "metadata": "text/metadata.md"}},
  "targets": {"si": {"markdown-docx": {"numbering_prefix": "S"}}},
  "profiles": {
    "draft":      {"backends": {"markdown-docx": {"line_numbers": "on"}}},
    "submission": {"backends": {"markdown-docx": {"line_numbers": "off"}},
                   "targets":  {"si": {"markdown-docx": {"native_toc": true}}}}
  }}}
```

Layers, lowest first: dataclass defaults (`backend-default`) < `backends`
values (`project`) < `targets[<id>]` values (`target`) < request overrides
(`override`).  `backends` and `targets` directly under `compile` apply to every
request; a selected profile replaces them key by key.  A later layer replaces
a key's whole value.

A profile only selects option values.  A profile (or the `compile` mapping)
that declares `documents`, `source`, `sources`, `inputs`, `outputs`,
`depends_on` or `stages` is refused.  Unknown backends, unknown options,
unknown target ids and unknown profile names are refused.

`permitted_overrides` lists the options a request may override; each must be
an option of a registered backend.  When the key is absent, every option may
be overridden.  An override that names no option of any selected backend is
refused.

## Requests and plans

`BuildRequest(targets=(), profile=None, formats=None, overrides={}, strict=False, publish=True)`
is the whole request; it never carries a command to run.  `strict` sets the
release policy's `warnings_as_errors`, so any warning fails the build
(including a capability that is not `supported`).  `publish=False` leaves a
verified build staged instead of replacing the publication.

`plan_build(spec, request, *, workspace) -> BuildPlan` renders nothing and
writes nothing.  It raises `PlanningError` (a `ValueError`) naming the target,
key or path for every refusal listed in this document, a dependency cycle,
and a generated stage id (`compile.<target>.<format>`) that the spec already
uses.  The plan holds:

- `builds`: per (target, backend) the `ResolvedConfig`
  (`config.to_manifest()` gives `values`, `origins`, `digest`, `redacted`) and
  its pins;
- `snapshot`: a `docforge.contracts.Snapshot` of every pinned input: each
  source file, resource, option file (template, metadata, bibliography, style
  profile, citation base, TeX companions) by the SHA-256 of its bytes on disk
  at planning time, so uncommitted and untracked files are pinned as they
  are, plus one `config` pin per resolved config. The snapshot also includes
  the effective pipeline declaration and, with `load_spec`, the bytes of its
  JSON or YAML file. TeX companion overrides pin the effective `si` or `bib`
  selected by configuration resolution;
- `pipeline`: the consumer's spec with the generated stages appended.

`plan.to_dict()` (schema `docforge.compile.plan.v1`, printed by `--plan`)
contains no absolute path.

## Running

`compile_targets(workspace, spec, request, *, output_dir=None, registry=None, run_id=None) -> BuildResult`
plans and then calls `run_plan(plan, workspace, ...)`.  `run_plan` registers
the stage kind `docforge.compile` on a new `Registry` (copying the consumer's
stages, gates and validators; a consumer registry that already uses the kind is
refused) and runs `PipelineRunner`.  `output_dir` defaults to
`<workspace>/dist`.  `BuildResult` has `plan`, `pipeline` (the runner's
`PipelineResult`), `success` and `manifest`.

Each compile stage performs four checks.

1. Compare pinned files and the declaration with the bytes on disk, and
   compare the planned and current resource sets. Diagnostics name changed
   or missing files and changes to a resource set.
2. Render from verified copies in the original relative layout. A backend
   exception produces `compile.backend_failed` for the target.
3. Recheck the live file pins and resource sets. Require the primary artifact
   and any promised citation map at their planned paths.
4. Record the target, backend, format, resolved config, pins, snapshot digest,
   capabilities and limitations in `StageResult.provenance["compile"]`.

Every compile stage of one build records the same snapshot digest, and the
published `manifest.json` carries those records.  Every capability that is
not `supported` becomes a warning (`markdown-docx` reports `images` as
`degraded` when `skip_images` is set).

Publication is the runner's: on success the output directory is replaced
atomically and the previous one kept as `<output_dir>.previous`; when a stage,
gate or validator fails, the previous publication is left byte-identical and
the failed build is kept as `.docforge-failed-<run-id>` beside it.

`load_spec(workspace, path=None)` reads the given spec file, or the single
`docforge.pipeline.json`, `docforge.pipeline.yaml` or `docforge.pipeline.yml`
in the workspace root (none or more than one is an error). YAML needs PyYAML.
Use `load_spec` for a file-backed build so an edit or removal between planning
and execution fails with `compile.spec_changed`. For declarations created in
Python, planning copies the nested declaration and binds it to the snapshot.
Subsequent edits to the caller's mapping apply to a new plan. If the generated
pipeline declaration has been edited, `run_plan` raises `PlanningError` before
execution.

## Citation handoff

For template-backed Markdown (`markdown-docx` with `template` set) a build
writes `<target>.citations.json` (schema `docforge.compile.citations.v1`: the
`citation_map`, used citations, reference keys, numbering policy, scope and
prefix of the assembly, without paths) as artifact `<target>.citations`.  A
dependent target consumes that artifact as `--citation-base`. In the
supplement, Markdown citation commands reuse the main number for each shared
key. New keys receive S1, S2 and subsequent labels. The supplement's
automatic bibliography lists only its local entries. With no new entries it omits the reference section entirely. Pass --bibliography-scope all only to repeat the main entries. When a target depends on several such targets,
`citations_from` must name one.  Setting the `citation_base` option and
inheriting from a dependency at the same time is refused.  `tex-docx` does
not hand off citations: the TeX converter numbers citations within one
render, and `si` is rendered against `main` through `TexDocxConfig.target`.
Scientific HTML writes `<target>.citations` only when that target has no
DOCX citation producer in the same request. When both formats are requested,
DOCX remains the producer and HTML consumes that map. The HTML
then lists the same references as the DOCX, from `scientific-html.bibliography`
when it is set and otherwise from the bibliography of the DOCX build. Set
`scientific-html.metadata` to show the title and byline in HTML. A target cannot inherit
that map from a dependency that writes it in a different output format. The
planner rejects both an explicit `citations_from` and an inferred dependency
in that case, instead of numbering the target on its own. Request the same
outputs for both targets.

## Command line

```
docforge compile [TARGET ...] [--spec PATH] [--workspace DIR] [--output-dir DIR]
                 [--profile NAME] [--format FMT ...] [--set KEY=VALUE ...]
                 [--strict] [--no-publish] [--plan] [--run-id ID]
```

`--format` and `--set` are repeatable.  A `--set` value is parsed as JSON when
it parses (`--set line_numbers=on` is text, `--set native_toc=true` a boolean,
`--set title='"42"'` the text `42`), otherwise kept as text.  `--plan` prints
the plan JSON and builds nothing.  A build prints a JSON summary on standard
output; renderer progress lines go to standard error.  Exit status: 0 on
success, 1 when the build fails (the runner's report with its diagnostics is
printed to standard error), 2 for a usage or planning error.

The command and Python service register `docforge.compile`, the
`copy-artifact` stage, and `artifact-presence` as a gate and validator.
Supply additional registrations through `compile_targets(..., registry=...)`
in Python.

### Adopting compile

Add a rendition to the `documents` list of an existing pipeline spec and move
reusable renderer options into `policy.compile`. Run
`docforge compile --workspace DIR --plan` to inspect the resolved options and
pins. The build runs the existing pipeline stages and gates alongside the
requested documents. For a build that installs registrations through
`docforge pipeline --plugin`, pass the resulting registry to the Python service.

For an existing `md2docx` or `tex2docx` command, put its document inputs under
`source` and its reusable renderer options under a compile profile. The legacy
commands remain available for direct conversions. Compile records outputs in
`manifest.json` and `checksums.sha256`. Template-backed Markdown publishes a
portable citation map and creates the renderer's full assembly sidecars in
scratch space during the build.

## Adding a backend

A sketch, where `IndexConfig` (a frozen dataclass) and `build_index` are the
new backend's own:

```python
from docforge.compile import Backend, register_backend

register_backend(Backend(
    name="markdown-index", source_formats=("markdown",), output_format="index",
    config_schema=IndexConfig, build=build_index,
    limitations=("no fidelity measurement",),
))
```

A duplicate name, or a second backend for a (source, output) pair that
already has one, is refused.  `config_schema` must be a frozen dataclass whose
annotations `resolve_config` can check; type path options as `Path` /
`Path | None`.  Every set path option is pinned as an input unless the schema
defines `input_files()`.  `build` receives a `BuildContext` (target, source,
resolved config, the verified input tree, output path inside the staging directory,
snapshot) and returns a `BackendResult` with the artifacts (including
`context.output_artifact(media_type)`), diagnostics and a `CapabilityReport`.
List additional workspace files used by a custom backend in `source.resources`
or as path-typed input options. Extra output files use the role
`context.auxiliary_role`.

## Limitations

- The built-in adapters pin local Markdown images and TeX includes, graphics
  and listings recognized by their source grammars. Markdown examples in
  fenced code blocks are literal text. References in document text must be
  relative to the source and remain within the workspace. Use
  `source.resources` for any additional files.
- The DOCX backends wrap the legacy renderers, which do not measure fidelity
  losses; none are reported, and that is stated in each build's
  `limitations`.  The only capability statement beyond `render.docx` is the
  `skip_images` loss.
- Renderers read verified input copies. Custom backend code runs in the same
  process with the caller's file access.
- Identical snapshots and configs mean identical inputs, not byte-identical
  outputs across renderer or library versions.
- Scientific HTML is a continuous projection. Native PDF pagination depends
  on the installed engine recorded in the scientific build manifest.
