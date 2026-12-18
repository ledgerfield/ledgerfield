"""Records over the Knitweb/pulse mailbox relay, behind the ``Transport`` protocol.

Speaks the relay HTTP API of ``knitweb/pulse`` (``src/knitweb/p2p/relay.py``,
``deploy/5mart/api/relay``)::

    POST {base}/api/relay/send   {"mailbox", "rid", "frame": base64}  -> {"ok": true}
    POST {base}/api/relay/fetch  {"mailbox", "wait"}  -> {"messages": [{"rid", "frame"}]}

A frame is pulse's wire framing: a 4-byte big-endian length, then the canonical
CBOR of one map (wire version 0, no version byte). As in pulse's
``RelayTransport.dial``, a request carries ``_relay_rid`` and
``_relay_reply_to``, and the reply carries the same ``_relay_rid``.

``fetch`` drains a mailbox and queued frames expire after an hour, so a relay
forwards records but does not store them. A node therefore keeps what it
publishes and answers requests on its own mailbox (:meth:`RelayTransport.pump`);
other nodes ``fetch`` and ``list`` from that mailbox, their ``peer``:

    {"kind": "ledgerfield-get",  "cid": str}    -> {"kind": "ledgerfield-record", "record": map | None}
    {"kind": "ledgerfield-list", "topic": str}  -> {"kind": "ledgerfield-cids", "cids": [str]}
    anything else                               -> {"kind": "error", "code", "message"}

Every frame is decoded strictly (re-encoding must give the received bytes back),
messages must have exactly the expected keys, and frames are capped at pulse's
8 MiB. :class:`RelayPool` tries its relays in order, healthy ones first, and
skips a relay that failed for :data:`BACKOFF_S` seconds, like pulse's
``RelayPool`` with a fanout of one.

Configuration from the environment (:func:`relay_transport_from_env`):

* ``LEDGERFIELD_RELAYS``: comma-separated relay base URLs; one URL works.
  ``https://5mart.ml`` and ``https://5mart.ml/api/relay/`` mean the same relay.
* ``LEDGERFIELD_MAILBOX``: this node's mailbox; random if unset. A node that
  serves records needs a fixed one, so peers can find it.
* ``LEDGERFIELD_PEER``: the mailbox of the node to fetch from.
"""
from __future__ import annotations

import base64
import copy
import json
import os
import re
import secrets
import time
import urllib.request
from typing import Any, Callable, Mapping, Optional

from . import canonical
from .exchange import InMemoryTransport

__all__ = [
    "RelayError",
    "HttpPoster",
    "RelayPool",
    "RelayTransport",
    "relay_transport_from_env",
    "write_frame",
    "read_frame",
    "MAX_FRAME_BYTES",
    "BACKOFF_S",
]

MAX_FRAME_BYTES = 8 * 1024 * 1024  # pulse wire.MAX_FRAME_BYTES and the relay's RELAY_MAX_FRAME_B
_MAX_FRAME_B64 = (MAX_FRAME_BYTES + 4 + 2) // 3 * 4
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
BACKOFF_S = 30
MAILBOX_RE = re.compile(r"[A-Za-z0-9._:\-]{1,128}")  # the relay's MB_NAME_RE

GET, LIST = "ledgerfield-get", "ledgerfield-list"
RECORD, CIDS = "ledgerfield-record", "ledgerfield-cids"
_ENVELOPE = "_relay_"


class RelayError(RuntimeError):
    """A relay hop failed, or a frame or reply is malformed."""


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------

def write_frame(message: dict) -> bytes:
    """Length-prefixed canonical CBOR of ``message``, as pulse ``write_frame_bytes``."""
    body = canonical.encode(message)
    if len(body) > MAX_FRAME_BYTES:
        raise RelayError(f"frame too large: {len(body)} > {MAX_FRAME_BYTES}")
    return len(body).to_bytes(4, "big") + body


def read_frame(frame: bytes) -> dict:
    """Strictly decode one frame into its map. Raises RelayError."""
    if len(frame) < 5:
        raise RelayError("truncated frame")
    n = int.from_bytes(frame[:4], "big")
    if n > MAX_FRAME_BYTES:
        raise RelayError("frame too large")
    if n != len(frame) - 4:
        raise RelayError("frame length prefix does not match payload")
    if frame[4] >> 5 != 5:  # wire version 0 only: the payload is a CBOR map
        raise RelayError("frame payload is not a map")
    try:
        return canonical.decode(frame[4:])
    except canonical.CanonicalError as exc:
        raise RelayError(f"non-canonical frame: {exc}") from exc


def _b64decode(value: Any) -> bytes:
    if not isinstance(value, str) or len(value) > _MAX_FRAME_B64:
        raise RelayError("relay frame is not a base64 string within the size cap")
    try:
        return base64.b64decode(value, validate=True)
    except ValueError as exc:
        raise RelayError("relay frame is not valid base64") from exc


def _strip(message: dict) -> dict:
    """The carried map: every ``_relay_*`` transport key removed, as pulse does."""
    return {k: v for k, v in message.items() if not (isinstance(k, str) and k.startswith(_ENVELOPE))}


