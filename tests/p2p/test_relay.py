"""Records over the pulse mailbox relay, against in-process stub relays only.

``StubRelays`` keeps the ``api/relay`` send/fetch contract (fetch drains) per
base URL. A relay is ``up``, ``down`` (every call fails, like HTTP 500),
``hung`` (accepts frames, delivers nothing) or ``refuse`` (``{"ok": false}``,
like a full mailbox). The serving node answers when the asking node waits:
the asker's ``sleep`` runs the server's ``pump`` and moves a fake clock.
"""
from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from ledgerfield.p2p import canonical  # noqa: E402
from ledgerfield.p2p.exchange import RecordExchange  # noqa: E402
from ledgerfield.p2p.node import RulesetRegistry  # noqa: E402
from ledgerfield.p2p.records import RULESET, Ed25519Signer, ruleset_record  # noqa: E402
from ledgerfield.p2p.relay import (  # noqa: E402
    BACKOFF_S,
    MAX_FRAME_BYTES,
    RelayError,
    RelayPool,
    RelayTransport,
    read_frame,
    relay_transport_from_env,
    write_frame,
)

RULESETS = Path(__file__).resolve().parents[2] / "src" / "ledgerfield" / "rulesets"


class StubRelays:
    def __init__(self, **modes: str) -> None:
        self.modes = {f"http://{host}": mode for host, mode in modes.items()}
        self.boxes: dict[tuple[str, str], list[dict]] = {}
        self.calls: list[tuple[str, str, str]] = []  # (relay, endpoint, mailbox)

    def post(self, url: str, payload: dict) -> dict:
        base, _, endpoint = url.partition("/api/relay/")
        mode = self.modes.get(base, "up")
        self.calls.append((base, endpoint, payload["mailbox"]))
        if mode == "down":
            raise RelayError(f"relay POST {url} failed: HTTP Error 500")
        key = (base, payload["mailbox"])
        if endpoint == "send":
            if mode == "refuse":
                return {"ok": False, "error": "mailbox full"}
            if mode != "hung":
                self.boxes.setdefault(key, []).append({"rid": payload["rid"], "frame": payload["frame"]})
            return {"ok": True}
        if endpoint == "fetch":
            return {"messages": self.boxes.pop(key, [])}
        raise AssertionError(f"unexpected relay url {url}")

    def inject(self, base: str, mailbox: str, frame: bytes) -> None:
        self.boxes.setdefault((f"http://{base}", mailbox), []).append(
            {"rid": 1, "frame": base64.b64encode(frame).decode()})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(scope="module")
def nl():
    reg = RulesetRegistry(str(RULESETS))
    reg.load_all()
    return reg.get("NL", 2025)


@pytest.fixture(scope="module")
def publisher():
    return Ed25519Signer(bytes(range(32)))


def _pair(stub, hosts, *, server=None, timeout_s=5.0):
    """A serving transport on mailbox ``lf.srv`` and an asking one whose waits run the server."""
    clock = Clock()
    urls = [f"http://{h}" for h in hosts]
    srv = RelayTransport(RelayPool(urls, poster=stub, clock=clock), mailbox="lf.srv", clock=clock)
    serve = server or srv.pump

    def sleep(seconds):
        clock.now += seconds
        serve()

    client = RelayTransport(RelayPool(urls, poster=stub, clock=clock), mailbox="lf.cli", peer="lf.srv",
                            clock=clock, sleep=sleep, timeout_s=timeout_s)
    return srv, client, clock


# -- frames -------------------------------------------------------------------

def test_frame_round_trip_is_pulse_framing():
    frame = write_frame({"kind": "x", "n": 1})
    assert frame[:4] == len(frame[4:]).to_bytes(4, "big")
    assert frame[4:] == canonical.encode({"kind": "x", "n": 1})
    assert read_frame(frame) == {"kind": "x", "n": 1}


@pytest.mark.parametrize(
    "frame",
    [
        b"\x00\x00\x00",                                       # truncated
        b"\x00\x00\x00\x05" + canonical.encode({"a": 1}),      # length prefix does not match
        (MAX_FRAME_BYTES + 1).to_bytes(4, "big") + b"\xa0",    # over the size cap
        b"\x00\x00\x00\x02\x01\xa0",                           # a version byte: v0 only
        b"\x00\x00\x00\x01\x80",                               # payload is not a map
        b"\x00\x00\x00\x07" + bytes.fromhex("a2617a01616102"),  # keys out of order: not canonical
    ],
)
def test_read_frame_rejects_malformed_frames(frame):
    with pytest.raises(RelayError):
        read_frame(frame)


