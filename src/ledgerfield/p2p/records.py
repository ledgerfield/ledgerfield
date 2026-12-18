"""Signed, CID-addressed ledgerfield records with a ``prev`` version link.

Tax rulesets and market packages travel on the knitweb network as signed
records. The layout follows the pulse light-node records
(``knitweb/pulse`` ``docs/LIGHTNODE.md``)::

    {
      "type":       "ledgerfield-ruleset" | "ledgerfield-package",
      "ns":         "ledgerfield:v1",
      "node_id":    did:key of the signing key (z6Mk...),
      "pubkey":     {"alg": "ed25519", "key": hex},
      "subject":    series key: "NL/2025", or "category/jurisdiction/sector/year",
      "body":       bytes: canonical JSON of the ruleset or package,
      "prev":       CID of the previous version, or None for the first,
      "created_at": integer milliseconds,
      "sig":        hex Ed25519 signature over encode(record without "sig"),
    }

The record CID is ``canonical.cid(record)`` over the whole signed record, as in
LIGHTNODE.md; ``prev`` points at that CID. Rulesets and packages contain floats,
which canonical CBOR forbids, so the payload rides as the same canonical JSON
bytes that :class:`~ledgerfield.p2p.node.RulesetRegistry` already hashes:
``sha256(body)`` equals the registry's existing ruleset CID.

Signing needs the optional ``cryptography`` package
(``pip install ledgerfield[p2p]``); it is imported only when used.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

from . import canonical

__all__ = [
    "NS",
    "RULESET",
    "PACKAGE",
    "Ed25519Signer",
    "RecordCheck",
    "did_key",
    "body_bytes",
    "record_body",
    "ruleset_subject",
    "package_subject",
    "sign_record",
    "ruleset_record",
    "package_record",
    "verify_record",
    "verify_chain",
]

NS = "ledgerfield:v1"
RULESET = "ledgerfield-ruleset"
PACKAGE = "ledgerfield-package"
_TYPES = frozenset({RULESET, PACKAGE})
_FIELDS = frozenset({"type", "ns", "node_id", "pubkey", "subject", "body", "prev", "created_at", "sig"})
_KEY_HEX = re.compile(r"[0-9a-f]{64}")
_SIG_HEX = re.compile(r"[0-9a-f]{128}")
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

def did_key(public_key_hex: str) -> str:
    """``did:key`` of a raw Ed25519 public key (multicodec 0xed01, base58btc)."""
    raw = b"\xed\x01" + bytes.fromhex(public_key_hex)
    number, digits = int.from_bytes(raw, "big"), ""
    while number:
        number, rest = divmod(number, 58)
        digits = _B58[rest] + digits
    return "did:key:z" + "1" * (len(raw) - len(raw.lstrip(b"\0"))) + digits


class Ed25519Signer:
    """An Ed25519 node key. Keep the seed in the vault; never gossip it."""

    def __init__(self, seed: bytes) -> None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        if not isinstance(seed, bytes) or len(seed) != 32:
            raise ValueError("Ed25519 seed must be 32 bytes")
        self._key = Ed25519PrivateKey.from_private_bytes(seed)
        self.public_hex = self._key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()

    @classmethod
    def generate(cls) -> "Ed25519Signer":
        return cls(os.urandom(32))

    @property
    def pubkey(self) -> dict[str, str]:
        return {"alg": "ed25519", "key": self.public_hex}

    @property
    def node_id(self) -> str:
        return did_key(self.public_hex)

    def sign(self, message: bytes) -> str:
        return self._key.sign(message).hex()


def _verify_ed25519(public_key_hex: str, message: bytes, signature_hex: str) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex)).verify(
            bytes.fromhex(signature_hex), message
        )
    except (InvalidSignature, ValueError):
        return False
    return True


# ---------------------------------------------------------------------------
# Bodies and subjects
# ---------------------------------------------------------------------------

def body_bytes(obj: dict) -> bytes:
    """Canonical JSON bytes, the same bytes RulesetRegistry hashes for its CID."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def record_body(record: dict) -> dict:
    """The ruleset or package dict carried by ``record``."""
    return json.loads(record["body"].decode("utf-8"))


def ruleset_subject(ruleset: dict) -> str:
    """``"{jurisdiction}/{year}"`` taken verbatim from the body.

    Older bundled rulesets spell the year as ``fiscal_year`` or
    ``effective_year`` and some name the country instead of its ISO code;
    the subject follows the body as it is.
    """
    year = next((ruleset[k] for k in ("year", "fiscal_year", "effective_year") if ruleset.get(k) is not None), None)
    jurisdiction = ruleset["jurisdiction"]
    if not isinstance(jurisdiction, str) or not jurisdiction or year is None:
        raise ValueError("ruleset needs a jurisdiction and a year")
    return f"{jurisdiction}/{int(year)}"


def package_subject(package: dict) -> str:
    return f"{package['category']}/{package['jurisdiction']}/{package['sector']}/{int(package['fiscal_year'])}"


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------

def _signable(record: dict) -> bytes:
    return canonical.encode({k: v for k, v in record.items() if k != "sig"})


