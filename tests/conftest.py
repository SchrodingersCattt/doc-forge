from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

# CI sets these so a missing tool cannot turn into a green run of skips.
# DOCFORGE_REQUIRE_PANDOC: "1" requires any `pandoc` on PATH; any other value is
# the exact version that must be installed. DOCFORGE_REQUIRE_LIBREOFFICE: "1"
# requires `soffice`. When set, a skip whose reason names the tool fails.
_REQUIRED_TOOL_WORDS = {
    "DOCFORGE_REQUIRE_PANDOC": ("pandoc",),
    "DOCFORGE_REQUIRE_LIBREOFFICE": ("libreoffice", "soffice"),
}


def _required_words() -> tuple[str, ...]:
    words: list[str] = []
    for variable, names in _REQUIRED_TOOL_WORDS.items():
        if os.environ.get(variable, "").strip() not in {"", "0"}:
            words.extend(names)
    return tuple(words)


def pytest_sessionstart(session: pytest.Session) -> None:
    wanted = os.environ.get("DOCFORGE_REQUIRE_PANDOC", "").strip()
    if wanted not in {"", "0"}:
        if shutil.which("pandoc") is None:
            raise pytest.UsageError("DOCFORGE_REQUIRE_PANDOC is set but `pandoc` is not on PATH")
        if wanted != "1":
            completed = subprocess.run(
                ["pandoc", "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            first = completed.stdout.splitlines()[0] if completed.stdout else ""
            match = re.match(r"pandoc\s+(\S+)", first.strip())
            found = match.group(1) if match else first
            if found != wanted:
                raise pytest.UsageError(f"DOCFORGE_REQUIRE_PANDOC={wanted} but found pandoc {found!r}")
    if os.environ.get("DOCFORGE_REQUIRE_LIBREOFFICE", "").strip() not in {"", "0"}:
        from docforge.docxmd.verify import _soffice

        if _soffice() is None:
            raise pytest.UsageError("DOCFORGE_REQUIRE_LIBREOFFICE is set but `soffice` was not found")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    outcome = yield
    report = outcome.get_result()
    words = _required_words()
    if not words or not report.skipped or hasattr(report, "wasxfail") or not isinstance(report.longrepr, tuple):
        return
    reason = str(report.longrepr[2])
    if any(word in reason.casefold() for word in words):
        report.outcome = "failed"
        report.longrepr = f"Required tool skip turned into a failure by DOCFORGE_REQUIRE_*: {reason}"


@pytest.fixture
def directory_link(tmp_path: Path):
    """Create real directory links, using unprivileged junctions on Windows."""
    links: list[Path] = []

    def create(link: Path, target: Path) -> Path:
        link = link.absolute()
        target = target.resolve()
        assert link.is_relative_to(tmp_path.resolve())
        assert target.is_relative_to(tmp_path.resolve())
        if os.name == "nt":
            import _winapi

            creator = getattr(_winapi, "CreateJunction", None)
            if creator is None:
                pytest.skip("Windows directory junction creation is unavailable")
            creator(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
        links.append(link)
        return link

    yield create
    for link in reversed(links):
        if link.is_symlink():
            link.unlink()
        elif link.exists():
            os.rmdir(link)
