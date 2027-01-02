# HTML projection and the `docforge.html.v1` contract

`docforge.html` renders a `SemanticDocument` (read from Markdown or LaTeX) as
one static HTML page that opens from the file system with no server, no
network request and no build step. The page is a generated projection of the
canonical source. It is not a manuscript: edit the source and render again.

The contract `docforge.html.v1` fixes the semantic and interaction surface of
that page: element ids, classes, attributes and the embedded metadata that
other tools and the inspector rely on. It does not fix a visual theme, a
layout or a frontend framework.

## Python API

```python
from docforge.contracts import digest_bytes
from docforge.html import check_html_contract, render_document, write_html
from docforge.semantic import BlockNode, InlineNode, SemanticDocument, text_node

version = digest_bytes(b"synthetic result payload")
ref = f"data:result.metric@{version}#/value"
document = SemanticDocument(blocks=(
    BlockNode("p1", "paragraph", inlines=(
        text_node("The measured value is "),
        InlineNode("span", text="12.6", attrs=(("df-ref", ref), ("df-occurrence", "occurrence:main/p1/d1"))),
        text_node(" kJ/mol."),
    )),
))
inspection = {
    "snapshot": version,
    "resources": {ref: {"value": 12.6, "unit": "kJ/mol", "state": "current", "upstream": ["data:raw.table"]}},
}
result = render_document(document, document_id="main", inspection=inspection)
assert result.ok
assert [handle.state for handle in result.handles] == ["current"]

written = write_html(result, "site/main.html")          # also writes site/main.sha256
assert written.report.ok and written.digest == result.digest
assert check_html_contract("site/main.html").ok
```