# -- publish / fetch ----------------------------------------------------------

def test_single_relay_publish_on_one_node_fetch_and_verify_on_another(nl, publisher):
    stub = StubRelays(r1="up")
    srv, client, _ = _pair(stub, ["r1"])
    record = ruleset_record(publisher, nl, created_at=1)
    cid = RecordExchange(srv).publish(record)

    got = RecordExchange(client).latest(RULESET, "NL/2025", publisher.node_id)
    assert got == record
    assert canonical.cid(got) == cid
    assert client.store.records[cid] == record  # cached once its CID checked out
    assert RecordExchange(client).fetch("bafy-unknown") is None


def test_a_version_chain_travels_and_the_newest_wins(nl, publisher):
    stub = StubRelays(r1="up")
    srv, client, _ = _pair(stub, ["r1"])
    exchange, prev = RecordExchange(srv), None
    for i in range(3):
        prev = exchange.publish(ruleset_record(publisher, dict(nl, notes=f"v{i}"), prev=prev, created_at=10 + i))
    head = RecordExchange(client).latest(RULESET, "NL/2025", publisher.node_id)
    assert canonical.cid(head) == prev
    chain, verdict = RecordExchange(client).history(prev)
    assert verdict and len(chain) == 3


def test_fails_over_to_the_next_relay_when_one_is_down(nl, publisher):
    stub = StubRelays(r1="down", r2="up")
    srv, client, _ = _pair(stub, ["r1", "r2"])
    cid = RecordExchange(srv).publish(ruleset_record(publisher, nl, created_at=1))
    assert RecordExchange(client).fetch(cid) is not None
    assert ("http://r2", "send", "lf.srv") in stub.calls


def test_a_failed_relay_is_skipped_until_its_backoff_ends(nl, publisher):
    stub = StubRelays(r1="refuse", r2="up")
    srv, client, clock = _pair(stub, ["r1", "r2"])
    cid = RecordExchange(srv).publish(ruleset_record(publisher, nl, created_at=1))
    client.fetch(cid)
    client.store.records.clear()
    stub.calls.clear()
    client.fetch(cid)
    assert ("http://r1", "send", "lf.srv") not in stub.calls  # in backoff: r2 only
    clock.now += BACKOFF_S + 1
    stub.calls.clear()
    client.store.records.clear()
    client.fetch(cid)
    assert stub.calls[0] == ("http://r1", "send", "lf.srv")  # retried first again


def test_a_hung_relay_times_out_and_the_same_frame_goes_through_the_next(nl, publisher):
    stub = StubRelays(r1="hung", r2="up")
    srv, client, _ = _pair(stub, ["r1", "r2"], timeout_s=2.0)
    sent = []
    real_post = stub.post

    def spy(url, payload):
        if url.endswith("/send") and payload["mailbox"] == "lf.srv":
            sent.append((payload["rid"], payload["frame"]))
        return real_post(url, payload)

    stub.post = spy
    cid = RecordExchange(srv).publish(ruleset_record(publisher, nl, created_at=1))
    assert client.fetch(cid) is not None
    assert len(sent) == 2 and sent[0] == sent[1]  # one rid, byte-identical copies


def test_all_relays_down_raises_relay_error():
    stub = StubRelays(r1="down", r2="down")
    _, client, _ = _pair(stub, ["r1", "r2"])
    with pytest.raises(RelayError, match="all 2 relays failed"):
        client.list("ledgerfield:v1/ledgerfield-ruleset/NL/2025")


# -- strict replies -----------------------------------------------------------

def _fake_server(stub, reply):
    """A server that answers every request on r1 with ``reply(request)``."""
    def serve():
        for message in stub.boxes.pop(("http://r1", "lf.srv"), []):
            request = read_frame(base64.b64decode(message["frame"]))
            for frame in reply(request):
                stub.inject("r1", request["_relay_reply_to"], frame)
    return serve


def test_reply_with_an_extra_field_is_rejected():
    stub = StubRelays(r1="up")
    serve = _fake_server(stub, lambda q: [write_frame(
        {"kind": "ledgerfield-cids", "cids": [], "extra": 1, "_relay_rid": q["_relay_rid"]})])
    _, client, _ = _pair(stub, ["r1"], server=serve)
    with pytest.raises(RelayError, match="unexpected reply"):
        client.list("t")


