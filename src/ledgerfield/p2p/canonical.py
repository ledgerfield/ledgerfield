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
``scripts/gen_canonical_vectors.py``). Strict decoding is not ported yet.
"""
from __future__ import annotations

import base64
import hashlib
from typing import Any

__all__ = ["CanonicalError", "encode", "cid", "DAG_CBOR_CODEC", "MAX_DEPTH"]

DAG_CBOR_CODEC = 0x71
_SHA2_256 = 0x12
MAX_DEPTH = 64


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
    """Canonical, deterministic CBOR bytes for ``value`` (same bytes as pulse)."""
    return _encode(value, 0)


def cid(value: Any) -> str:
    """CIDv1 (base32, dag-cbor, sha2-256) of ``value``, as pulse computes it."""
    digest = hashlib.sha256(encode(value)).digest()
    cid_bytes = bytes([0x01, DAG_CBOR_CODEC, _SHA2_256, len(digest)]) + digest
    return "b" + base64.b32encode(cid_bytes).decode("ascii").lower().rstrip("=")
