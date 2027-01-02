"""Users, roles, tokens and the authorization decision, kept in one directory.

The access root is a directory that only the service operator can write.
``authenticate(root, token)`` turns a bearer token into a ``Principal`` and
``authorize(principal, permission, resource)`` decides and logs one request.
Both re-read the store, so a revocation takes effect on the next call.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from ..contracts import digest_json, utc_timestamp
from ._store import load_json, locked, write_json

PERMISSIONS = ("read", "comment", "propose", "accept", "protected-data", "execute", "release", "policy-admin")
DEFAULT_ROLES: Mapping[str, tuple[str, ...]] = {
    "reader": ("read",),
    "commenter": ("read", "comment"),
    "contributor": ("read", "comment", "propose"),
    "maintainer": ("read", "comment", "propose", "accept"),
    "data-steward": ("read", "protected-data"),
    "operator": ("read", "execute"),
    "releaser": ("read", "release"),
    "admin": ("policy-admin",),
}
STORE_SCHEMA = "docforge.access.v1"
STORE_FILE = "access.json"
LOG_FILE = "access.log"
GENESIS = "sha256:" + "0" * 64
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_TOKEN_RE = re.compile(r"(dfu|dfs)_([0-9a-f]{16})_([A-Za-z0-9_-]{43})")
_RESOURCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/#@-]{0,255}")


class AuthenticationError(PermissionError):
    """The token is not valid; the message never says which part was wrong."""


class AuthorizationError(PermissionError):
    """The principal does not hold the permission on the resource."""


class AccessLogError(RuntimeError):
    """The access log is damaged or cannot be extended; requests are refused."""


@dataclass(frozen=True)
class Principal:
    """An authenticated user.  Obtain it only from ``authenticate``."""

    id: str
    key_id: str
    root: Path = field(repr=False)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    permission: str
    resource: str
    reason: str

    def __bool__(self) -> bool:
        return self.allowed


def _name(value: object, label: str) -> str:
    if not isinstance(value, str) or _NAME_RE.fullmatch(value) is None:
        raise ValueError(f"{label} must be lowercase letters, digits, '.', '_' or '-': {value!r}")
    return value


def _hash(secret: str, salt: bytes, parameters: Mapping[str, int]) -> str:
    if not hasattr(hashlib, "scrypt"):
        raise RuntimeError("unavailable: this Python build has no hashlib.scrypt")
    return hashlib.scrypt(secret.encode("ascii"), salt=salt, dklen=32, **parameters).hex()


def new_token(prefix: str, ttl: int | None) -> tuple[str, dict[str, Any]]:
    """Return the token text, shown once, and the record that is stored."""

    if ttl is not None and ttl <= 0:
        raise ValueError("token lifetime must be positive")
    key, secret, salt = secrets.token_hex(8), secrets.token_urlsafe(32), secrets.token_bytes(16)
    record = {"key": key, "salt": salt.hex(), "hash": _hash(secret, salt, SCRYPT), "scrypt": dict(SCRYPT),
              "created_at": utc_timestamp(), "expires": None if ttl is None else int(time.time()) + ttl, "revoked": False}
    return f"{prefix}_{key}_{secret}", record


def check_token(token: object, prefix: str, records: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Any]:
    """Return the matching live record; always spend one scrypt so a key id cannot be probed by timing."""

    match = _TOKEN_RE.fullmatch(token) if isinstance(token, str) and len(token) < 128 else None
    kind, key, secret = match.groups() if match else ("", "", "")
    record = records.get(key) if kind == prefix else None
    usable = record if record is not None else {"salt": "00" * 16, "hash": "00" * 32, "scrypt": SCRYPT}
    same = hmac.compare_digest(_hash(secret, bytes.fromhex(usable["salt"]), usable["scrypt"]), usable["hash"])
    if record is None or not same or record["revoked"]:
        raise AuthenticationError("invalid token")
    if record["expires"] is not None and time.time() >= record["expires"]:
        raise AuthenticationError("invalid token")
    return record


def _root(root: Path | str) -> Path:
    path = Path(root).resolve()
    if not (path / STORE_FILE).is_file():
        raise FileNotFoundError("no access store in this directory; create one with 'docforge protected init'")
    return path


def read_store(root: Path) -> dict[str, Any]:
    store = load_json((root / STORE_FILE).read_bytes(), "access store")
    if store.get("schema") != STORE_SCHEMA or not all(isinstance(store.get(k), dict) for k in ("roles", "users", "shares")):
        raise ValueError("access store has an unsupported schema")
    return store


def init_access(root: Path | str, admin: str) -> str:
    """Create an access store with one administrator and return the administrator's token once."""

    path = Path(root)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = path.resolve()
    with locked(path):
        if (path / STORE_FILE).exists() or (path / LOG_FILE).exists():
            raise FileExistsError("an access store already exists in this directory")
        token, record = new_token("dfu", None)
        user = {"roles": [{"role": "admin", "resource": "*"}], "disabled": False, "tokens": [record]}
        write_json(path / STORE_FILE, {
            "schema": STORE_SCHEMA, "roles": {name: list(value) for name, value in DEFAULT_ROLES.items()},
            "users": {_name(admin, "user id"): user}, "shares": {},
        }, overwrite=False, private=True)
        _append(path, {"event": "init", "principal": admin, "permission": "policy-admin", "resource": "access", "allowed": True,
                       "reason": "created"})
    return token


