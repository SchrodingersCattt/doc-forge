"""Read an audit policy file."""

from __future__ import annotations

import os

from ._io import read_structured
from .model import AuditPolicy


def load_policy(path: str | os.PathLike[str]) -> AuditPolicy:
    """Read a ``docforge.audit.policy.v1`` file: JSON, or YAML when the suffix is ``.yaml`` / ``.yml``.

    YAML needs the optional PyYAML package and is read with its safe loader.
    A repeated key, an unknown key, an unknown requirement kind or a
    malformed reference raises ``ValueError`` naming the obligation.
    """

    return AuditPolicy.from_dict(read_structured(path, label="audit policy"))


__all__ = ["load_policy"]
