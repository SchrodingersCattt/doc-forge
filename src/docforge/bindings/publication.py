"""Publish resolved source and occurrence usage after verification."""

from __future__ import annotations

import json
from contextlib import ExitStack
from pathlib import Path

from ..contracts import digest_bytes, digest_hex
from ..data import UsageRecord, UsageSet
from ..publish import VerificationError, publish_files, staged_output
from .service import BindingResult


def write_binding_outputs(
    result: BindingResult, *, source: Path | str, output: Path | str | None = None,
    usage: Path | str | None = None, force: bool = False,
) -> None:
    """Publish selected destinations as one replacement group after staged verification."""

    if not result.ok:
        raise VerificationError("the binding result has errors")
    source = Path(source)
    if digest_bytes(source.read_bytes()) != result.source_revision:
        raise VerificationError("the source changed since the bindings were resolved")
    destinations: list[tuple[Path, bytes]] = []
    if output is not None:
        target = Path(output)
        if target.suffix.casefold() != source.suffix.casefold():
            raise ValueError("resolved output must use the author's source format")
        payload = result.resolved_source.encode("utf-8")
        checksum = target.with_name(target.name + ".sha256")
        destinations.extend((
            (target, payload), (checksum, f"{digest_hex(digest_bytes(payload))}  {target.name}\n".encode("utf-8")),
        ))
    if usage is not None:
        records = UsageSet(tuple(UsageRecord.from_dict(record) for record in result.usage))
        payload = (json.dumps(records.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        destinations.append((Path(usage), payload))
    absolute = [path.resolve() for path, _ in destinations]
    if source.resolve() in absolute:
        raise ValueError("binding outputs must use paths other than the authoring source")
    if len(set(absolute)) != len(absolute):
        raise ValueError("binding output and usage destinations must be distinct")
    if not destinations:
        return
    with ExitStack() as cleanup:
        staged = []
        for destination, payload in destinations:
            path = cleanup.enter_context(staged_output(destination))
            path.write_bytes(payload)
            actual = path.read_bytes()
            if actual != payload:
                raise VerificationError(f"{destination.name} did not read back as written")
            if usage is not None and destination == Path(usage):
                UsageSet.from_dict(json.loads(actual))
            staged.append((path, destination))
        if digest_bytes(source.read_bytes()) != result.source_revision:
            raise VerificationError("the source changed before publication")
        publish_files(staged, overwrite=force)