def test_non_canonical_or_wrong_rid_replies_are_dropped_and_time_out():
    stub = StubRelays(r1="up")

    def bad(q):
        rid = q["_relay_rid"]
        wrong_rid = write_frame({"kind": "ledgerfield-cids", "cids": [], "_relay_rid": rid ^ 1})
        # The right reply, but its keys out of canonical order ("kind" before "cids").
        pairs = [("kind", "ledgerfield-cids"), ("cids", []), ("_relay_rid", rid)]
        payload = b"\xa3" + b"".join(canonical.encode(k) + canonical.encode(v) for k, v in pairs)
        return [wrong_rid, len(payload).to_bytes(4, "big") + payload]

    _, client, _ = _pair(stub, ["r1"], server=_fake_server(stub, bad), timeout_s=1.0)
    with pytest.raises(RelayError, match="no reply"):
        client.list("t")


def test_record_with_an_extra_field_fails_verification(nl, publisher):
    stub = StubRelays(r1="up")
    record = ruleset_record(publisher, nl, created_at=1)
    cid = canonical.cid(record)
    serve = _fake_server(stub, lambda q: [write_frame(
        {"kind": "ledgerfield-record", "record": dict(record, extra=1), "_relay_rid": q["_relay_rid"]})])
    _, client, _ = _pair(stub, ["r1"], server=serve)
    assert RecordExchange(client).fetch(cid) is None
    assert cid not in client.store.records


def test_server_answers_bad_and_unknown_requests_with_pulse_errors():
    stub = StubRelays(r1="up")
    srv, _, _ = _pair(stub, ["r1"])
    for request, code in [({"kind": "ledgerfield-get", "cid": "x", "more": 1}, "bad-request"),
                          ({"kind": "feed-request"}, "unknown-kind")]:
        stub.inject("r1", "lf.srv", write_frame(dict(request, _relay_rid=7, _relay_reply_to="lf.cli")))
        assert srv.pump() == 1
        reply = read_frame(base64.b64decode(stub.boxes.pop(("http://r1", "lf.cli"))[0]["frame"]))
        assert reply["kind"] == "error" and reply["code"] == code and reply["_relay_rid"] == 7


# -- configuration ------------------------------------------------------------

def test_env_config_with_a_single_relay():
    assert relay_transport_from_env({}) is None
    transport = relay_transport_from_env({"LEDGERFIELD_RELAYS": "https://5mart.ml/api/relay/",
                                          "LEDGERFIELD_MAILBOX": "lf.node", "LEDGERFIELD_PEER": "lf.pub"})
    assert transport.pool.urls == ["https://5mart.ml"]
    assert (transport.mailbox, transport.peer) == ("lf.node", "lf.pub")
    many = relay_transport_from_env({"LEDGERFIELD_RELAYS": "https://a.example, https://b.example/"})
    assert many.pool.urls == ["https://a.example", "https://b.example"] and many.peer is None
    with pytest.raises(ValueError):
        relay_transport_from_env({"LEDGERFIELD_RELAYS": "https://a.example", "LEDGERFIELD_PEER": "a/b"})
    with pytest.raises(ValueError):
        relay_transport_from_env({"LEDGERFIELD_RELAYS": "ftp://a.example"})


# -- real HTTP, loopback only -------------------------------------------------

class _LoopbackRelay(BaseHTTPRequestHandler):
    boxes: dict[str, list[dict]] = {}
    lock = threading.Lock()

    def do_POST(self):  # noqa: N802
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.lock:
            if self.path == "/api/relay/send":
                self.boxes.setdefault(payload["mailbox"], []).append({"rid": payload["rid"], "frame": payload["frame"]})
                out = {"ok": True}
            elif self.path == "/api/relay/fetch":
                out = {"messages": self.boxes.pop(payload["mailbox"], [])}
            else:
                self.send_error(404)
                return
        body = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_http_poster_against_a_loopback_stub_relay(nl, publisher):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackRelay)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/api/relay/"
        srv = relay_transport_from_env({"LEDGERFIELD_RELAYS": url, "LEDGERFIELD_MAILBOX": "lf.srv"})
        client = relay_transport_from_env({"LEDGERFIELD_RELAYS": url, "LEDGERFIELD_PEER": "lf.srv"},
                                          sleep=lambda _: srv.pump(), timeout_s=5.0)
        cid = RecordExchange(srv).publish(ruleset_record(publisher, nl, created_at=1))
        assert RecordExchange(client).latest(RULESET, "NL/2025", publisher.node_id)["sig"]
        assert canonical.cid(client.fetch(cid)) == cid
    finally:
        server.shutdown()
        server.server_close()