def _error(code: str, message: str) -> dict:
    return {"kind": "error", "code": code, "message": message}


# ---------------------------------------------------------------------------
# HTTP and relay pool
# ---------------------------------------------------------------------------

class HttpPoster:
    """JSON-over-HTTP POST with stdlib urllib. Tests inject a stub instead."""

    def __init__(self, *, timeout: float = 15) -> None:
        self.timeout = timeout

    def post(self, url: str, payload: dict) -> dict:
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except OSError as exc:  # URLError, HTTPError (429, 5xx), timeouts
            raise RelayError(f"relay POST {url} failed: {exc}") from exc
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise RelayError(f"relay reply from {url} is too large")
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise RelayError(f"relay returned non-JSON from {url}") from exc
        if not isinstance(decoded, dict):
            raise RelayError(f"relay returned non-object from {url}")
        return decoded


def relay_base(url: str) -> str:
    """Normalise a relay URL to its root: ``https://5mart.ml/api/relay/`` -> ``https://5mart.ml``."""
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        raise ValueError(f"relay must be an http(s) URL, got {url!r}")
    base = url.rstrip("/")
    if base.endswith("/api/relay"):
        base = base[: -len("/api/relay")]
    return base


class RelayPool:
    """Several relay URLs: failover in order, healthy first, per-relay backoff."""

    def __init__(
        self,
        urls: list[str],
        *,
        poster: Optional[HttpPoster] = None,
        clock: Callable[[], float] = time.monotonic,
        backoff_s: float = BACKOFF_S,
    ) -> None:
        self.urls: list[str] = []
        for url in urls:
            base = relay_base(url)
            if base not in self.urls:
                self.urls.append(base)
        if not self.urls:
            raise ValueError("RelayPool needs at least one relay URL")
        self._poster = poster or HttpPoster()
        self._clock = clock
        self.backoff_s = backoff_s
        self._unhealthy_until: dict[str, float] = {}

    def healthy(self, url: str) -> bool:
        return self._clock() >= self._unhealthy_until.get(url, 0)

    def mark_failed(self, url: str) -> None:
        self._unhealthy_until[url] = self._clock() + self.backoff_s

    def _order(self, prefer: Optional[str]) -> list[str]:
        return sorted(self.urls, key=lambda url: (not self.healthy(url), url != prefer))

    def send(self, mailbox: str, rid: int, frame: bytes, *, prefer: Optional[str] = None) -> str:
        """Deposit ``frame`` in ``mailbox`` through the first relay that takes it; return its URL.

        Healthy relays first, ``prefer`` (the relay a request came in by) leading.
        """
        payload = {"mailbox": mailbox, "rid": rid, "frame": base64.b64encode(frame).decode("ascii")}
        errors = []
        for url in self._order(prefer):
            try:
                reply = self._poster.post(f"{url}/api/relay/send", payload)
                if reply.get("ok") is not True:
                    raise RelayError(f"send refused: {reply.get('error')!r}")
            except RelayError as exc:
                self.mark_failed(url)
                errors.append(f"{url}: {exc}")
                continue
            self._unhealthy_until.pop(url, None)
            return url
        raise RelayError(f"all {len(self.urls)} relays failed: {'; '.join(errors)}")

    def fetch(self, mailbox: str) -> list[tuple[str, bytes]]:
        """Drain ``mailbox`` on every healthy relay: ``(relay URL, frame)`` pairs.

        Frames that are not valid base64 within the size cap are dropped.
        """
        frames: list[tuple[str, bytes]] = []
        for url in self.urls:
            if not self.healthy(url):
                continue
            try:
                messages = self._poster.post(f"{url}/api/relay/fetch", {"mailbox": mailbox, "wait": 0}).get("messages")
                if not isinstance(messages, list):
                    raise RelayError("fetch returned no message list")
            except RelayError:
                self.mark_failed(url)
                continue
            for message in messages:
                try:
                    frames.append((url, _b64decode(message.get("frame") if isinstance(message, dict) else None)))
                except RelayError:
                    continue
        return frames


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------

