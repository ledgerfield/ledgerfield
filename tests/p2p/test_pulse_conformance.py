"""Pulse's cross-client conformance vectors against ledgerfield's canonical port.

Knitweb/pulse keeps one versioned vector set in ``spec/vectors/`` (Knitweb/pulse#437). CI fetches
one version of it, pinned by pulse commit SHA and by the sha256 of each file, into the directory
named by ``PULSE_VECTORS_DIR`` (see ``.github/workflows/ci.yml``). A released version never
changes, so moving the pin to a later commit only moves the SHA.

ledgerfield runs the part of the set it implements:

* ``canonical.json``: ``encode``, ``encode_reject``, ``decode_reject``;
* ``cid.json``: ``cid_of_bytes``;
* ``node_records.json``: the Ed25519 records, whose signature is over ``canonical.encode`` of the
  record without ``sig``, which is how ledgerfield signs its own records.

The rest needs secp256k1 (signatures, attestations, votes), which ledgerfield does not implement, or
is pulse-internal.

Locally the tests are skipped without the directory; in CI ``PULSE_VECTORS_REQUIRED=1`` makes a
missing or empty set a failure.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from ledgerfield.p2p import canonical

_DIR = os.environ.get("PULSE_VECTORS_DIR")
_REQUIRED = os.environ.get("PULSE_VECTORS_REQUIRED") == "1"

if not _DIR:
    if _REQUIRED:
        raise RuntimeError("PULSE_VECTORS_REQUIRED=1 but PULSE_VECTORS_DIR is not set")
    pytest.skip("PULSE_VECTORS_DIR not set: pulse conformance vectors not fetched", allow_module_level=True)

VECTORS = Path(_DIR)
MANIFEST = json.loads((VECTORS / "manifest.json").read_text())
# This runner has none of the optional capabilities to skip: it runs every case of its ops.
UNSUPPORTED: set[str] = set()


def _suite(name: str) -> list[dict]:
    return json.loads((VECTORS / name).read_text())["cases"]


def untag(value):
    if isinstance(value, list):
        return [untag(item) for item in value]
    if isinstance(value, dict):
        if len(value) == 1:
            ((tag, body),) = value.items()
            if tag == "$bytes":
                return bytes.fromhex(body)
            if tag == "$int":
                return int(body)
            if tag == "$utf16":
                return bytes.fromhex(body).decode("utf-16-be", "surrogatepass")
            if tag == "$float":
                return float(body)
            if tag == "$map":
                return {untag(k): untag(v) for k, v in body}
        return {k: untag(v) for k, v in value.items()}
    return value


CANONICAL = [c for c in _suite("canonical.json") if c["op"] in {"encode", "encode_reject", "decode_reject"}]
CIDS = _suite("cid.json")
ED25519_RECORDS = [c for c in _suite("node_records.json") if c["alg"] == "ed25519"]


USED = ("canonical.json", "cid.json", "node_records.json")


def test_the_fetched_files_are_the_ones_the_manifest_describes():
    assert MANIFEST["version"] == 1
    for name in USED:
        entry = MANIFEST["files"][name]
        assert hashlib.sha256((VECTORS / name).read_bytes()).hexdigest() == entry["sha256"], name
        assert len(_suite(name)) == entry["cases"], name
    # a regression to an empty or truncated fetch must not pass silently
    assert len(CANONICAL) >= 200 and len(CIDS) >= 10 and len(ED25519_RECORDS) >= 4


@pytest.mark.parametrize("case", CANONICAL, ids=lambda c: c["id"])
def test_canonical(case):
    assert not set(case.get("requires", [])) & UNSUPPORTED
    if case["op"] == "encode":
        value, body = untag(case["value"]), bytes.fromhex(case["cbor"])
        assert canonical.encode(value) == body
        assert canonical.cid(value) == case["cid"]
        assert canonical.decode(body) == value
    elif case["op"] == "encode_reject":
        with pytest.raises(canonical.CanonicalError):
            canonical.encode(untag(case["value"]))
    else:
        with pytest.raises(canonical.CanonicalError):
            canonical.decode(bytes.fromhex(case["cbor"]))


@pytest.mark.parametrize("case", CIDS, ids=lambda c: c["id"])
def test_cid_of_bytes(case):
    assert canonical.cid_of_bytes(bytes.fromhex(case["bytes"])) == case["cid"]


@pytest.mark.parametrize("case", ED25519_RECORDS, ids=lambda c: c["id"])
def test_ed25519_node_record_signature_over_canonical_bytes(case):
    pytest.importorskip("cryptography")
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from ledgerfield.p2p.records import did_key

    record = untag(case["record"])
    assert canonical.cid(record) == case["cid"]
    body = {k: v for k, v in record.items() if k != "sig"}
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(body["pubkey"]["key"])).verify(
            bytes.fromhex(record["sig"]), canonical.encode(body))
        verdict = True
    except InvalidSignature:
        verdict = False
    assert verdict is (case["expect"] == "accept")
    if case["expect"] == "accept":
        assert did_key(body["pubkey"]["key"]) == body["node_id"]
