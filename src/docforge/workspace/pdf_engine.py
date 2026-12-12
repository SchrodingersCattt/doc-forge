"""Identify the installed native PDF renderer without opening a document."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..contracts import digest_file
from ..docxmd.verify import _soffice, _word_available


@dataclass(frozen=True)
class PdfRenderer:
    engine: str
    version: str
    binary_digest: str
    executable: Path
    build: str = ""

    def to_dict(self) -> dict[str, str]:
        record = {"engine": self.engine, "version": self.version, "binary_digest": self.binary_digest}
        if self.build:
            record["build"] = self.build
        return record


def _libreoffice(executable: Path) -> PdfRenderer:
    try:
        process = subprocess.run(
            [str(executable), "--version"], capture_output=True, timeout=15, check=True,
        )
        output = process.stdout.decode("utf-8", errors="replace")
        version = re.search(r"^LibreOffice\s+(\d+(?:\.\d+)+)\b", output, re.MULTILINE)
        build = re.search(r"\b[0-9a-fA-F]{40}\b", output)
        if version is None:
            raise ValueError("LibreOffice did not report a recognizable version")
        return PdfRenderer("libreoffice", version[1], digest_file(executable), executable, build[0] if build else "")
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("the installed LibreOffice PDF renderer could not be identified") from exc


def _word() -> PdfRenderer:
    if os.name != "nt" or not _word_available():
        raise ValueError("the Word PDF renderer requires Microsoft Word and docforge[word] on Windows")
    import winreg
    import win32api

    try:
        clsid = winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, r"Word.Application\CLSID")
        command = winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, rf"CLSID\{clsid}\LocalServer32")
        server = re.fullmatch(r'"?(.+?\.exe)"?(?:\s+.*)?', os.path.expandvars(command).strip(), re.IGNORECASE)
        if server is None or Path(server[1]).name.casefold() != "winword.exe":
            raise ValueError("the registered Word PDF renderer has no identifiable executable")
        executable = Path(server[1])
        info = win32api.GetFileVersionInfo(str(executable), "\\")
        high, low = info["FileVersionMS"], info["FileVersionLS"]
        version = ".".join(str(value) for value in (high >> 16, high & 65535, low >> 16, low & 65535))
        return PdfRenderer("word", version, digest_file(executable), executable)
    except (OSError, win32api.error, KeyError) as exc:
        raise ValueError("the registered Word PDF renderer version could not be identified") from exc


def resolve_pdf_renderer(requested: str) -> PdfRenderer:
    if requested not in {"auto", "libreoffice", "word"}:
        raise ValueError(f"unknown scientific PDF renderer {requested!r}")
    office = _soffice() if requested != "word" else None
    if office:
        return _libreoffice(Path(office))
    if requested == "libreoffice":
        raise ValueError("scientific PDF requires the requested LibreOffice renderer")
    return _word()
