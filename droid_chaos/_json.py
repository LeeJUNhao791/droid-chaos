"""Strict bounded JSON parsing and validation primitives (stdlib only)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from .errors import DroidChaosError, reject

MAX_FILE_BYTES = 1024 * 1024  # 1 MiB
MAX_CONTAINER_DEPTH = 32
MAX_NUMBER_TOKEN_CHARS = 64
MAX_ABS_NUMBER = 10**18
IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)


def _bound_number(token: str, *, integer: bool, location: str) -> int | Decimal:
    if len(token) > MAX_NUMBER_TOKEN_CHARS:
        reject("E_LIMIT", f"Number token exceeds {MAX_NUMBER_TOKEN_CHARS} characters", location)
    try:
        value = Decimal(token)
    except InvalidOperation:
        reject("E_LIMIT", "Invalid numeric token", location)
    tup = value.as_tuple()
    if not isinstance(tup.exponent, int) or len(tup.digits) > 37 or not -18 <= tup.exponent <= 18:
        reject("E_LIMIT", "Number exceeds coefficient or exponent profile", location)
    if value.copy_abs() > MAX_ABS_NUMBER:
        reject("E_LIMIT", f"Number magnitude exceeds {MAX_ABS_NUMBER}", location)
    return int(token) if integer else value


def _no_duplicate_keys(pairs: list[tuple[str, Any]], location: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            reject("E_JSON", f"Duplicate object key: {key!r}", location)
        result[key] = value
    return result


def _scan_container_depth(raw: bytes, location: str) -> None:
    depth = 0
    quoted = False
    escaped = False
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:  # backslash
                escaped = True
            elif byte == 34:  # double quote
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):  # '[' or '{'
            depth += 1
            if depth > MAX_CONTAINER_DEPTH:
                reject("E_LIMIT", f"JSON container depth exceeds {MAX_CONTAINER_DEPTH}", location)
        elif byte in (93, 125):  # ']' or '}'
            depth -= 1


def parse_strict_json_bytes(raw: bytes, location: str = "$") -> Any:
    """Parse UTF-8 JSON without BOM, enforcing byte, depth, key, and number limits."""
    if len(raw) > MAX_FILE_BYTES:
        reject("E_LIMIT", f"Input exceeds {MAX_FILE_BYTES} bytes", location)
    if raw.startswith(b"\xef\xbb\xbf"):
        reject("E_JSON", "UTF-8 BOM is not allowed", location)
    _scan_container_depth(raw, location)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        reject("E_JSON", f"Invalid UTF-8 encoding: {exc}", location)
    try:
        return json.loads(
            text,
            parse_int=lambda s: _bound_number(s, integer=True, location=location),
            parse_float=lambda s: _bound_number(s, integer=False, location=location),
            parse_constant=lambda s: reject("E_JSON", f"Non-JSON constant is not allowed: {s}", location),
            object_pairs_hook=lambda pairs: _no_duplicate_keys(pairs, location),
        )
    except json.JSONDecodeError as exc:
        reject("E_JSON", f"Invalid JSON: {exc}", location)


def read_json_snapshot(path: str | Path) -> tuple[Any, dict[str, Any]]:
    """Read file once up to MAX_FILE_BYTES + 1, compute SHA-256, and parse strictly."""
    original = str(path)
    if "\0" in original:
        reject("E_IO", "Path contains NUL byte", original)
    try:
        resolved = Path(original).resolve()
    except (OSError, RuntimeError) as exc:
        raise DroidChaosError("E_IO", str(exc), original) from exc
    if not resolved.is_file():
        reject("E_IO", f"File not found: {resolved}", str(resolved))
    try:
        with resolved.open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise DroidChaosError("E_IO", str(exc), str(resolved)) from exc
    data = parse_strict_json_bytes(raw, str(resolved))
    info = {
        "path": str(resolved),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "byte_length": len(raw),
    }
    return data, info


def require_object_fields(
    value: Any,
    required: tuple[str, ...],
    optional: tuple[str, ...],
    path: str,
) -> dict[str, Any]:
    """Validate that value is a dict containing all required and only allowed fields."""
    if not isinstance(value, dict):
        reject("E_SCHEMA", "Expected JSON object", path)
    missing = sorted(set(required) - value.keys())
    extra = sorted(value.keys() - set(required) - set(optional))
    if missing or extra:
        parts = []
        if missing:
            parts.append(f"missing fields {missing}")
        if extra:
            parts.append(f"unknown fields {extra}")
        reject("E_SCHEMA", "; ".join(parts), path)
    return value


def require_text(
    value: Any,
    path: str,
    *,
    identifier: bool = False,
    max_len: int = 512,
    allow_nul: bool = False,
) -> str:
    """Validate a non-blank string with length and optional ASCII identifier rules."""
    if not isinstance(value, str) or not value.strip():
        reject("E_SCHEMA", "Expected non-blank string", path)
    if not allow_nul and "\0" in value:
        reject("E_SCHEMA", "NUL byte is not allowed in string", path)
    if len(value) > max_len:
        reject("E_LIMIT", f"String length exceeds {max_len} characters", path)
    if identifier and IDENTIFIER_RE.fullmatch(value) is None:
        reject(
            "E_SCHEMA",
            "Expected ASCII identifier matching [A-Za-z0-9][A-Za-z0-9._-]{0,127}",
            path,
        )
    return value


def require_int(value: Any, path: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    """Validate an exact integer token (rejecting bool and Decimal/float)."""
    if type(value) is not int:
        reject("E_SCHEMA", "Expected integer", path)
    if minimum is not None and value < minimum:
        reject("E_SCHEMA", f"Integer must be >= {minimum}", path)
    if maximum is not None and value > maximum:
        reject("E_SCHEMA", f"Integer must be <= {maximum}", path)
    return value


def require_bool(value: Any, path: str) -> bool:
    """Validate a strict JSON boolean."""
    if type(value) is not bool:
        reject("E_SCHEMA", "Expected boolean", path)
    return value
