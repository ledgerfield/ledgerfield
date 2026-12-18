"""LedgerNode publishes on update and fetches + verifies over a relay (stub relays only)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from ledgerfield.p2p import canonical, relay  # noqa: E402
from ledgerfield.p2p.exchange import InMemoryTransport, RecordExchange  # noqa: E402
from ledgerfield.p2p.node import LedgerNode, RulesetRegistry  # noqa: E402
from ledgerfield.p2p.records import PACKAGE, RULESET, Ed25519Signer  # noqa: E402

from .test_records import _package  # noqa: E402
from .test_relay import Clock, StubRelays  # noqa: E402

RULESETS = Path(__file__).resolve().parents[2] / "src" / "ledgerfield" / "rulesets"


@pytest.fixture(scope="module")
def nl():
    reg = RulesetRegistry(str(RULESETS))
    reg.load_all()
    return reg.get("NL", 2025)


@pytest.fixture(scope="module")
def signer():
    return Ed25519Signer(bytes(range(32)))


@pytest.fixture
def stub(monkeypatch):
    """Every relay URL resolves to one in-process stub; HttpPoster is never real here."""
    stub = StubRelays(r1="up", r2="up")
    monkeypatch.setattr(relay, "HttpPoster", lambda: stub)
    return stub


def _nodes(tmp_path, signer, *, relays="http://r1", publisher=None):
    """A publishing node and a consuming node, configured only from the environment."""
    pub = LedgerNode(str(tmp_path / "pub"), "pw", signer=signer,
                     environ={"LEDGERFIELD_RELAYS": relays, "LEDGERFIELD_MAILBOX": "lf.pub"})
    con = LedgerNode(str(tmp_path / "con"), "pw", environ={
        "LEDGERFIELD_RELAYS": relays, "LEDGERFIELD_PEER": "lf.pub",
        "LEDGERFIELD_PUBLISHER": publisher or signer.node_id})
    con.transport._sleep = lambda _: pub.pump()  # the publisher serves while the consumer waits
    return pub, con


def test_single_relay_env_config_publish_then_sync_on_startup(tmp_path, stub, signer, nl):
    pub, con = _nodes(tmp_path, signer)
    assert pub.update_ruleset(nl) is not None
    assert con.rulesets.get("NL", 2025) is None
    result = con.sync_rulesets([("NL", 2025), ("DE", 2025)])
    assert result == {"NL/2025": True, "DE/2025": False}  # DE was never published
    assert con.rulesets.get("NL", 2025) == nl
    assert json.loads((tmp_path / "con" / "rulesets" / "NL_2025.json").read_text()) == nl


def test_updates_chain_with_prev_and_survive_a_restart(tmp_path, stub, signer, nl):
    pub, con = _nodes(tmp_path, signer)
    first = pub.update_ruleset(nl)
    assert pub.update_ruleset(nl) == first  # unchanged: nothing new is signed
    second = pub.update_ruleset(dict(nl, notes="v2"))
    record = pub.transport.store.fetch(second)
    assert record["prev"] == first

    restarted = LedgerNode(str(tmp_path / "pub"), "pw", signer=signer,
                           environ={"LEDGERFIELD_RELAYS": "http://r1", "LEDGERFIELD_MAILBOX": "lf.pub"})
    third = restarted.update_ruleset(dict(nl, notes="v3"))
    assert restarted.transport.store.fetch(third)["prev"] == second
    con.transport._sleep = lambda _: restarted.pump()
    assert con.sync_from_network("NL", 2025)
    assert con.rulesets.get("NL", 2025)["notes"] == "v3"
    chain, verdict = RecordExchange(con.transport).history(third)
    assert verdict and [canonical.cid(r) for r in chain] == [first, second, third]


def test_only_the_pinned_publisher_is_accepted(tmp_path, stub, signer, nl):
    pub, con = _nodes(tmp_path, signer, publisher=Ed25519Signer(bytes(range(1, 33))).node_id)
    pub.update_ruleset(nl)
    assert con.sync_from_network("NL", 2025) is False
    assert con.rulesets.get("NL", 2025) is None


def test_failover_with_two_relays_and_offline_sync_never_raises(tmp_path, stub, signer, nl):
    pub, con = _nodes(tmp_path, signer, relays="http://r1,http://r2")
    pub.update_ruleset(nl)
    stub.modes["http://r1"] = "down"
    assert con.sync_from_network("NL", 2025)
    stub.modes["http://r2"] = "down"
    con.rulesets._by_jy.clear()
    assert con.sync_from_network("NL", 2025) is False


def test_startup_sync_with_an_offline_publisher_costs_one_timeout(tmp_path, stub, signer):
    _, con = _nodes(tmp_path, signer, relays="http://r1,http://r2")
    clock = Clock()
    con.transport._clock = con.transport.pool._clock = clock
    con.transport._sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)  # nobody pumps
    result = con.sync_rulesets([("NL", 2025), ("DE", 2025), ("FR", 2025)])
    assert result == {"NL/2025": False, "DE/2025": False, "FR/2025": False}
    sends = [call for call in stub.calls if call[1:] == ("send", "lf.pub")]
    assert sorted(sends) == [("http://r1", "send", "lf.pub"), ("http://r2", "send", "lf.pub")]


def test_package_update_is_published(tmp_path, stub, signer):
    pub, con = _nodes(tmp_path, signer)
    package = _package()
    cid = pub.publish_package(package)
    record = RecordExchange(con.transport).latest(PACKAGE, "salary_benchmarks/NL/tech/2025", signer.node_id)
    assert record is not None and canonical.cid(record) == cid


def test_without_transport_or_signer_the_node_only_stores(tmp_path, nl, signer):
    offline = LedgerNode(str(tmp_path / "a"), "pw", environ={})
    assert offline.transport is None
    assert offline.update_ruleset(nl) is None
    assert offline.rulesets.get("NL", 2025) == nl
    assert offline.sync_from_network("NL", 2025) is False
    assert offline.pump() == 0

    net = InMemoryTransport()
    reader = LedgerNode(str(tmp_path / "b"), "pw", transport=net, environ={})
    assert reader.update_ruleset(nl) is None  # no signer: nothing published
    writer = LedgerNode(str(tmp_path / "c"), "pw", transport=net, signer=signer, environ={})
    cid = writer.update_ruleset(nl)
    assert net.fetch(cid) is not None
    reader.publisher = signer.node_id
    assert reader.sync_rulesets()["NL/2025"] is True