- `render_document(document, *, document_id, inspection=None, fragments=None,
  title=None, theme=None, asset_root=None, source_revision=None) -> HtmlResult`
  builds the page in memory. Provide `asset_root` to embed its local raster
  images, or place relative image files beside the output before writing.
  `source_revision` accepts a `sha256:<hex>` source digest.
  Problems in the content (an unusable reference, an unsafe link, a refused
  fragment, a block kind with no HTML form) are diagnostics in the result,
  never exceptions. A caller mistake raises `ValueError`: an invalid
  `document_id`, an inconsistent tree, `inspection` metadata that is
  refused (see [Metadata](#metadata)), or `theme` CSS that could end its
  `style` element or load something (`@import`, `image-set(`, `src(`, a
  `url()` that is not `#fragment` or a PNG/JPEG `data:` URL, any CSS
  backslash escape).
- `HtmlResult` has `html`, `diagnostics`, `capabilities` (a
  `docforge.contracts.CapabilityReport`), `handles`, `metadata`,
  `document_id`, and `ok`, `errors`, `digest`, `state_counts()`,
  `to_dict()`.
- `render_resource_page(fragment, *, ref, inspection=None, title=None,
  theme=None)` wraps one pre-rendered SVG/XHTML fragment (a standalone
  figure) in the same page shell, inspector and metadata element.
- `render_source(path, *, document_id=None, inspection=None, title=None)`
  reads a Markdown or LaTeX file with `docforge.api.read` and renders it. The
  reader's diagnostics are kept in front of the render's, so a reader error
  (for example a missing image) makes the result not `ok`. Without
  `document_id` the id is the file stem in lower case with other characters
  replaced by `-` (`document_id_from_name`). The page records the source
  reader's digest and embeds local PNG, JPEG and GIF images from the source
  directory. If the reader supplied an image digest, docforge verifies
  the image bytes against it before embedding. Every supplied raster frame
  must decode successfully.
- `write_html(result, output, *, force=False) -> HtmlWriteResult` publishes
  the page and a `.sha256` sidecar (`page.html` gives `page.sha256`, one
  line `<hex>  page.html`). It refuses (`VerificationError`) a result with
  error diagnostics, then writes the bytes to a staging file beside the
  destination, reads them back, compares their digest with the rendered
  text and runs `check_html_contract` on them. Only then are the page and
  the sidecar moved into place with `docforge.publish.publish_files`. A
  refusal or failed check leaves an existing page and sidecar untouched and
  removes the staging files. An existing destination needs `force=True`.
- `check_html_contract(path_or_text) -> ValidationReport` checks a page (a
  path, HTML text starting with `<`, or bytes) against the rules in
  [What the check enforces](#what-the-check-enforces). It is usable as a
  pipeline gate. A file check also resolves relative image URLs beside the
  page and rejects missing files or paths that leave that directory.
  A check of HTML text or bytes has no directory context.

The example below shows a hostile fragment and a hostile link being
neutralized, with the removals reported:

```python
from docforge.html import render_document
from docforge.semantic import BlockNode, InlineNode, SemanticDocument

svg = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10" onload="alert(1)">'
    '<script>alert(1)</script>'
    '<g id="a" class="df-panel" data-df-ref="figure:curve/a">'
    '<circle class="df-mark" data-df-ref="data:points#/rows/0" cx="5" cy="5" r="2" fill="url(http://example.org/x)"/>'
    '</g></svg>'
)
document = SemanticDocument(blocks=(
    BlockNode("f1", "figure", attrs=(("df-ref", "figure:curve"),)),
    BlockNode("p1", "paragraph", inlines=(InlineNode("link", text="click", attrs=(("href", "javascript:alert(1)"),)),)),
))
result = render_document(document, document_id="main", fragments={"figure:curve": svg})
codes = {item.code for item in result.diagnostics}
assert {"html.fragment_removed", "html.unsafe_url", "html.handle_without_metadata"} <= codes
assert "<script>alert" not in result.html and "javascript:" not in result.html
assert sorted(handle.state for handle in result.handles) == ["unknown", "unknown", "unknown"]
```

## CLI

```text
docforge html SOURCE -o OUTPUT [--document-id ID] [--title TITLE] [--force]
docforge html --check PAGE
```

The first form projects a Markdown or LaTeX source (no data binding is done;
handles appear only where the semantic tree already carries `df-ref`) and
writes `OUTPUT` plus its `.sha256` sidecar. Diagnostics go to stderr. The
second form checks an existing page and writes nothing. Exit codes: `0` ok;
`1` the render was refused (an error diagnostic, from the reader or the
renderer) or the check failed; `2` usage or input error (missing source,
existing output without `--force`, invalid document id, output not ending in
`.html`/`.htm`).

## What `docforge.html.v1` fixes

The version string is `docforge.contracts.HTML_SCHEMA`. The handle names
come from `docforge.contracts.dom`.

### Element ids

| id | element | meaning |
| --- | --- | --- |
| `df-metadata` | `<script type="application/json">`, exactly one | the inspection metadata |
| `df-document` | `<article>` with `data-df-document` | the document (document pages) |
| `df-resource` | `<figure>` handle | the resource (resource pages) |
| `df-b-<encoded block id>` | the element of one block | block anchor |
| `df-l-<encoded label>` | an empty `<span>` | a source label (`\label{...}`) |
| `<container id>:<fragment id>` | elements inside an embedded fragment | fragment ids, prefixed |

A page has exactly one of `df-document` and `df-resource`. Encoding of block
ids and labels: ASCII letters, digits, `_` and `-` are kept; every other
character becomes `.<lowercase hex code point>.` (`p:1` gives `df-b-p.3a.1`).
The encoding is one-to-one, so distinct block ids give distinct DOM ids; a
repeated id is an error diagnostic and is not written twice. Block ids from
the Markdown and LaTeX readers are positional (`b1`, `b2`, ...): stable for a
given source, but they change when blocks are inserted before them.

### Attributes

| attribute | where | value |
| --- | --- | --- |
| `data-df-ref` | every inspection handle | `ResourceRef` text |
| `data-df-occurrence` | a handle that names its occurrence | `OccurrenceId` text, unique in the page, of this document |
| `data-df-state` | every handle | `current`, `stale`, `unknown` or `unavailable` |
| `data-df-document` | `#df-document` | the document id |
| `data-df-source` | blocks with a known source filename or anchor | source basename, with `#anchor` when present, or an anchor alone |
| `data-df-kind` | `.df-unrepresented` | the semantic kind that had no HTML form |

Every handle has `tabindex="0"`. An inline handle (and a table-cell or
fragment handle) also has `role="button"` and an `aria-label` that includes
the state in words.

In a scientific TeX document expanded from includes, a binding occurrence
whose complete declaration comes from a single authored range records the
`source` basename, `source_file_revision` SHA-256 digest, and one-based `line`
in its metadata. Its `source_revision` still identifies the document and all
included files. Bindings assembled from more than one range omit the authored
locator. Blocks retain their IDs and any source anchors. A block without a
known authored filename omits that part of `data-df-source`.

### Classes

- Handle classes, exactly one per handle: `df-data`, `df-figure`,
  `df-claim`, `df-relation` (by reference kind), `df-panel` (a `figure:`
  reference with a part), `df-mark` (a `data:` reference drawn by a mark).
- `df-unrepresented`: a block or inline the projection cannot represent; its
  plain text is inside, and a loss diagnostic is reported.
- `df-math` (with `role="math"` and the TeX source in `aria-label`): math
  shown as TeX text.

### Semantic-tree attributes read by the renderer

Other packages mark bound content in the `SemanticDocument` with node
attributes `df-ref`, `df-occurrence` and `df-state` (exported as
`docforge.html.NODE_ATTR_REF`, `NODE_ATTR_OCCURRENCE`, `NODE_ATTR_STATE`),
on inline `span` nodes or on blocks (paragraphs, list items, table cells,
captions, figures, reference entries). A malformed `df-ref`,
`df-occurrence` or `df-state` is an error diagnostic and the attribute is
not written.

### Metadata

The `df-metadata` element holds one JSON object:

| key | value |
| --- | --- |
| `schema` | `docforge.html.v1` (written by the renderer) |
| `document` / `resource` | the document id, or the reference of a resource page (written by the renderer) |
| `snapshot` | a caller's build snapshot as a `sha256:<hex>` digest, or `null` |
| `source_revision` | the reader's source digest as `sha256:<hex>`, when supplied on a document page |
| `resources` | object keyed by `ResourceRef` text |
| `occurrences` | object keyed by `OccurrenceId` text |
| `relations` | object keyed by `relation:` references |
| `build` | free-form object |

Entries in `resources`, `occurrences` and `relations` are objects. Their
`state`, when present, is one of the four states; `upstream`, when present,
is a list of reference texts. In a resource or relation entry with a pinned
key, an explicit `version` must equal the digest in that key. Other entry
keys are carried unchanged. The
inspector shows them, with readable labels for `value`, `display`, `unit`,
`uncertainty`, `version`, `operation`, `parameters`, `evidence`, `scope`,
`assumptions`, `evidence_refs`, `limitations`, `record` (the plot-data
record of a mark), `statement`, `type`, `source` and `target`. Those labels
are an inspector convention, not part of the contract.

`build_metadata` refuses (`ValueError`, naming the key or JSON path):
non-JSON values (NaN, non-string keys), the reserved keys `schema`,
`document`, `resource`, `source_revision`, sections that are not objects, keys that do not parse
as the section's reference type, an invalid `state`, a `snapshot` that is not
a digest, and any string, value or key, that is or contains a machine path
(`is_path_text`: starts like an absolute path, is a `file:` URL, or contains
a drive path, UNC share, `~/` path, `file:/` URL, or a POSIX path under a
common root such as `/home/`, `/Users/` or `/tmp/`). A POSIX path under any
other root inside a sentence is not recognized, and a selector stored on its
own (`/rows/3`) is refused because it starts like an absolute path: keep
selectors inside reference text. Integer JSON values must be within
±9,007,199,254,740,991. Keep larger integers and measurements that need
more decimal precision as exact decimal strings, including values in nested
plot-data records.

The text of the element is written with `<`, `>`, `&` and every non-ASCII
character (U+2028 and U+2029 included) as `\uXXXX` escapes, so no value can
end the element or be read as markup.

### State rules

A handle's state comes from the tree's `df-state` and the `state` of its
metadata entries (the occurrence entry and the `resources`/`relations` entry
for the exact reference text or for the same reference without its
selector; an entry for another version or for the unpinned reference does
not count):

- no `resources`/`relations` entry: `unknown`, warning
  `html.handle_without_metadata` (what the tree claims is not enough);
- nothing states a state: `unknown`, warning `html.state_unstated`;
- all statements agree: that state;
- they disagree: the first non-current state in tree, occurrence,
  exact-reference and whole-resource order, with warning `html.state_conflict`.

The inspector uses the same exact-reference and whole-resource states
when opening an upstream link. It applies an occurrence's state when the
reader selects that occurrence. “Used in this page” lists other handles
for the same full reference, including its version and selector.

`current` is therefore shown only when a metadata entry exists and nothing
contradicts it. States are shown as text (CSS markers and the inspector), not
by colour alone.

### What the check enforces

`check_html_contract` reports each violation as an error with one of these
codes:

- `html.contract.encoding`, `html.contract.doctype`: UTF-8,
  `<!DOCTYPE html>` first.
- `html.contract.metadata`: exactly one `#df-metadata`, a
  `<script type="application/json">` holding a JSON object with the schema
  above. The check requires the snapshot and mapping sections, rejects
  duplicate keys and non-finite numbers, and validates the reference
  keys and entry fields before the inspector can use them.
- `html.contract.root`: exactly one `#df-document` (an `article` whose
  `data-df-document` is the metadata `document`) or `#df-resource` (whose
  `data-df-ref` is the metadata `resource`).
- `html.contract.duplicate_id`: ids are unique.
- `html.contract.handle`: every `data-df-ref` parses; exactly one handle
  class that fits the reference; `data-df-occurrence` parses, is unique and
  belongs to the document; `data-df-state` is present and valid; no handle
  attribute or class without `data-df-ref`.
- `html.contract.unverified_state`: a handle's displayed state must agree
  with the state rules above. A handle without a resource entry shows
  `unknown`.
- `html.contract.figure_fragment_mismatch`: whole-figure, panel and series
  references inside a pinned figure must identify that version of the
  enclosing figure or its selected part.
- `html.contract.inspector`: the trusted executable inspector is present
  once, after the metadata and the panel controls it needs at startup.
- `html.contract.image`: raster data URLs decode with the declared image
  type. For file checks and publication, a relative image must resolve
  inside the page directory. Local PNG, JPEG and GIF files must decode and
  match their filename extension.
- `html.contract.active_content`: no `script src`, no script type other than
  JSON or classic, no event-handler or `style` attribute, no `iframe`,
  `object`, `embed`, `link`, `base`, `form`, `foreignObject`, animation or
  media element, no `meta http-equiv` other than the policy.
- `html.contract.url`: links are `http`, `https`, `mailto`, `#fragment` or
  relative; everything that loads is a fragment, a relative path inside the
  page's directory, or a supported raster `data:` URL; no network reference; no
  `style` element text that could load something (the theme rule above).
- `html.contract.absolute_path`: no machine path in a URL attribute, a
  `data-*`, `aria-*` or `title` attribute, or the metadata.
- `html.contract.csp`: one `Content-Security-Policy` meta element with
  `default-src 'none'`, no `'unsafe-inline'`, `'unsafe-eval'`,
  `'unsafe-hashes'` or `'strict-dynamic'`, no host source (only `'self'`
  and `data:` in `img-src`), and a `sha256` hash listed for the exact text
  of every `style` and classic `script` element.

Document text and image alt text can include paths written by the author.

## Sanitization

One serializer (`docforge.html.markup`) writes every page. It escapes all
text and attribute values, refuses unsafe tag and attribute names, and
refuses `script`/`style` text containing `</script`, `</style` or `<!--`.

- Links: `http`/`https` with a host, `mailto`, `#fragment` and relative
  links are written; anything else (`javascript:` also when split by tabs or
  newlines, `data:`, `file:`, `vbscript:`, rooted `/` and network `//`
  paths, backslashes) keeps its text in a `span.df-unsafe-link` and gives
  warning `html.unsafe_url`. External links get `rel="noopener noreferrer"`.
- Images: `render_source` embeds PNG, JPEG and GIF bytes using the source's
  directory as the asset root. With no asset root, `render_document` writes
  percent-encoded URLs relative to the page. Absolute, `..` and scheme
  paths give `html.image_path_rejected`. When embedding, missing files,
  unsupported or undecodable raster data and digest mismatches give
  `html.image_unavailable` and block publication.
- Fragments (`fragments=` and `render_resource_page`): parsed with lxml as
  XML without DTD loading, network or entity expansion; a fragment that
  declares entities, is not well-formed, or whose root is not `svg` or an
  allowed HTML container is refused (`html.fragment_rejected`, error).
  An allowlist keeps SVG shapes, text, gradients, clips, masks, markers and
  `use`, simple HTML containers and tables, geometry and paint attributes,
  ARIA, `data-*` and the handle attributes. Removed and reported
  (`html.fragment_removed`, warning when the content could run code or load
  something): `script`, `style`, `foreignObject`, `a`, animation and every
  other element outside the list, event handlers, `href`/`xlink:href` other
  than `#id` (or a PNG/JPEG `data:` URL on `image`), paint values with a
  non-local `url()` or `@import`/unknown functions, `style` attributes on
  HTML elements, comments and processing instructions. An SVG `style`
  attribute is rewritten as presentation attributes; other properties are
  dropped. Ids get the container prefix, local `#id` references follow.
  Fragment classes that start with `df-` are dropped unless they are handle
  classes. Metadata attributes that contain a machine path are removed and
  reported.
- A pinned figure uses the fragment keyed by its full reference or that
  reference with only the selector removed. The exact versioned key binds
  a fragment without figure handles. A whole-figure, panel or series
  reference in an embedded or standalone fragment must use the same figure
  id and version. A selected part can contain references to itself and
  its descendants. Missing or
  conflicting fragment identity gives `html.figure_fragment_missing` or
  `html.figure_fragment_mismatch` and blocks publication. Unpinned figures
  can also use a fragment keyed by the block's resource id.
- Raw HTML in a Markdown source is text: the reader keeps it as text, and
  `opaque` nodes are shown as text in `.df-unrepresented`.
- The inspector script uses `createElement` and `textContent` only: no
  `innerHTML`, `eval`, network request, cookie or storage.

The page's policy is
`default-src 'none'; script-src 'sha256-…'; style-src 'sha256-…'; img-src 'self' data:; base-uri 'none'; form-action 'none'`,
with the hashes computed from the inlined style sheet and inspector script
at render time, so `'unsafe-inline'` is not needed and any other inline
script or style is refused by the browser.

## Capabilities

`html_capabilities()` returns the backend's `CapabilityReport`; the
capabilities a page actually exercised are added to its diagnostics:

| capability | status |
| --- | --- |
| `document.structure` | supported |
| `inspection.handles` | supported (the panel needs JavaScript; text, state markers and metadata do not) |
| `pagination` | unsupported: one continuous page |
| `math.typesetting` | degraded: KaTeX 0.16.25 writes MathML at build time when `node` is available. The scientific toolchain records the Node version and the vendored KaTeX and bridge digests. TeX KaTeX cannot parse, and every formula when Node is absent, stays visible as source with `html.math_renderer_missing` or `html.math_unsupported`. The page loads no math script. A formula span is an inspection handle only when one visible scalar in that MathML is the formatted value. A fraction, script, root, or phantom is not concatenated into a number |
| `crossref.numbering` | unsupported: a cross-reference links to its label and shows the key |
| `citation.formatting` | degraded without a citation map: keys, linked to a reference entry with the same key. A prepared map renders linked numbers instead |
| `table.headers` | degraded: header cells only where the tree marks `header=true` |
| `media.embedding` | degraded: PNG, JPEG and GIF can be embedded; other formats require a relative link or fragment |
| `style.profile` | unsupported |

## What is not fixed

These may change without a new contract version:

- layout, the theme CSS (`render_document(theme=...)` replaces it; light
  and dark follow `prefers-color-scheme`), and all classes not listed above
  (`df-crossref`, `df-citation`, `df-label`, `df-caption`,
  `df-unsafe-link`, `df-invalid-handle`, `df-missing`, `df-summary`,
  `language-*`, `df-align-*`, `df-role-*`, ...);
- the inspector's implementation, markup, wording and visuals. The checker
  verifies the executable and its startup elements against the implementation
  bundled with the same release;
- the summary paragraph, footer text, `title`/`aria-label` wording,
  attribute order and white space;
- which tag a block uses beyond the semantic choices above.

## Evidence-first inspection

Selecting a handle opens its readable label, displayed value or plot record,
freshness, and a linked tree of available upstream evidence. The initial
tree is bounded; open the folded continuation for more siblings or select a node
to inspect more. Digest-bearing technical values are available in details, not the
default summary. Unknown or unavailable links
are shown as such, without naming omitted nodes. A saved figure may advertise
the pinned references of its own direct panels in `panels` (containment, not
scientific provenance). Select a panel, series or mark to inspect its data.
A reference, exact pinned version, selector, occurrence and receipt fields
remain available in the collapsed **Verification details** section.
References and DOM contracts are unchanged; this is a new default presentation.

An authorized data record may also include a `producer` with `title`,
`stage`, `summary`, and `code` (file basenames). The inspector shows this
annotation between the output and its recorded inputs. It does not represent
an independent dependency, and old receipts or targets without the separate
grant render without it.

## Limitations

- An inspection record may include `gaps`: status objects with only `state`
  and `evidence`, for an upstream node this page is not allowed to name.
  `unknown` means the reference is not in the registry. `unavailable` means
  it is not granted, or the walk stopped before expanding it (`evidence` is
  `truncated`). `upstream` itself remains an array of resource references.
  Receipt `parameters` and `limitations` are not part of the published
  record. When the walk stops at its node or depth limit, the metadata
  object sets `lineage_limited` to true and the inspector says the chain
  may be incomplete.
- The automated inspector test exercises direct selection, upstream
  navigation and Escape in a DOM fixture. Relative images depend on
  the browser's handling of `img-src 'self'` under `file:` URLs. Pages
  generated from Markdown or LaTeX use embedded raster image data.
- The checker uses lxml's HTML parser. Raster validation uses Pillow to
  verify the container and decode all frames. Source-based embedding also
  checks any digest supplied by the reader.
- Supported math is local MathML. Unsupported TeX stays visible as source. Cross-references show label keys. Citations without a numbering map show keys.
- Path detection in metadata is a pattern match (see above), not a proof
  that no private path is present. Document text is not searched.
- No data is bound here: the binding, figure and argument packages supply
  the tree attributes and the metadata.

See [offline review bundles](workbench.md) for the multi-file reader and reusable inspector.
