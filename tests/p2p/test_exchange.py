"""Publish/fetch over the in-memory fake transport."""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from ledgerfield.p2p import canonical  # noqa: E402
from ledgerfield.p2p.exchange import InMemoryTransport, RecordExchange, topic_for  # noqa: E402
from ledgerfield.p2p.node import RulesetRegistry  # noqa: E402
from ledgerfield.p2p.records import RULESET, Ed25519Signer, record_body, ruleset_record  # noqa: E402

RULESETS = Path(__file__).resolve().parents[2] / "src" / "ledgerfield" / "rulesets"


@pytest.fixture(scope="module")
def nl():
    reg = RulesetRegistry(str(RULESETS))
    reg.load_all()
    return reg.get("NL", 2025)


@pytest.fixture(scope="module")
def publisher():
    return Ed25519Signer(bytes(range(32)))


@pytest.fixture(scope="module")
def stranger():
    return Ed25519Signer(bytes(range(1, 33)))


def _publish_series(exchange, signer, nl, n=3):
    cids, prev = [], None
    for i in range(n):
        prev = exchange.publish(ruleset_record(signer, dict(nl, notes=f"v{i}"), prev=prev, created_at=1000 + i))
        cids.append(prev)
    return cids


def test_publish_on_one_node_fetch_on_another(nl, publisher):
    net = InMemoryTransport()
    alice, bob = RecordExchange(net), RecordExchange(net)
    record = ruleset_record(publisher, nl, created_at=1)
    cid = alice.publish(record)
    assert cid == canonical.cid(record)
    assert net.list(topic_for(RULESET, "NL/2025")) == [cid]
    assert bob.fetch(cid) == record
    assert record_body(bob.fetch(cid)) == nl
    assert bob.fetch("bafy-unknown") is None


def test_publish_refuses_invalid_records(nl, publisher):
    record = ruleset_record(publisher, nl, created_at=1)
    with pytest.raises(ValueError, match="bad-signature"):
        RecordExchange(InMemoryTransport()).publish(dict(record, sig="00" * 64))


def test_fetch_rejects_tampered_or_swapped_records(nl, publisher):
    net = InMemoryTransport()
    exchange = RecordExchange(net)
    a = exchange.publish(ruleset_record(publisher, nl, created_at=1))
    b = exchange.publish(ruleset_record(publisher, nl, created_at=2))
    net.records[a], net.records[b] = net.records[b], net.records[a]
    assert exchange.fetch(a) is None and exchange.fetch(b) is None
    net.records[a] = dict(net.records[b], body=b"{}")
    assert exchange.fetch(a) is None


def test_history_walks_prev_links(nl, publisher):
    net = InMemoryTransport()
    exchange = RecordExchange(net)
    cids = _publish_series(exchange, publisher, nl)
    chain, check = exchange.history(cids[-1])
    assert check and [canonical.cid(r) for r in chain] == cids

    _, check = exchange.history("bafy-unknown")
    assert check.reason == "missing-record"
    del net.records[cids[0]]
    chain, check = exchange.history(cids[-1])
    assert check.reason == "missing-prev" and len(chain) == 2


def test_history_is_bounded(nl, publisher):
    exchange = RecordExchange(InMemoryTransport(), max_history=2)
    cids = _publish_series(exchange, publisher, nl)
    assert exchange.history(cids[-1])[1].reason == "history-too-long"


def test_latest_pins_the_publisher_key(nl, publisher, stranger):
    net = InMemoryTransport()
    exchange = RecordExchange(net)
    cids = _publish_series(exchange, publisher, nl)
    # A stranger appends a newer "version" to the same topic, chained onto ours.
    exchange.publish(ruleset_record(stranger, dict(nl, notes="forged"), prev=cids[-1], created_at=9999))

    head = exchange.latest(RULESET, "NL/2025", publisher.node_id)
    assert canonical.cid(head) == cids[-1]
    assert exchange.latest(RULESET, "NL/2025", stranger.node_id) is None
    assert exchange.latest(RULESET, "DE/2025", publisher.node_id) is None


def test_latest_skips_a_head_whose_history_has_not_arrived(nl, publisher):
    net = InMemoryTransport()
    exchange = RecordExchange(net)
    cids = _publish_series(exchange, publisher, nl, n=2)
    orphan = ruleset_record(publisher, dict(nl, notes="v3"), prev="bafy-not-yet-gossiped", created_at=5000)
    exchange.publish(orphan)
    head = exchange.latest(RULESET, "NL/2025", publisher.node_id)
    assert canonical.cid(head) == cids[-1]
