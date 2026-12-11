"""OOXML package plumbing: load/save a DOCX as an in-memory zip of parts."""

from __future__ import annotations

import zipfile
from pathlib import Path

from lxml import etree


class Package:
    """A DOCX opened as a dict of part-name → bytes, with XML helpers."""

    def __init__(self, parts: dict[str, bytes]) -> None:
        self.parts = parts

    @classmethod
    def load(cls, path: Path) -> "Package":
        with zipfile.ZipFile(path) as archive:
            return cls({name: archive.read(name) for name in archive.namelist()})

    def xml(self, name: str) -> etree._Element:
        return etree.fromstring(self.parts[name])

    def set_xml(self, name: str, root: etree._Element) -> None:
        self.parts[name] = etree.tostring(
            root, xml_declaration=True, encoding="UTF-8", standalone=True
        )

    def write(self, path: Path, overwrite: bool = False) -> None:
        """Write the package atomically.

        The ZIP is built at a staging path beside *path*, its CRCs are
        checked, and only then is it moved into place.  A failure leaves no
        file at *path*, and an existing file there is left unchanged.
        """

        from ..publish import publish_file, staging_path, verify_zip_package

        path = Path(path)
        if path.exists() and not overwrite:
            raise FileExistsError(path)
        staged = staging_path(path)
        try:
            with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, payload in self.parts.items():
                    archive.writestr(name, payload)
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
        publish_file(staged, path, verify=verify_zip_package, overwrite=overwrite)


__all__ = ["Package"]