def authenticate(root: Path | str, token: str) -> Principal:
    """Return the user who holds *token* or raise ``AuthenticationError``."""

    path = _root(root)
    users = read_store(path)["users"]
    records = {item["key"]: {**item, "user": name} for name, user in users.items() for item in user["tokens"]}
    record = check_token(token, "dfu", records)
    if users[record["user"]]["disabled"]:
        raise AuthenticationError("invalid token")
    return Principal(record["user"], record["key"], path)


def _covers(pattern: str, resource: str) -> bool:
    return pattern == "*" or pattern == resource or (pattern.endswith("*") and resource.startswith(pattern[:-1]))


def _decide(store: Mapping[str, Any], principal: Principal, permission: str, resource: str) -> Decision:
    user = store["users"].get(principal.id)
    live = user is not None and not user["disabled"] and any(
        item["key"] == principal.key_id and not item["revoked"]
        and (item["expires"] is None or time.time() < item["expires"]) for item in user["tokens"])
    if not live:
        return Decision(False, permission, resource, "session is no longer valid")
    for grant in user["roles"]:
        if permission in store["roles"].get(grant["role"], ()) and _covers(grant["resource"], resource):
            return Decision(True, permission, resource, f"role {grant['role']}")
    return Decision(False, permission, resource, "no role grants this permission on this resource")


def authorize(principal: Principal, permission: str, resource: str = "*") -> Decision:
    """Decide one request and append the decision to the access log.

    A resource is an exact name such as ``workspace:study``, ``release:v1``
    or ``data:summary``.  An unknown permission or an unusable log refuses.
    """

    if not isinstance(principal, Principal):
        raise TypeError("authorize expects a Principal returned by authenticate")
    if permission not in PERMISSIONS:
        raise ValueError(f"unknown permission: {permission!r}")
    if resource != "*" and (not isinstance(resource, str) or _RESOURCE_RE.fullmatch(resource) is None):
        raise ValueError("resource must be a plain name such as 'workspace:study'")
    with locked(principal.root):
        decision = _decide(read_store(principal.root), principal, permission, resource)
        _append(principal.root, {"event": "authorize", "principal": principal.id, "permission": permission,
                                 "resource": resource, "allowed": decision.allowed, "reason": decision.reason})
    return decision


def require(principal: Principal, permission: str, resource: str = "*") -> None:
    """``authorize`` that raises ``AuthorizationError`` on refusal."""

    if not authorize(principal, permission, resource):
        raise AuthorizationError(f"{principal.id!r} may not {permission} {resource}")


def holds(store: Mapping[str, Any], user: str, permission: str, resource: str) -> bool:
    """Whether an enabled user holds a permission, without a session (used for share owners)."""

    entry = store["users"].get(user)
    return entry is not None and not entry["disabled"] and any(
        permission in store["roles"].get(grant["role"], ()) and _covers(grant["resource"], resource) for grant in entry["roles"])


def change_store(principal: Principal, permission: str, resource: str, event: str, change: Any) -> Any:
    """Authorize, log and atomically apply one change to the store."""

    require(principal, permission, resource)
    with locked(principal.root):
        store = read_store(principal.root)
        if not _decide(store, principal, permission, resource):
            raise AuthorizationError("session is no longer valid")
        result = change(store)
        # Logged first: a change without a record must not happen; a record without a change can.
        _append(principal.root, {"event": event, "principal": principal.id, "permission": permission,
                                 "resource": resource, "allowed": True, "reason": "store change"})
        write_json(principal.root / STORE_FILE, store, private=True)
    return result


def _user(store: Mapping[str, Any], name: str) -> dict[str, Any]:
    if name not in store["users"]:
        raise ValueError(f"unknown user: {name!r}")
    return store["users"][name]


def add_user(admin: Principal, name: str, roles: list[tuple[str, str]], *, ttl: int | None = None) -> str:
    """Create a user with ``(role, resource pattern)`` grants and return the token once."""

    _name(name, "user id")

    def change(store: dict[str, Any]) -> str:
        if name in store["users"]:
            raise ValueError(f"user already exists: {name!r}")
        grants = _grants(store, roles)
        token, record = new_token("dfu", ttl)
        store["users"][name] = {"roles": grants, "disabled": False, "tokens": [record]}
        return token

    return change_store(admin, "policy-admin", f"user:{name}", "user-add", change)


