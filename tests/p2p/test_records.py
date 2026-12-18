"""Signed ruleset/package records: verifier gates and the prev chain."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from ledgerfield.market import K_MIN, Aggregator, DataCategory, build_package  # noqa: E402
from ledgerfield.p2p import canonical  # noqa: E402
from ledgerfield.p2p.node import RulesetRegistry  # noqa: E402
from ledgerfield.p2p.records import (  # noqa: E402
    PACKAGE,
    RULESET,
    Ed25519Signer,
    package_record,
    record_body,
    ruleset_record,
    sign_record,
    verify_chain,
    verify_record,
)

RULESETS = Path(__file__).resolve().parents[2] / "src" / "ledgerfield" / "rulesets"


@pytest.fixture(scope="module")
def registry():
    reg = RulesetRegistry(str(RULESETS))
    reg.load_all()
    return reg


@pytest.fixture(scope="module")
def signer():
    return Ed25519Signer(bytes(range(32)))


@pytest.fixture(scope="module")
def other():
    return Ed25519Signer(bytes(range(1, 33)))


def _package():
    agg = Aggregator()
    for i in range(K_MIN):
        agg.contribute(f"node_{i}", DataCategory.SALARY_BENCHMARKS, "NL", "tech", 2025, 50_000.5 + i * 1000)
    return build_package(agg, DataCategory.SALARY_BENCHMARKS, "NL", "tech", 2025, price_tokens=12.5)


def test_ruleset_record_verifies_and_keeps_registry_cid(registry, signer):
    nl = registry.get("NL", 2025)
    record = ruleset_record(signer, nl, created_at=1)
    assert verify_record(record)
    assert verify_record(record, expected_cid=canonical.cid(record))
    assert record["subject"] == "NL/2025"
    assert record["node_id"].startswith("did:key:z6Mk")
    assert record_body(record) == nl
    # The float-carrying body is the same canonical JSON the registry hashes.
    assert hashlib.sha256(record["body"]).hexdigest() == registry.cid_for("NL", 2025)


def test_every_bundled_ruleset_signs_and_verifies(signer):
    files = sorted(RULESETS.glob("*_2025.json"))
    assert len(files) >= 20
    for path in files:
        ruleset = json.loads(path.read_text(encoding="utf-8"))
        record = ruleset_record(signer, ruleset, created_at=1)
        assert verify_record(record), path.name
        assert record["subject"] == path.stem.replace("_", "/")


def test_signing_is_deterministic(registry, signer):
    nl = registry.get("NL", 2025)
    assert ruleset_record(signer, nl, created_at=5) == ruleset_record(signer, nl, created_at=5)


def test_tampered_body_fails(registry, signer):
    record = ruleset_record(signer, registry.get("NL", 2025), created_at=1)
    cid = canonical.cid(record)
    record["body"] = record["body"].replace(b"0.19", b"0.09")
    assert verify_record(record).reason == "bad-signature"
    assert verify_record(record, expected_cid=cid).reason == "cid-mismatch"


def test_foreign_key_and_identity_checks(registry, signer, other):
    record = ruleset_record(signer, registry.get("NL", 2025), created_at=1)
    swapped = dict(record, pubkey=other.pubkey)
    assert verify_record(swapped).reason == "node-id-mismatch"
    swapped["node_id"] = other.node_id
    assert verify_record(swapped).reason == "bad-signature"
    assert verify_record(dict(record, sig="00" * 64)).reason == "bad-signature"


def test_signed_lie_about_subject_is_caught(registry, signer):
    record = sign_record(signer, RULESET, "DE/2025", registry.get("NL", 2025), created_at=1)
    assert verify_record(record).reason == "subject-mismatch"


@pytest.mark.parametrize(
    "mutate, reason",
    [
        (lambda r: [], "not-a-dict"),
        (lambda r: dict(r, extra=1), "bad-fields"),
        (lambda r: {k: v for k, v in r.items() if k != "prev"}, "bad-fields"),
        (lambda r: dict(r, ns="other:v1"), "bad-namespace"),
        (lambda r: dict(r, type="ledgerfield-x"), "unknown-type"),
        (lambda r: dict(r, pubkey={"alg": "secp256k1", "key": r["pubkey"]["key"]}), "bad-pubkey"),
        (lambda r: dict(r, pubkey={"alg": "ed25519", "key": r["pubkey"]["key"].upper()}), "bad-pubkey"),
        (lambda r: dict(r, created_at=1.5), "bad-shape"),
        (lambda r: dict(r, created_at=True), "bad-shape"),
        (lambda r: dict(r, body="text"), "bad-shape"),
        (lambda r: dict(r, prev=""), "bad-shape"),
        (lambda r: dict(r, sig="zz"), "bad-shape"),
        (lambda r: dict(r, subject=""), "bad-shape"),
    ],
)
def test_malformed_records_are_rejected_without_raising(registry, signer, mutate, reason):
    record = ruleset_record(signer, registry.get("NL", 2025), created_at=1)
    assert verify_record(mutate(record)).reason == reason


def test_non_json_body_is_bad_body(signer):
    record = sign_record(signer, RULESET, "NL/2025", {"jurisdiction": "NL", "year": 2025}, created_at=1)
    record["body"] = b"\xff not json"
    record["sig"] = signer.sign(canonical.encode({k: v for k, v in record.items() if k != "sig"}))
    assert verify_record(record).reason == "bad-body"


def test_package_record_verifies_and_rechecks_package_id(signer):
    package = _package()
    record = package_record(signer, package, created_at=1)
    assert verify_record(record)
    assert record["type"] == PACKAGE
    assert record["subject"] == "salary_benchmarks/NL/tech/2025"
    assert record_body(record)["package_id"] == package.package_id

    body = package.to_dict()
    body["stats"]["mean"] = 1.0  # stats no longer match the package_id
    forged = package_record(signer, body, created_at=1)
    assert verify_record(forged).reason == "package-id-mismatch"


def _series(signer, registry, n=3):
    nl = registry.get("NL", 2025)
    chain, prev = [], None
    for i in range(n):
        record = ruleset_record(signer, dict(nl, notes=f"v{i}"), prev=prev, created_at=1000 + i)
        chain.append(record)
        prev = canonical.cid(record)
    return chain


def test_chain_verifies(registry, signer):
    assert verify_chain(_series(signer, registry))


def test_chain_failures(registry, signer, other):
    v0, v1, v2 = _series(signer, registry)
    nl, pt = registry.get("NL", 2025), registry.get("PT", 2025)

    assert verify_chain([]).reason == "empty-chain"
    check = verify_chain([v1, v2])
    assert (check.reason, check.index) == ("unrooted-chain", 0)
    assert verify_chain([v0, v2]).reason == "broken-link"

    hijack = ruleset_record(other, nl, prev=canonical.cid(v0), created_at=2000)
    check = verify_chain([v0, hijack])
    assert (check.reason, check.index) == ("author-changed", 1)

    other_series = ruleset_record(signer, pt, prev=canonical.cid(v0), created_at=2000)
    assert verify_chain([v0, other_series]).reason == "series-changed"

    same_time = ruleset_record(signer, nl, prev=canonical.cid(v0), created_at=v0["created_at"])
    assert verify_chain([v0, same_time]).reason == "time-not-increasing"

    broken = dict(v1, sig="00" * 64)
    check = verify_chain([v0, broken])
    assert (check.reason, check.index) == ("bad-signature", 1)


def test_ruleset_without_year_is_bad_body(signer):
    record = sign_record(signer, RULESET, "NL/2025", {"jurisdiction": "NL", "year": 2025}, created_at=1)
    record["body"] = b'{"jurisdiction":"NL"}'
    record["sig"] = signer.sign(canonical.encode({k: v for k, v in record.items() if k != "sig"}))
    assert verify_record(record).reason == "bad-body"


@pytest.mark.parametrize(
    "body",
    [
        b'{"jurisdiction":"NL","year":Infinity}',  # int(inf) -> OverflowError
        b"[" * 100_000 + b"]" * 100_000,  # json recursion limit
    ],
    ids=["infinite-year", "deep-nesting"],
)
def test_signed_hostile_body_is_bad_body_not_an_exception(signer, body):
    record = sign_record(signer, RULESET, "NL/2025", {"jurisdiction": "NL", "year": 2025}, created_at=1)
    record["body"] = body
    record["sig"] = signer.sign(canonical.encode({k: v for k, v in record.items() if k != "sig"}))
    assert verify_record(record).reason == "bad-body"


def test_records_over_the_size_cap_are_refused(registry, signer):
    from ledgerfield.p2p.records import MAX_RECORD_BYTES

    big = dict(registry.get("NL", 2025), notes="x" * MAX_RECORD_BYTES)
    assert verify_record(ruleset_record(signer, big, created_at=1)).reason == "too-large"
