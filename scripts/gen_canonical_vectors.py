"""Generate golden canonical-CBOR vectors from a knitweb/pulse checkout.

Usage: python scripts/gen_canonical_vectors.py PULSE_DIR > tests/p2p/canonical_vectors.json

Loads pulse's own ``src/knitweb/core/canonical.py`` by file path (not via the
``knitweb`` package), so the expected bytes and CIDs come from pulse, never
from ledgerfield's port. The signed-record vector uses the RFC 8032 test-1
Ed25519 key and needs ``cryptography``.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

RFC8032_SEED = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
RFC8032_PUB = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
# did:key of RFC8032_PUB, as Knitweb/bt bt.descriptor.did_key computes it.
RFC8032_DID = "did:key:z6MktwupdmLXVVqTzCw4i46r4uGyosGXRnR3XjN4Zq7oMMsw"

VALUES = {
    "int_0": 0, "int_1": 1, "int_23": 23, "int_24": 24, "int_255": 255, "int_256": 256,
    "int_65535": 65535, "int_65536": 65536, "int_2p32m1": 2**32 - 1, "int_2p32": 2**32,
    "int_2p64m1": 2**64 - 1, "neg_1": -1, "neg_24": -24, "neg_25": -25, "neg_256": -256,
    "neg_257": -257, "neg_2p64": -(2**64),
    "text_empty": "", "text_a": "a", "text_ietf": "IETF", "text_u_umlaut": "\u00fc",
    "text_euro": "\u20ac", "text_cjk": "\u65e5\u672c", "text_emoji": "\U0001F600",
    "text_24": "x" * 24, "text_256": "y" * 256,
    "bytes_empty": b"", "bytes_012": b"\x00\x01\x02", "bytes_ff24": b"\xff" * 24,
    "true": True, "false": False, "null": None,
    "list_empty": [], "list_nested": [1, [2, 3]], "list_24": list(range(24)),
    "map_empty": {}, "map_len_order": {"z": 1, "aa": 2, "b": 3},
    "map_case_unicode": {"a": 1, "B": 2, "\u00e9": 3, "ab": 4},
    "map_nested": {"x": {"y": [None, True, "s"]}, "n": -7, "b": b"\x10"},
}

BODY = {
    "kind": "tax-ruleset",
    "jurisdiction": "XX",
    "year": 2025,
    "parameters": {"cit": {"rate": 0.19, "threshold": 200000}},
    "notes": "\u20ac \u00fc",
}


def tag(value):
    if isinstance(value, bytes):
        return {"$bytes": value.hex()}
    if isinstance(value, list):
        return [tag(item) for item in value]
    if isinstance(value, dict):
        return {k: tag(v) for k, v in value.items()}
    return value


def main(pulse_dir: str) -> None:
    path = Path(pulse_dir) / "src" / "knitweb" / "core" / "canonical.py"
    spec = importlib.util.spec_from_file_location("pulse_canonical", path)
    pulse = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pulse)
    sha = subprocess.run(["git", "-C", pulse_dir, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()

    vectors = [
        {"name": name, "value": tag(value), "hex": pulse.encode(value).hex(), "cid": pulse.cid(value)}
        for name, value in VALUES.items()
    ]

    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(RFC8032_SEED))
    body = json.dumps(BODY, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    record = {
        "type": "ledgerfield-ruleset", "ns": "ledgerfield:v1", "node_id": RFC8032_DID,
        "pubkey": {"alg": "ed25519", "key": RFC8032_PUB}, "subject": "XX/2025",
        "body": body, "prev": None, "created_at": 1766016000000,
    }
    record["sig"] = key.sign(pulse.encode(record)).hex()
    second = dict(record, prev=pulse.cid(record), created_at=1766016000001)
    del second["sig"]
    second["sig"] = key.sign(pulse.encode(second)).hex()

    out = {
        "pulse_commit": sha,
        "vectors": vectors,
        "record": {
            "seed": RFC8032_SEED, "body": BODY,
            "chain": [{"record": tag(r), "hex": pulse.encode(r).hex(), "cid": pulse.cid(r)} for r in (record, second)],
        },
    }
    json.dump(out, sys.stdout, indent=1, ensure_ascii=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main(sys.argv[1])
