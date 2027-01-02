# Change sets, sessions, review threads and agent tools

`docforge.changes` lets people and agents propose edits to workspace sources
without touching them. A source changes only when someone accepts a proposal.
All state is local, in `.docforge/changes/` below the workspace. It contains
full proposed text, comments and reviewed documents, so keep it private and
out of public version control.

## Example

```python
from pathlib import Path

from docforge.changes import Anchor, ChangeConflict, ChangeStore, ReviewStore, SessionStore, SourceEdit
from docforge.contracts import digest_file

Path("paper.md").write_bytes(b"The sample was cold.\n")
base = digest_file("paper.md")

sessions = SessionStore(".")
sessions.open("main")
sessions.open("rewrite", title="Rewrite the methods")      # creates, or resumes
note = sessions.add_note("rewrite", "The lab was heated.", author="ann")
sessions.accept_note("rewrite", note.id, actor="lead")      # now project context

thread = ReviewStore(".").open("paper.md", base, Anchor("block", "methods.p1", "cold"), author="ann", text="Warm?")

store = ChangeStore(".")
edit = SourceEdit(path="paper.md", base_digest=base, text="The sample was warm.\n")
first = store.propose(edits=[edit], author="ann", session="rewrite")
second = store.propose(edits=[edit], author="bob")
assert store.check(first.id) == ()
store.accept(first.id, actor="lead")

try:
    store.accept(second.id, actor="lead")
except ChangeConflict as error:
    print([item.code for item in error.conflicts])          # ['base_moved']
print(ReviewStore(".").read(thread.id).state)               # unresolved: "cold" is gone
```

The same operations are in the CLI:

```shell
docforge changes propose --edit paper.md=draft.md --author ann
docforge changes list
docforge changes check cs-0123456789abcdef
docforge changes accept cs-0123456789abcdef --actor lead
docforge changes reject cs-0123456789abcdef --actor lead --reason "Out of scope"
docforge changes recover
docforge changes session open rewrite
docforge changes note "The lab was heated." --session rewrite --author ann
docforge changes note --session rewrite --accept nt-0123456789abcdef --actor lead
docforge changes context
docforge changes thread list
docforge changes tools
```

`--workspace DIR` goes before the action. The exit code is 1 when the state of
the workspace refuses the request, such as a conflict, and 2 for usage errors.

## Change sets

A `SourceEdit` holds the complete new text and the digest of the bytes it was
made from. `base_digest=None` creates a file; `text=None` deletes one. Text is
written as UTF-8 exactly as given, including its line endings.

`check` returns a `Conflict` for every edit that cannot be applied:

| Code | Meaning |
| --- | --- |
| `base_moved` | The file's bytes differ from the base. |
| `deleted` | The file no longer exists. |
| `created` | A file to be created exists already. |
| `path_escape` | The path now leads through a link or out of the workspace. |
| `not_a_file`, `not_a_directory`, `unreadable` | The path cannot hold the file. |

`accept` refuses the whole change set when there is any conflict. There is no
automatic merge. A path that is absolute, contains `..`, or points into
`.docforge` or `.git` is refused when it is proposed. Stored records carry
their own digest, and one that was edited or truncated is refused.

Acceptance holds an operating-system lock, copies the previous files, writes a
journal and only then replaces sources one after another. An ordinary failure
restores every file. If the process dies, `recover()` (also run by the next
`accept`) reports one of:

- `rolled_back`: every source is as it was; the proposal can be accepted again.
- `completed`: the acceptance had finished.
- `discarded`: it stopped before touching a source.
- `blocked`: a source was edited after the interruption. Nothing is touched,
  and no other proposal is accepted until this is settled. The previous files are in
  `.docforge/changes/journal/<id>/old-<n>`. Put each listed source back to its
  old or its proposed content, then run `recover` again.

## Sessions and accepted context

There is one `main` session and any number of named task sessions. Opening an
existing session resumes it. Its notes are provisional. `accept_note` copies
one note into the accepted project context and records its author, its session
and who accepted it. `context()` returns accepted entries only. `retract`
withdraws an entry and keeps the reason on record.

## Review threads

A thread is anchored to a path, the digest of the source that was read, and a
block id or an occurrence id. Its state is:

- `open`: the source still has that digest.
- `outdated`: the source changed.
- `unresolved`: the source is gone, or no longer contains the quoted text.
- `resolved`: someone resolved it. `anchor_state` still says whether the
  source moved on.

A thread keeps its original anchor in every state. Only `reanchor`, called
with an actor and the current digest, moves it, and the old anchor stays in
`history`.

## Agent tools

`tool_descriptors()` returns name, description and JSON Schema for each tool;
`dispatch(root, name, arguments, actor=..., session=..., permissions=...)` runs
one call and returns `{"ok": true, "result": ...}` or
`{"ok": false, "error": {"code": ..., "message": ...}}`. No AI framework is
needed. The calling program sets the actor, session and permissions. They are
not tool arguments, so a model cannot choose them.

The default permissions are `read`, `comment` and `propose`.
`docforge_accept` is offered and accepted only when the caller grants
`accept`. Agent tools read and propose only `.md`, `.markdown`, `.tex` and
`.bib` files that are not hidden and are not registered in
`docforge.data.json`. They show the notes of the caller's own session, not
those of other sessions.

## Importing a Word review

```shell
docforge changes baseline sent.docx paper.tex --actor lead
# ... the reviewer edits sent.docx and returns reviewed.docx ...
docforge changes import-docx reviewed.docx --baseline sent.docx --author reviewer
```

`baseline` records the DOCX that was sent and the source version behind it.
`import-docx` turns supported text edits, tracked or not, into a normal
proposal. It reuses the paragraph mapping of
[`tex-review-export`](tex-review-roundtrip.md), with the same narrow rules, for
TeX and for Markdown sources. It refuses with a code:

| Code | Meaning |
| --- | --- |
| `review.baseline_unknown` | No baseline with that digest was recorded here. |
| `review.baseline_altered` | The stored baseline file is missing or was changed. |
| `review.detached` | The source changed or disappeared after the baseline was recorded. |
| `review.unsupported` | The review contains an edit that cannot be mapped exactly, such as an inserted paragraph, a format change, or an edit to a bound value or citation. |
| `review.no_changes` | The accepted text equals the baseline. |
| `review.invalid` | The file is not a readable DOCX. |

## Limitations

- Actors and authors are names the caller supplies. There is no login, and
  anyone who can write to the workspace can bypass the store. Record digests
  catch damage and careless edits, not a deliberate forger.
- Permissions apply to `dispatch`. Python and CLI callers have full access, and
  `tools --call` trusts the `--allow` it is given.
- The data registry is read from its default name. Agent tools do not know
  about a registry kept elsewhere.
- Another program that ignores the lock can write a source in the short time
  between the last digest check and the replacement. Readers can see a mix of
  old and new files while several sources are replaced. Recovery covers a dead
  process; a power failure also depends on the file system.
- Edits replace whole UTF-8 files. Binary files are not supported.
- Anchor ids are checked for form only. The store does not check that the
  block or occurrence exists in the document.
- The recorded link between a DOCX and its source is the recorder's statement;
  it is not taken from a build receipt.
- Word comments are not turned into threads. Their number is reported as
  `comments_not_imported`.
- A review is refused when any changed paragraph is unsupported; there is no
  partial import. Word may rewrite styles or other package parts when it
  saves, and such a file is refused as `review.unsupported`.
- There is no automatic merge, shared server or real-time collaboration.
