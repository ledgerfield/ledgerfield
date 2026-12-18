"""Canonical dag-cbor encoding and CIDv1, byte-equal with knitweb/pulse.

A stdlib port of the *encode* half of ``knitweb.core.canonical`` (pulse). Every
knitweb node must produce identical bytes for the same logical object, or CIDs
and signatures disagree. The encoding is the deterministic CBOR subset pulse
uses (RFC 8949 section 4.2):

  * integers (shortest head), byte strings, UTF-8 text, arrays, maps
  * map keys sorted by their *encoded* bytes, so shorter keys sort first
  * ``True`` / ``False`` / ``None``
  * no floats: pulse rejects them, so this port does too

The CID is CIDv1, codec dag-cbor (0x71), multihash sha2-256, multibase base32.

Byte-equality with pulse is pinned by golden vectors generated with pulse's own
``core/canonical.py`` (see ``tests/p2p/canonical_vectors.json`` and
``scripts/gen_canonical_vectors.py``).

:func:`decode` is the strict decoder of pulse ported as well: it accepts only
the bytes :func:`encode` would produce (shortest heads, sorted unique map keys,
no indefinite lengths, floats, tags or trailing bytes), within pulse's limits.
"""
from __future__ import annotations

import base64
import hashlib
from typing import Any

__all__ = ["CanonicalError", "encode", "decode", "cid", "cid_of_bytes", "DAG_CBOR_CODEC", "MAX_DEPTH"]

DAG_CBOR_CODEC = 0x71
_SHA2_256 = 0x12
MAX_DEPTH = 64
# Decode limits, the same as pulse: objects per buffer, bytes per string, items per container.
MAX_ITEMS = 1_048_576
MAX_STRING_LEN = 1_048_576
MAX_ARRAY_LEN = 4_000_000


class CanonicalError(ValueError):
    """Raised when a value cannot be canonically encoded (e.g. a float)."""


def _head(major: int, length: int) -> bytes:
    if length < 0:
        raise CanonicalError("length must be non-negative")
    mt = major << 5
    if length < 24:
        return bytes([mt | length])
    if length < 0x100:
        return bytes([mt | 24, length])
    if length < 0x10000:
        return bytes([mt | 25]) + length.to_bytes(2, "big")
    if length < 0x100000000:
        return bytes([mt | 26]) + length.to_bytes(4, "big")
    if length < 0x10000000000000000:
        return bytes([mt | 27]) + length.to_bytes(8, "big")
    raise CanonicalError("integer too large for CBOR (>64 bit)")


def _encode(value: Any, depth: int) -> bytes:
    if depth > MAX_DEPTH:
        raise CanonicalError(f"value nests deeper than MAX_DEPTH={MAX_DEPTH}")
    if value is None:
        return b"\xf6"
    if value is True:
        return b"\xf5"
    if value is False:
        return b"\xf4"
    if isinstance(value, int):
        return _head(0, value) if value >= 0 else _head(1, -1 - value)
    if isinstance(value, bytes):
        return _head(2, len(value)) + value
    if isinstance(value, str):
        raw = value.encode("utf-8")
        return _head(3, len(raw)) + raw
    if isinstance(value, (list, tuple)):
        return b"".join([_head(4, len(value))] + [_encode(item, depth + 1) for item in value])
    if isinstance(value, dict):
        pairs = []
        for k, v in value.items():
            if not isinstance(k, (str, int, bytes)) or isinstance(k, bool):
                raise CanonicalError(f"unsupported map key type: {type(k).__name__}")
            pairs.append((_encode(k, depth + 1), _encode(v, depth + 1)))
        pairs.sort(key=lambda pair: pair[0])
        return b"".join([_head(5, len(pairs))] + [part for pair in pairs for part in pair])
    if isinstance(value, float):
        raise CanonicalError("floats are forbidden in canonical encoding")
    raise CanonicalError(f"cannot canonically encode type: {type(value).__name__}")


def encode(value: Any) -> bytes:
    """Canonical, deterministic CBOR bytes for ``value`` (same bytes as pulse).

    Raises :class:`CanonicalError`, and nothing else, for a value with no canonical encoding; a text
    string with a lone surrogate is one (pulse#429: it raised ``UnicodeEncodeError`` there too).
    """
    try:
        return _encode(value, 0)
    except UnicodeEncodeError as exc:
        raise CanonicalError(f"text string is not valid Unicode: {exc.reason}") from None


