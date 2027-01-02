# Observing local analysis files

Use a dedicated single-threaded Python process with trusted, stable files.

```python
from pathlib import Path
from docforge.provenance.capture import capture_files

with capture_files(Path.cwd(), Path(__file__)) as receipt:
    Path("result.txt").write_bytes(Path("sample.txt").read_bytes())
print(receipt)
```

The receipt contains the supplied script basename and SHA-256, relative input
paths at first read or append and final output hashes. A successful open
indicates access mode, not whether bytes were consumed or how a row was used.
Close handles before leaving. An exception aborts the receipt. Inputs that
change outside observed writes fail verification. Hashing reads whole files.

The scope temporarily wraps builtins.open and io.open, including pathlib.
Only the calling thread is recorded. No concurrent scopes, custom openers,
cached aliases, subprocesses, native I/O, descriptors or files outside the
resolved root are covered. Use regular files with no concurrent mutation.
This is neither a security boundary nor proof of complete dependency capture.
Review names before sharing. Record selectors and calculation semantics separately.
