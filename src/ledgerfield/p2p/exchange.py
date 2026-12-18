"""Publish and fetch signed ledgerfield records over a pluggable transport.

The transport is untrusted: every record that comes back is verified again,
against the CID it was asked for. :class:`InMemoryTransport` is a fake network
for tests and local use; a knitweb relay adapter can implement the same three
methods.
"""
from __future__ import annotations

import copy
from typing import Optional, Protocol

from . import canonical
from .records import NS, RecordCheck, verify_chain, verify_record

__all__ = ["Transport", "InMemoryTransport", "RecordExchange", "topic_for"]


def topic_for(record_type: str, subject: str) -> str:
    """Gossip topic of one record series, e.g. ``ledgerfield:v1/ledgerfield-ruleset/NL/2025``."""
    return f"{NS}/{record_type}/{subject}"


class Transport(Protocol):
    def publish(self, topic: str, cid: str, record: dict) -> None: ...

    def fetch(self, cid: str) -> Optional[dict]: ...

    def list(self, topic: str) -> list[str]: ...


class InMemoryTransport:
    """A shared in-process 'network': records by CID, CIDs announced per topic."""

    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        self.topics: dict[str, list[str]] = {}

    def publish(self, topic: str, cid: str, record: dict) -> None:
        self.records.setdefault(cid, copy.deepcopy(record))
        announced = self.topics.setdefault(topic, [])
        if cid not in announced:
            announced.append(cid)

    def fetch(self, cid: str) -> Optional[dict]:
        record = self.records.get(cid)
        return None if record is None else copy.deepcopy(record)

    def list(self, topic: str) -> list[str]:
        return list(self.topics.get(topic, ()))


class RecordExchange:
    """Publish verified records; fetch, walk and pick the head of a series."""

    def __init__(self, transport: Transport, *, max_history: int = 1000) -> None:
        self.transport = transport
        self.max_history = max_history

    def publish(self, record: dict) -> str:
        """Verify and publish ``record``; return its CID. Raises ValueError if invalid."""
        check = verify_record(record)
        if not check:
            raise ValueError(f"refusing to publish invalid record: {check.reason}")
        cid = canonical.cid(record)
        self.transport.publish(topic_for(record["type"], record["subject"]), cid, record)
        return cid

    def fetch(self, cid: str) -> Optional[dict]:
        """The record at ``cid`` if it verifies against that CID, else None."""
        record = self.transport.fetch(cid)
        if record is None or not verify_record(record, expected_cid=cid):
            return None
        return record

    def history(self, head_cid: str) -> tuple[list[dict], RecordCheck]:
        """Walk ``prev`` links back from ``head_cid``; return (oldest first, verdict).

        ``missing-record`` / ``missing-prev`` mean a version has not arrived yet;
        any other failed reason means a record does not verify.
        """
        chain: list[dict] = []
        cid: Optional[str] = head_cid
        while cid is not None:
            if len(chain) >= self.max_history:
                return chain[::-1], RecordCheck(False, "history-too-long")
            record = self.transport.fetch(cid)
            if record is None:
                return chain[::-1], RecordCheck(False, "missing-prev" if chain else "missing-record")
            check = verify_record(record, expected_cid=cid)
            if not check:
                return chain[::-1], check
            chain.append(record)
            cid = record["prev"]
        chain.reverse()
        return chain, verify_chain(chain)

    def latest(self, record_type: str, subject: str, node_id: str) -> Optional[dict]:
        """Newest record in a series by ``node_id`` whose full history verifies.

        Consumers pin the publisher's ``node_id`` (did:key); records by any
        other key on the same topic are ignored.
        """
        candidates = []
        for cid in self.transport.list(topic_for(record_type, subject)):
            record = self.fetch(cid)
            if record is not None and record["node_id"] == node_id \
                    and (record["type"], record["subject"]) == (record_type, subject):
                candidates.append((-record["created_at"], cid, record))
        for _, cid, record in sorted(candidates, key=lambda item: item[:2]):
            if self.history(cid)[1]:
                return record
        return None