def cid(value: Any) -> str:
    """CIDv1 (base32, dag-cbor, sha2-256) of ``value``, as pulse computes it."""
    return cid_of_bytes(encode(value))


def cid_of_bytes(data: bytes) -> str:
    """CIDv1 of canonical CBOR bytes that are already encoded."""
    digest = hashlib.sha256(data).digest()
    cid_bytes = bytes([0x01, DAG_CBOR_CODEC, _SHA2_256, len(digest)]) + digest
    return "b" + base64.b32encode(cid_bytes).decode("ascii").lower().rstrip("=")


def _read_len(buf: bytes, minor: int, pos: int) -> tuple[int, int]:
    if minor < 24:
        return minor, pos
    width = {24: 1, 25: 2, 26: 4, 27: 8}.get(minor)
    if width is None:
        raise CanonicalError(f"unsupported minor value: {minor}")
    if pos + width > len(buf):
        raise CanonicalError("truncated head")
    n = int.from_bytes(buf[pos:pos + width], "big")
    if n < {1: 24, 2: 0x100, 4: 0x10000, 8: 0x100000000}[width]:
        raise CanonicalError("non-minimal integer: value fits a shorter head")
    return n, pos + width


def _decode(buf: bytes, pos: int, depth: int, count: list[int]) -> tuple[Any, int]:
    count[0] += 1
    if count[0] > MAX_ITEMS:
        raise CanonicalError(f"input decodes more than MAX_ITEMS={MAX_ITEMS} objects")
    if depth > MAX_DEPTH:
        raise CanonicalError(f"input nests deeper than MAX_DEPTH={MAX_DEPTH}")
    if pos >= len(buf):
        raise CanonicalError("unexpected end of input")
    major, minor = buf[pos] >> 5, buf[pos] & 0x1F
    pos += 1
    if major == 7:
        simple = {20: False, 21: True, 22: None}
        if minor not in simple:
            raise CanonicalError(f"unsupported simple value: {minor}")
        return simple[minor], pos
    if major == 6:
        raise CanonicalError("CBOR tags are not canonical here")
    n, pos = _read_len(buf, minor, pos)
    if major == 0:
        return n, pos
    if major == 1:
        return -1 - n, pos
    if major in (2, 3):
        if n > MAX_STRING_LEN:
            raise CanonicalError(f"string length {n} exceeds MAX_STRING_LEN={MAX_STRING_LEN}")
        if pos + n > len(buf):
            raise CanonicalError("truncated string")
        raw = buf[pos:pos + n]
        if major == 2:
            return raw, pos + n
        try:
            return raw.decode("utf-8"), pos + n
        except UnicodeDecodeError as exc:
            raise CanonicalError("text string is not valid UTF-8") from exc
    if n > MAX_ARRAY_LEN:
        raise CanonicalError(f"container length {n} exceeds MAX_ARRAY_LEN={MAX_ARRAY_LEN}")
    if major == 4:
        items = []
        for _ in range(n):
            item, pos = _decode(buf, pos, depth + 1, count)
            items.append(item)
        return items, pos
    out: dict[Any, Any] = {}
    prev_key: bytes | None = None
    for _ in range(n):
        start = pos
        key, pos = _decode(buf, pos, depth + 1, count)
        if not isinstance(key, (str, int, bytes)) or isinstance(key, bool):
            raise CanonicalError(f"unsupported map key type: {type(key).__name__}")
        key_bytes = buf[start:pos]
        if prev_key is not None and key_bytes <= prev_key:
            raise CanonicalError("duplicate map key" if key_bytes == prev_key else "map keys not in canonical order")
        prev_key = key_bytes
        out[key], pos = _decode(buf, pos, depth + 1, count)
    return out, pos


def decode(data: bytes) -> Any:
    """Strictly decode canonical CBOR: re-encoding the result gives ``data`` back.

    Raises :class:`CanonicalError` for anything :func:`encode` would not have
    produced, and for input past the MAX_* limits.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise CanonicalError("decode needs bytes")
    buf = bytes(data)
    value, pos = _decode(buf, 0, 0, [0])
    if pos != len(buf):
        raise CanonicalError("trailing bytes after decode")
    if encode(value) != buf:  # belt and braces: one value, one byte string
        raise CanonicalError("input is not the canonical encoding of its value")
    return value
