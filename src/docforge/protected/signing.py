"""Detached signatures through the OpenSSH ``ssh-keygen -Y`` commands.

No Python cryptography dependency is used.  When ``ssh-keygen`` is missing
the operation raises ``SigningUnavailable``; callers report that as
``unavailable`` and never as a verified signature.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Mapping, Sequence

_IDENTITY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}")
_KEY_RE = re.compile(r"(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)|sk-ssh-ed25519@openssh\.com"
                     r"|sk-ecdsa-sha2-nistp256@openssh\.com) ([A-Za-z0-9+/]+={0,3})")
_TIMEOUT = 30


class SigningUnavailable(RuntimeError):
    """``ssh-keygen`` with ``-Y`` support is not available."""


def identity(value: object) -> str:
    """Validate a signer identity: no whitespace, wildcard or list separator."""

    if not isinstance(value, str) or _IDENTITY_RE.fullmatch(value) is None:
        raise ValueError(f"signer identity must be a plain handle or address: {value!r}")
    return value


def public_key(value: object) -> str:
    """Normalize ``type base64 [comment]`` to ``type base64``; refuse options and certificates."""

    parts = value.split() if isinstance(value, str) else []
    text = " ".join(parts[:2])
    if _KEY_RE.fullmatch(text) is None or "\n" in str(value).strip():
        raise ValueError("signer key must be one OpenSSH public key line")
    return text


def _tool() -> str:
    found = shutil.which("ssh-keygen")
    if found is None:
        raise SigningUnavailable("ssh-keygen is not installed; signatures cannot be made or verified")
    return found


def _run(arguments: Sequence[str], payload: bytes) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run([_tool(), *arguments], input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SigningUnavailable(f"ssh-keygen could not run: {type(exc).__name__}") from exc


def sign(payload: bytes, key_file: Path | str, namespace: str) -> str:
    """Return an armored signature of *payload* with the signer's own private key (or agent key)."""

    with tempfile.TemporaryDirectory(prefix="docforge-sign-") as scratch:
        message = Path(scratch) / "message"
        message.write_bytes(payload)
        done = _run(["-Y", "sign", "-f", os.fspath(key_file), "-n", namespace, os.fspath(message)], b"")
        signature = Path(scratch) / "message.sig"
        if done.returncode or not signature.is_file():
            raise ValueError("ssh-keygen could not sign with the given key")
        return signature.read_text(encoding="ascii")


def verify(payload: bytes, signature: str, signer: str, keys: Sequence[str], namespace: str) -> bool:
    """Whether *signature* over *payload* was made for *namespace* by one of *keys*."""

    signer = identity(signer)
    _tool()
    if not keys or not isinstance(signature, str):
        return False
    with tempfile.TemporaryDirectory(prefix="docforge-verify-") as scratch:
        allowed, detached = Path(scratch) / "allowed_signers", Path(scratch) / "signature"
        allowed.write_bytes("".join(f"{signer} {public_key(key)}\n" for key in keys).encode("ascii"))
        detached.write_bytes(signature.encode("utf-8"))
        done = _run(["-Y", "verify", "-f", str(allowed), "-I", signer, "-n", namespace, "-s", str(detached)], payload)
        return done.returncode == 0


def distinct_keys(identities: Mapping[str, Sequence[str]]) -> None:
    """Refuse one key listed for two identities: it would let one holder act as both."""

    owners: dict[str, str] = {}
    for name, keys in identities.items():
        for key in keys:
            if owners.setdefault(key, name) != name:
                raise ValueError(f"signer key is listed for both {owners[key]!r} and {name!r}")


__all__ = ["SigningUnavailable", "distinct_keys", "identity", "public_key", "sign", "verify"]
