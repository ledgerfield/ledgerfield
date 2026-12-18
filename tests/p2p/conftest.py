"""P2P tests never reach a live relay.

Relay settings in the shell (a developer running live nodes) are cleared, and
urllib may only open loopback URLs, which the in-process stub relays use.
"""
from __future__ import annotations

import urllib.parse
import urllib.request

import pytest

_ENV = ("LEDGERFIELD_RELAYS", "LEDGERFIELD_MAILBOX", "LEDGERFIELD_PEER", "LEDGERFIELD_PUBLISHER", "PULSE_RELAYS")


@pytest.fixture(autouse=True)
def _no_live_network(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    real_urlopen = urllib.request.urlopen

    def loopback_only(request, *args, **kwargs):
        url = request.full_url if isinstance(request, urllib.request.Request) else str(request)
        if urllib.parse.urlsplit(url).hostname not in ("127.0.0.1", "localhost"):
            raise AssertionError(f"test tried to reach the network: {url}")
        return real_urlopen(request, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", loopback_only)
