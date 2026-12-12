"""Resolve local image files within one declared root and embed raster bytes."""

from __future__ import annotations

import base64
import binascii
import hashlib
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote

from PIL import Image, ImageSequence

from .sanitize import check_image_path


_RASTER_MEDIA = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif"}
_RASTER_SUFFIXES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif"}


def raster_media_type(payload: bytes) -> str:
    """Validate the raster container and decode every frame before accepting its media type."""

    try:
        with Image.open(BytesIO(payload), formats=list(_RASTER_MEDIA)) as image:
            media_type = _RASTER_MEDIA[image.format]
            image.verify()
        with Image.open(BytesIO(payload), formats=list(_RASTER_MEDIA)) as image:
            for frame in ImageSequence.Iterator(image):
                frame.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        raise ValueError("image bytes do not contain a complete PNG, JPEG or GIF raster") from error
    return media_type


def verify_raster_data_url(url: str) -> None:
    """Validate a base64 raster data URL's bytes and its declared type."""

    header, _, encoded = url.partition(",")
    try:
        payload = base64.b64decode(encoded, validate=True)
    except binascii.Error as error:
        raise ValueError("image data URL has invalid base64") from error
    if header != f"data:{raster_media_type(payload)};base64":
        raise ValueError("image data URL media type disagrees with its raster bytes")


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
    media_type = raster_media_type(payload)
    return f"data:{media_type};base64,{base64.b64encode(payload).decode('ascii')}"


def verify_local_image(root: Path, url: str) -> None:
    """Check a relative image file, including decoding it if its suffix names a supported raster."""

    path = local_image_path(root, url)
    expected = _RASTER_SUFFIXES.get(path.suffix.lower())
    if expected is not None:
        try:
            payload = path.read_bytes()
        except OSError as error:
            raise ValueError("image file could not be read") from error
        if raster_media_type(payload) != expected:
            raise ValueError("image file suffix disagrees with its raster bytes")
