# Protected execution, releases and access

`docforge.protected` adds optional protection around the compiler. An ordinary
build uses none of it. It has four independent parts: external execution,
release authorization, users and permissions, and filtered export.

## Trust model

docforge is a Python library. It cannot protect files from someone who can
already write them, and it cannot stop a person from running another program.
Each part works only when the operator keeps certain files out of reach:

| Part | What must be out of the author's reach | What the check then shows |
| --- | --- | --- |
| Execution | The host kernel and the isolation tool | The probe's read, write, connection and signal attempts were blocked just before the run |
| Release | The policy digest the operator passes, the approvers' private keys and the publication directory | The listed approvers signed this exact build |
| Access | The access root and the server process | The caller holds a live token and a role for the resource |
| Export | The source workspace | Files that are, or name, protected data are left out |

An author who can write the publication directory can replace a release
without docforge. Run the publishing step under an account that authors do not
control, such as a protected CI job.

## Calling it from a service

A local HTTP service makes two calls for each request:

```python
from docforge.protected import AuthenticationError, authenticate, authorize

def allowed(access_root, token, permission, resource):
    try:
        principal = authenticate(access_root, token)
    except AuthenticationError:
        return False
    return bool(authorize(principal, permission, resource))
```

`authenticate(root, token) -> Principal` raises `AuthenticationError` with the
same message for every kind of bad token. `authorize(principal, permission,
resource) -> Decision` re-reads the store, so a revoked token, a disabled user
or a changed role takes effect on the next call. `require(...)` raises
`AuthorizationError` instead of returning a refusal. Create a `Principal` only
with `authenticate`; code inside the server process can build a false one.

Permissions are `read`, `comment`, `propose`, `accept`, `protected-data`,
`execute`, `release` and `policy-admin`. None implies another. A grant pairs a
role with a resource: an exact name such as `workspace:study`, a prefix such as
`data:trial*`, or `*`.

```sh
docforge protected init --access-root /srv/docforge-access --admin boss
export DOCFORGE_TOKEN=...   # the token printed by init; it is shown once
docforge protected user add ann --role reader=workspace:study --access-root /srv/docforge-access
docforge protected check read workspace:study --access-root /srv/docforge-access
docforge protected log-verify --access-root /srv/docforge-access
```

`user roles`, `user rotate` and `user disable` change an existing user. Tokens
are stored as salted scrypt hashes. Tokens are read from `DOCFORGE_TOKEN` or
`--token-file`, never from an argument. Every decision and store change is
appended to `access.log`, where each entry holds the hash of the previous one.
If the log cannot be written, the request is refused.

## External execution

```sh
docforge protected probe
docforge protected exec --id analysis --input points.csv --output summary.json \
    --require filesystem --require network --require processes \
    --receipt receipts/analysis.json -- python3 analysis.py
```

Include the script among the inputs when it is a workspace file. Declared
inputs are copied into a new directory, the command runs there with a fixed
environment, and the declared outputs are published only if it succeeds. A
receipt records the input and output digests, the digest of the command line
and the restrictions that were enforced.

| Executor | Restrictions |
| --- | --- |
| `staged` | None. It separates directories and works on every platform. |
| `bubblewrap` | Needs `bwrap` on Linux. System directories are read-only, other files are absent, there is no network, and host processes are not visible. |
| `unshare` | The same on Linux with the util-linux tools, where the system allows user namespaces. |
| `CIExecutor` | Imports a signed receipt from a CI system. The operator states its restrictions; they are not probed here. |

Before every run the executor must block four attempts: reading an undeclared
file, writing beside it, connecting to a host socket and signalling a host
process. Each attempt must also succeed without the executor, otherwise the
result would show nothing. If a restriction named with `--require` is not
enforced, the status is `unavailable`, the command is not started and the exit
code is 1.

In CI, `write_ci_bundle(receipt, key, run)` signs a receipt.
`import_ci_receipt(ci, workspace, request, bundle, receipt_path=...)` accepts it
only if the signature verifies, the request is the same and the current input
and output files have the recorded digests. The new receipt has evidence
`imported`.

With a `principal` (on the command line, `--access-root`), `execute` needs the `execute` permission, and
`protected-data` for each registered data file among the inputs.

## Release authorization

Signatures use `ssh-keygen -Y` from OpenSSH 8.0 or later. Without it the check
reports `release.unavailable` and nothing is published.

Store the policy outside the workspace:

```json
{
  "schema": "docforge.release.policy.v1",
  "id": "study-release",
  "threshold": 2,
  "authors": ["ann"],
  "approvers": ["lead", "second"],
  "identities": {
    "ann": ["ssh-ed25519 AAAA..."],
    "lead": ["ssh-ed25519 AAAA..."],
    "second": ["ssh-ed25519 AAAA..."]
  },
  "audit_policy": "sha256:...",
  "max_age_seconds": 604800
}
```

`audit_policy` is optional. It pins the digest of the
[audit policy](audit-obligations.md) (`AuditPolicy.digest`): the workspace must
use that policy and its strict evaluation must pass. `max_age_seconds` is
optional and limits the age of signatures. One key listed for two identities is
an error.

```sh
COMMON="--workspace . --policy /srv/policy/release.json --policy-digest sha256:... --store /srv/approvals"
docforge protected release request --identity ann --key ~/.ssh/ann $COMMON
docforge protected release approve --identity lead --key ~/.ssh/lead --request /srv/approvals/request-....json $COMMON
docforge protected release publish $COMMON
```

Each person signs with their own key after planning the build from their own
copy of the workspace. The author's request binds the build snapshot, pipeline
declaration, strictness, output names, files copied by `copy-artifact` stages
and the policy digest. An approval binds the request, snapshot and policy
digest. Changing any of them makes the signatures stale. An author's approval
of their own request does not count, and an approver counts once.

The check runs as a gate of the existing pipeline. A refused release leaves the
published directory unchanged and keeps the usual failure receipt. The manifest
of an accepted release names the author and approvers. From Python,
pass `release_guard=ReleaseGuard(policy_path, policy_digest, store)` to
`docforge.compile.run_plan`.

To refuse publication by the ordinary commands as well, declare the policy in
the pipeline specification:

```json
{"policy": {"protected_release": {"policy_digest": "sha256:..."}}}
```

`docforge compile` then publishes nothing without a guard, while
`--no-publish` drafts still work. An author can remove this line, so it prevents
mistakes. Enforcement comes from the operator's own `release publish` step.

## Export and sharing

```sh
docforge protected export --access-root /srv/docforge-access --workspace . --name study /tmp/study-export
docforge protected share-create --access-root /srv/docforge-access --release dist --name v1 --ttl 86400
docforge protected share-export --access-root /srv/docforge-access --workspace . --release dist /tmp/shared
docforge protected share-revoke --access-root /srv/docforge-access SHARE
```

Registered data is protected. Without `protected-data` on `data:<id>`, an
export leaves out the data file, its receipt, the registry and lock, and every
text or ZIP-based file that names the data id or path. In a workspace export,
files that cannot be searched, such as images and PDFs, are also left out.
`docforge-export.json` lists each omission as `withheld-N` with a reason and no
name. The folders `.git`, `.docforge` and `__pycache__` are never exported and
are not listed. An unreadable registry stops the export.

A release export allows names that the specification lists as
`public_evidence`, and includes images and PDFs because the release process
approved them.

A share token reads one named release with the exact files present when it was
created. It ends when it expires, when it is revoked, when the release changes
or when its creator loses the `release` permission. It never includes protected
data.

## Limitations

- The probe shows that specific attempts were blocked. It does not prove that
  the kernel or the isolation tool has no escape. System directories and the
  Python installation stay readable, and processor and memory use are not
  limited.
- There is no isolating executor for macOS or Windows, and no Docker or Podman
  executor. Use CI there.
- A CI receipt is as trustworthy as the CI system and the secrecy of its key.
- The author of a release is whoever signed the request. docforge does not
  know who edited the files, and it cannot tell that two identities belong to
  one person.
- An approver signs digests. They must review the build themselves.
- Consumer stages other than `copy-artifact` run code that the snapshot does
  not identify, so a plan that has one cannot be authorized.
- Anyone who can write the access root can change users. Hash chaining reveals
  an edited, deleted or reordered log entry, but a writer can rebuild the whole
  chain, and removing the newest entries leaves a valid chain. Record the
  `head` from `log-verify` elsewhere and pass it as `--expected-head`.
- Failed authentication is not logged and there is no rate limit. A network
  service must add both, along with transport encryption.
- Export compares names, not values. A protected number typed into a document
  is exported with that document. A name written in an unusual encoding can be
  missed.
- The listing of withheld files shows how many there are.