def sign_record(
    signer: Ed25519Signer,
    record_type: str,
    subject: str,
    body: dict,
    *,
    prev: Optional[str] = None,
    created_at: Optional[int] = None,
) -> dict:
    """Build and sign one record. ``prev`` is the CID of the version it replaces."""
    if record_type not in _TYPES:
        raise ValueError(f"unknown record type: {record_type!r}")
    record: dict[str, Any] = {
        "type": record_type,
        "ns": NS,
        "node_id": signer.node_id,
        "pubkey": signer.pubkey,
        "subject": subject,
        "body": body_bytes(body),
        "prev": prev,
        "created_at": int(time.time() * 1000) if created_at is None else created_at,
    }
    record["sig"] = signer.sign(_signable(record))
    return record


def ruleset_record(signer: Ed25519Signer, ruleset: dict, **kwargs: Any) -> dict:
    """Signed record for a tax ruleset dict (``rulesets/{CC}_{year}.json``)."""
    return sign_record(signer, RULESET, ruleset_subject(ruleset), ruleset, **kwargs)


def package_record(signer: Ed25519Signer, package: Any, **kwargs: Any) -> dict:
    """Signed record for a market ``DataPackage`` (or its ``to_dict()``)."""
    body = package.to_dict() if hasattr(package, "to_dict") else dict(package)
    return sign_record(signer, PACKAGE, package_subject(body), body, **kwargs)


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RecordCheck:
    """Verdict with the first failed gate as ``reason``; falsy when not ok."""

    ok: bool
    reason: str
    index: Optional[int] = None

    def __bool__(self) -> bool:
        return self.ok


_OK = RecordCheck(True, "ok")


def _fail(reason: str, index: Optional[int] = None) -> RecordCheck:
    return RecordCheck(False, reason, index)


def _check_body(record: dict) -> RecordCheck:
    try:
        body = record_body(record)
    except (UnicodeDecodeError, ValueError):
        return _fail("bad-body")
    if not isinstance(body, dict):
        return _fail("bad-body")
    try:
        subject = ruleset_subject(body) if record["type"] == RULESET else package_subject(body)
    except (KeyError, TypeError, ValueError):
        return _fail("bad-body")
    if subject != record["subject"]:
        return _fail("subject-mismatch")
    if record["type"] == PACKAGE:
        from ledgerfield.market.dataset import _cid as package_cid

        payload = {k: body.get(k) for k in ("category", "jurisdiction", "sector", "fiscal_year", "stats")}
        if body.get("package_id") != package_cid(payload):
            return _fail("package-id-mismatch")
    return _OK


def verify_record(record: Any, expected_cid: Optional[str] = None) -> RecordCheck:
    """Check one record: shape, identity, CID, signature, then body.

    Never raises on hostile input. ``expected_cid`` is the CID the record was
    fetched or announced under; a mismatch means the bytes were swapped.
    """
    if not isinstance(record, dict):
        return _fail("not-a-dict")
    if set(record) != _FIELDS:
        return _fail("bad-fields")
    if record["ns"] != NS:
        return _fail("bad-namespace")
    if record["type"] not in _TYPES:
        return _fail("unknown-type")
    pubkey = record["pubkey"]
    if not isinstance(pubkey, dict) or set(pubkey) != {"alg", "key"} or pubkey["alg"] != "ed25519" \
            or not isinstance(pubkey["key"], str) or not _KEY_HEX.fullmatch(pubkey["key"]):
        return _fail("bad-pubkey")
    if record["node_id"] != did_key(pubkey["key"]):
        return _fail("node-id-mismatch")
    prev = record["prev"]
    if not isinstance(record["subject"], str) or not record["subject"] \
            or not isinstance(record["body"], bytes) \
            or not (prev is None or (isinstance(prev, str) and prev)) \
            or type(record["created_at"]) is not int or record["created_at"] < 0 \
            or not isinstance(record["sig"], str) or not _SIG_HEX.fullmatch(record["sig"]):
        return _fail("bad-shape")
    try:
        record_cid = canonical.cid(record)
        signable = _signable(record)
    except canonical.CanonicalError:
        return _fail("non-canonical")
    if expected_cid is not None and record_cid != expected_cid:
        return _fail("cid-mismatch")
    if not _verify_ed25519(pubkey["key"], signable, record["sig"]):
        return _fail("bad-signature")
    try:
        return _check_body(record)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        # A validly signed but hostile body (e.g. year=Infinity, deep nesting).
        return _fail("bad-body")


def verify_chain(records: list) -> RecordCheck:
    """Check a version chain, oldest first, rooted at a record with ``prev=None``.

    Every record must verify on its own; each ``prev`` must be the CID of the
    record before it; the signing key, type and subject must stay the same, so
    no other key can extend the series; ``created_at`` must strictly increase.
    """
    if not records:
        return _fail("empty-chain")
    for i, record in enumerate(records):
        check = verify_record(record)
        if not check:
            return _fail(check.reason, i)
        if i == 0:
            if record["prev"] is not None:
                return _fail("unrooted-chain", 0)
            continue
        before = records[i - 1]
        if record["prev"] != canonical.cid(before):
            return _fail("broken-link", i)
        if record["node_id"] != before["node_id"]:
            return _fail("author-changed", i)
        if (record["type"], record["subject"]) != (before["type"], before["subject"]):
            return _fail("series-changed", i)
        if record["created_at"] <= before["created_at"]:
            return _fail("time-not-increasing", i)
    return _OK