class RelayTransport:
    """The ``Transport`` protocol over a :class:`RelayPool`.

    ``publish`` keeps a record in the local store, which :meth:`pump` serves on
    ``mailbox``; ``fetch`` and ``list`` also ask ``peer``. Records fetched from
    the peer are cached by CID once their CID matches. Single-threaded: call
    :meth:`pump` regularly on a node that serves records.
    """

    def __init__(
        self,
        pool: RelayPool,
        *,
        mailbox: Optional[str] = None,
        peer: Optional[str] = None,
        timeout_s: float = 30.0,
        poll_s: float = 0.25,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.mailbox = mailbox or f"lf.{secrets.token_hex(16)}"
        for name, box in (("mailbox", self.mailbox), ("peer", peer)):
            if box is not None and not MAILBOX_RE.fullmatch(box):
                raise ValueError(f"{name} must match {MAILBOX_RE.pattern}, got {box!r}")
        self.pool = pool
        self.peer = peer
        self.timeout_s = timeout_s
        self.poll_s = poll_s
        self._clock = clock
        self._sleep = sleep
        self.store = InMemoryTransport()
        self._pending: set[int] = set()
        self._replies: dict[int, dict] = {}

    # -- Transport protocol ------------------------------------------------

    def publish(self, topic: str, cid: str, record: dict) -> None:
        self.store.publish(topic, cid, record)

    def fetch(self, cid: str) -> Optional[dict]:
        record = self.store.fetch(cid)
        if record is not None or self.peer is None:
            return record
        record = self._dial({"kind": GET, "cid": cid}, RECORD, "record")
        if record is None:
            return None
        if not isinstance(record, dict):
            raise RelayError("peer sent a record that is not a map")
        if canonical.cid(record) == cid:  # decoded strictly, so it encodes
            self.store.records.setdefault(cid, copy.deepcopy(record))
        return record

    def list(self, topic: str) -> list[str]:
        cids = self.store.list(topic)
        if self.peer is not None:
            remote = self._dial({"kind": LIST, "topic": topic}, CIDS, "cids")
            if not isinstance(remote, list) or not all(isinstance(c, str) for c in remote):
                raise RelayError("peer sent a CID list that is not a list of strings")
            cids += [c for c in remote if c not in cids]
        return cids

    # -- client ------------------------------------------------------------

    def _dial(self, request: dict, reply_kind: str, field: str) -> Any:
        """Send ``request`` to the peer; return ``field`` of its reply.

        One rid for every copy, so a resend is byte-identical. A relay that
        takes the frame but brings no reply within ``timeout_s`` is marked
        failed and the next relay is tried.
        """
        rid = secrets.randbits(63)
        frame = write_frame({**request, "_relay_rid": rid, "_relay_reply_to": self.mailbox})
        self._pending.add(rid)
        try:
            for _ in range(len(self.pool.urls)):
                url = self.pool.send(self.peer, rid, frame)
                deadline = self._clock() + self.timeout_s
                while True:
                    self.pump()
                    if rid in self._replies:
                        return self._check_reply(self._replies.pop(rid), reply_kind, field)
                    if self._clock() >= deadline:
                        break
                    self._sleep(self.poll_s)
                self.pool.mark_failed(url)
            raise RelayError(f"no reply from peer {self.peer!r} within {self.timeout_s}s")
        finally:
            self._pending.discard(rid)
            self._replies.pop(rid, None)

    @staticmethod
    def _check_reply(reply: dict, reply_kind: str, field: str) -> Any:
        if reply.get("kind") == "error":
            raise RelayError(f"peer error: {reply.get('code')!r} {reply.get('message')!r}")
        if reply.get("kind") != reply_kind or set(reply) != {"kind", field}:
            raise RelayError(f"unexpected reply from peer: keys {sorted(map(str, reply))}")
        return reply[field]

    # -- server ------------------------------------------------------------

    def pump(self) -> int:
        """Drain this node's mailbox once: keep replies to our dials, answer requests.

        Returns the number of requests answered. Malformed frames are dropped.
        """
        answered = 0
        for via, frame in self.pool.fetch(self.mailbox):
            try:
                message = read_frame(frame)
            except RelayError:
                continue
            rid, reply_to = message.get("_relay_rid"), message.get("_relay_reply_to")
            if type(rid) is not int:
                continue
            if "_relay_reply_to" not in message:
                if rid in self._pending:
                    self._replies[rid] = _strip(message)
                continue
            if not isinstance(reply_to, str) or not MAILBOX_RE.fullmatch(reply_to):
                continue
            response = dict(self._answer(_strip(message)), _relay_rid=rid)
            try:
                self.pool.send(reply_to, rid, write_frame(response), prefer=via)
            except RelayError:
                continue  # the asker times out and fails over
            answered += 1
        return answered

    def _answer(self, request: dict) -> dict:
        kind = request.get("kind")
        if kind == GET:
            if set(request) != {"kind", "cid"} or not isinstance(request["cid"], str):
                return _error("bad-request", "ledgerfield-get takes exactly: kind, cid")
            return {"kind": RECORD, "record": self.store.fetch(request["cid"])}
        if kind == LIST:
            if set(request) != {"kind", "topic"} or not isinstance(request["topic"], str):
                return _error("bad-request", "ledgerfield-list takes exactly: kind, topic")
            return {"kind": CIDS, "cids": self.store.list(request["topic"])}
        return _error("unknown-kind", str(kind))


def relay_transport_from_env(environ: Optional[Mapping[str, str]] = None, **kwargs: Any) -> Optional[RelayTransport]:
    """A RelayTransport from ``LEDGERFIELD_RELAYS``/``_MAILBOX``/``_PEER``, or None without relays."""
    environ = os.environ if environ is None else environ
    urls = [u.strip() for u in environ.get("LEDGERFIELD_RELAYS", "").split(",") if u.strip()]
    if not urls:
        return None
    return RelayTransport(
        RelayPool(urls, poster=kwargs.pop("poster", None)),
        mailbox=environ.get("LEDGERFIELD_MAILBOX") or None,
        peer=environ.get("LEDGERFIELD_PEER") or None,
        **kwargs,
    )
