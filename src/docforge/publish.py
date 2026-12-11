"""Verify-then-publish primitives for generated files.

Every generated artifact is built at a staging path beside its destination,
checked there, and only then moved into place with ``os.replace``.  A failed
build or a failed check therefore never leaves a partial or unverified file
at the destination, and an existing destination stays as it was.

``publish_file`` publishes one file.  ``publish_files`` replaces several
files one after another and, if a later replacement fails, makes a
best-effort attempt to restore the previous files.  It is not a multi-file
transaction: a crash or a concurrent reader can observe a mix of previous
and new files.  Verification exceptions are never swallowed.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Sequence


class VerificationError(RuntimeError):
    """A staged file failed its pre-publication check.

    ``report`` is the check's ``ValidationReport`` when it produced one.
    """

    def __init__(self, message: str, *, diagnostics: tuple = (), report: object | None = None) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics
        self.report = report


def staging_path(dest: Path) -> Path:
    """Create an empty, uniquely named file beside *dest* and return it.

    The name keeps the destination suffix so format probes that check the
    extension accept the staged file.
    """

    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix=f".{dest.stem}.", suffix=f".partial{dest.suffix}", dir=dest.parent,
    )
    os.close(descriptor)
    return Path(name)


@contextmanager
def staged_output(dest: Path) -> Iterator[Path]:
    """Yield a staging path beside *dest* and remove it on exit."""

    path = staging_path(dest)
    try:
        yield path
    finally:
        _discard(path)


def verify_zip_package(path: Path) -> None:
    """Require *path* to be a readable ZIP whose members pass their CRC check."""

    try:
        with zipfile.ZipFile(path) as archive:
            corrupt = archive.testzip()
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise VerificationError(f"staged package is not a readable ZIP: {exc}") from exc
    if corrupt is not None:
        raise VerificationError(f"staged package member failed its CRC check: {corrupt}")


def publish_file(
    staged: Path,
    dest: Path,
    *,
    verify: Callable[[Path], object] | None = None,
    overwrite: bool = False,
) -> object:
    """Verify *staged* and atomically move it to *dest*.

    *staged* is consumed: on success it becomes *dest*, on failure it is
    deleted.  A staged file on another filesystem is first copied beside
    *dest*, so the final ``os.replace`` never crosses a filesystem.
    ``verify`` runs on the exact bytes that will be published.  It rejects the
    file by raising; a returned object whose ``ok`` attribute is false (such
    as a ``ValidationReport``) also rejects it.  Its return value is returned.
    Without ``overwrite`` an existing destination raises ``FileExistsError``.
    A staged file that is, or aliases, the destination raises ``ValueError``
    before anything is moved or deleted; both files are left as they were.
    """

    staged, dest = Path(staged), Path(dest)
    # Identity checks come before the try block: only a staged file that is
    # known to be distinct from the destination is consumed on failure.
    if _same_file(staged, dest):
        raise ValueError(f"staged file and destination are the same file: {dest}")
    local = staged
    try:
        _check_destination(dest, overwrite=overwrite)
        if not _same_filesystem(staged, dest):
            local = staging_path(dest)
            shutil.copyfile(staged, local)
        result = _run_verify(verify, local)
        _check_destination(dest, overwrite=overwrite)
        os.replace(local, dest)
        return result
    finally:
        if local != staged:
            _discard(local)
        _discard(staged)


def publish_files(pairs: Sequence[tuple[Path, Path]], *, overwrite: bool = False) -> None:
    """Replace each destination with its staged file, in order.

    This is a sequential replace with best-effort rollback, not a multi-file
    atomic transaction.  Every destination is checked before any of them
    changes.  Existing destinations are moved to backups and replaced one by
    one.  If a later replacement fails, installed files are removed and the
    backups restored; a failed restore is reported in the raised error.  A
    crash during the loop, or a concurrent reader, can observe a mix of
    previous and new files.  Staged files are consumed as in
    :func:`publish_file`.

    Staged files that alias a destination in the set, destinations that alias
    each other, and staged files that alias each other raise ``ValueError``
    before anything is moved or deleted.
    """

    items = [(Path(staged), Path(dest)) for staged, dest in pairs]
    for index, (staged, dest) in enumerate(items):
        for other_staged, other_dest in items[index + 1:]:
            if _same_file(dest, other_dest):
                raise ValueError(f"publish destinations must be distinct: {dest}")
            if _same_file(staged, other_staged):
                raise ValueError(f"staged files must be distinct: {staged}")
        for _other_staged, other_dest in items:
            if _same_file(staged, other_dest):
                raise ValueError(f"staged file is also a publish destination: {other_dest}")
    locals_: list[tuple[Path, Path]] = []
    backups: list[tuple[Path, Path | None]] = []
    installed: list[Path] = []
    try:
        for staged, dest in items:
            _check_destination(dest, overwrite=overwrite)
        for staged, dest in items:
            local = staged
            if not _same_filesystem(staged, dest):
                local = staging_path(dest)
                shutil.copyfile(staged, local)
            locals_.append((local, dest))
        try:
            for local, dest in locals_:
                backup: Path | None = None
                if dest.exists():
                    backup = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.bak"
                    os.replace(dest, backup)
                backups.append((dest, backup))
                os.replace(local, dest)
                installed.append(dest)
        except Exception as error:
            if not backups:
                raise
            problems = _rollback(installed, backups)
            if problems:
                raise RuntimeError(
                    "publication failed and rollback was incomplete: " + "; ".join(problems)
                ) from error
            raise RuntimeError("publication failed; previous files were restored") from error
        for _dest, backup in backups:
            if backup is not None:
                _discard(backup)
    finally:
        for local, _dest in locals_:
            _discard(local)
        for staged, _dest in items:
            _discard(staged)


def _rollback(installed: list[Path], backups: list[tuple[Path, Path | None]]) -> list[str]:
    problems: list[str] = []
    for dest in reversed(installed):
        try:
            dest.unlink(missing_ok=True)
        except OSError as exc:
            problems.append(f"remove {dest}: {exc}")
    for dest, backup in reversed(backups):
        if backup is None:
            continue
        try:
            os.replace(backup, dest)
        except OSError as exc:
            problems.append(f"restore {dest}: {exc}")
    return problems


def _run_verify(verify: Callable[[Path], object] | None, path: Path) -> object:
    if verify is None:
        return None
    result = verify(path)
    if getattr(result, "ok", True) is False:
        raise VerificationError(
            "staged output failed verification",
            diagnostics=tuple(getattr(result, "diagnostics", ()) or ()),
            report=result,
        )
    return result


def _same_file(first: Path, second: Path) -> bool:
    """Return whether two paths name one file.

    Catches identical paths, ``..`` and symlink spellings (``resolve``),
    case-only differences on Windows, and symlink or hard-link aliases of
    files that both exist (``os.path.samefile``).
    """

    try:
        left, right = first.resolve(), second.resolve()
    except OSError:
        left, right = first.absolute(), second.absolute()
    if os.path.normcase(str(left)) == os.path.normcase(str(right)):
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _same_filesystem(staged: Path, dest: Path) -> bool:
    """Return whether ``os.replace(staged, dest)`` stays on one filesystem."""

    if staged.parent.resolve() == dest.parent.resolve():
        return True
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        return os.stat(staged).st_dev == os.stat(dest.parent).st_dev
    except OSError:
        return False


def _check_destination(dest: Path, *, overwrite: bool) -> None:
    if dest.is_dir():
        raise IsADirectoryError(f"Output is a directory: {dest}")
    if not overwrite and (dest.exists() or dest.is_symlink()):
        raise FileExistsError(f"Output exists; pass --force to overwrite: {dest}")


def _discard(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


__all__ = [
    "VerificationError",
    "publish_file",
    "publish_files",
    "staged_output",
    "staging_path",
    "verify_zip_package",
]
