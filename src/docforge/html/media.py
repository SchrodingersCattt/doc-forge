"""Resolve local image files within one declared root and embed raster bytes."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from urllib.parse import unquote

from .sanitize import check_image_path


def check_portable_image_url(url: str) -> str:
    """Return the filename of a canonical relative image URL."""

    try:
        path_text = unquote(url, errors="strict")
    except UnicodeError as error:
        raise ValueError("image path is not a portable relative URL") from error
    if check_image_path(path_text).url != url:
        raise ValueError("image path is not a portable relative URL")
    return path_text


def local_image_path(root: Path, url: str) -> Path:
    """Resolve a portable image URL without leaving its directory."""

    path_text = check_portable_image_url(url)
    try:
        root = root.resolve(strict=True)
        candidate = (root / path_text).resolve(strict=True)
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise ValueError("image path does not name a file within its declared directory")
    except (OSError, RuntimeError) as error:
        raise ValueError("image file is unavailable within its declared directory") from error
    return candidate


def embed_image(root: Path, url: str, expected_sha256: str = "") -> str:
    """Return a PNG, JPEG or GIF data URL from a local image with a verified digest when provided."""

    try:
        payload = local_image_path(root, url).read_bytes()
    except OSError as error:
        raise ValueError("image file could not be read") from error
    if expected_sha256 and hashlib.sha256(payload).hexdigest() != expected_sha256.removeprefix("sha256:"):
        raise ValueError("image bytes do not match the digest recorded by the source reader")
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        media_type = "image/png"
    elif payload.startswith(b"\xff\xd8\xff"):
        media_type = "image/jpeg"
    elif payload.startswith((b"GIF87a", b"GIF89a")):
        media_type = "image/gif"
    else:
        raise ValueError("image format is unsupported or unrecognized; use PNG, JPEG or GIF")
    return f"data:{media_type};base64,{base64.b64encode(payload).decode('ascii')}"