def _grants(store: Mapping[str, Any], roles: list[tuple[str, str]]) -> list[dict[str, str]]:
    grants = []
    for role, resource in roles:
        if role not in store["roles"]:
            raise ValueError(f"unknown role: {role!r}")
        if resource != "*" and _RESOURCE_RE.fullmatch(resource[:-1] if resource.endswith("*") else resource) is None:
            raise ValueError(f"resource pattern must be a name, a prefix ending in '*' or '*': {resource!r}")
        grants.append({"role": role, "resource": resource})
    return grants


def set_roles(admin: Principal, name: str, roles: list[tuple[str, str]]) -> None:
    def change(store: dict[str, Any]) -> None:
        _user(store, name)["roles"] = _grants(store, roles)

    change_store(admin, "policy-admin", f"user:{name}", "user-roles", change)


def disable_user(admin: Principal, name: str) -> None:
    def change(store: dict[str, Any]) -> None:
        _user(store, name)["disabled"] = True

    change_store(admin, "policy-admin", f"user:{name}", "user-disable", change)


def rotate_token(admin: Principal, name: str, *, ttl: int | None = None) -> str:
    """Revoke every token of a user and return a new one once."""

    def change(store: dict[str, Any]) -> str:
        user = _user(store, name)
        token, record = new_token("dfu", ttl)
        user["tokens"] = [*({**item, "revoked": True} for item in user["tokens"]), record]
        return token

    return change_store(admin, "policy-admin", f"user:{name}", "token-rotate", change)


def define_role(admin: Principal, name: str, permissions: list[str]) -> None:
    unknown = sorted(set(permissions) - set(PERMISSIONS))
    if unknown:
        raise ValueError(f"unknown permissions: {', '.join(unknown)}")
    _name(name, "role name")

    def change(store: dict[str, Any]) -> None:
        store["roles"][name] = sorted(set(permissions))

    change_store(admin, "policy-admin", f"role:{name}", "role-define", change)


def _last_entry(path: Path) -> Mapping[str, Any] | None:
    if not path.exists() or path.stat().st_size == 0:
        return None
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - 8192))
        tail = stream.read()
    if not tail.endswith(b"\n"):
        raise AccessLogError("the access log ends in an incomplete entry; inspect it before continuing")
    try:
        entry = json.loads(tail.splitlines()[-1])
        if entry["hash"] != digest_json({key: value for key, value in entry.items() if key != "hash"}):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise AccessLogError("the last access log entry was altered") from None
    return entry


def _append(root: Path, values: Mapping[str, Any]) -> None:
    path = root / LOG_FILE
    last = _last_entry(path)
    entry = {"seq": 1 if last is None else last["seq"] + 1, "prev": GENESIS if last is None else last["hash"],
             "time": utc_timestamp(), **values}
    line = (json.dumps({**entry, "hash": digest_json(entry)}, ensure_ascii=True, sort_keys=True) + "\n").encode("ascii")
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        size = os.fstat(descriptor).st_size
        try:
            if os.write(descriptor, line) != len(line):
                raise OSError("short write")
            os.fsync(descriptor)
        except OSError as exc:
            os.ftruncate(descriptor, size)
            raise AccessLogError("the access log cannot be written; the request is refused") from exc
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class LogReport:
    ok: bool
    entries: int
    head: str
    problem: str = ""


def verify_log(root: Path | str, *, expected_head: str | None = None) -> LogReport:
    """Re-check the whole hash chain.

    Removing the newest entries leaves a valid shorter chain.  Detect that by
    passing a head recorded somewhere the log's writer cannot change.
    """

    path = _root(root) / LOG_FILE
    head, count, seen = GENESIS, 0, expected_head is None or expected_head == GENESIS
    if not path.is_file():
        return LogReport(False, 0, head, "the access log is missing")
    payload = path.read_bytes()
    for line in payload.splitlines():
        try:
            entry = json.loads(line)
            body = {key: value for key, value in entry.items() if key != "hash"}
            valid = entry["hash"] == digest_json(body) and entry["prev"] == head and entry["seq"] == count + 1
        except (ValueError, KeyError, TypeError, AttributeError):
            valid = False
        if not valid:
            return LogReport(False, count, head, f"entry {count + 1} does not continue the chain")
        head, count = entry["hash"], count + 1
        seen = seen or head == expected_head
    if payload and not payload.endswith(b"\n"):
        return LogReport(False, count, head, "the last entry is incomplete")
    return LogReport(True, count, head) if seen else LogReport(False, count, head, "the expected head is not in the log")


__all__ = [
    "AccessLogError", "AuthenticationError", "AuthorizationError", "Decision", "DEFAULT_ROLES", "LogReport", "PERMISSIONS",
    "Principal", "add_user", "authenticate", "authorize", "define_role", "disable_user", "init_access", "require",
    "rotate_token", "set_roles", "verify_log",
]
