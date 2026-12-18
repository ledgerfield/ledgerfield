"""LedgerField P2P node — gossip tax rulesets via knitweb CIDs.

Privacy model:
- Tax rulesets (public parameters) → unencrypted CID records, gossipable
- Financial data (PII) → vault-encrypted, never auto-gossiped
- Sharing → explicit opt-in per record via LedgerVault.share_record()
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Any

__all__ = ["RulesetRegistry", "LedgerNode", "ruleset_key"]

_ISO = re.compile(r"[A-Z]{2}")
_RULESET_ID = re.compile(r"([A-Z]{2})_(\d{4})")
_YEAR_FIELDS = ("year", "fiscal_year", "effective_year")


def _canonical_json(obj: Any) -> bytes:
    """Deterministic JSON serialization for CID computation."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def _compute_cid(ruleset: dict) -> str:
    """SHA256 of canonical JSON, hex-encoded."""
    return hashlib.sha256(_canonical_json(ruleset)).hexdigest()


def ruleset_key(ruleset: Any) -> tuple[str, int]:
    """``(ISO code, year)`` of a ruleset, read from its content only.

    Bundled rulesets come in three shapes: ``year`` (+ ``fiscal_year``),
    ``fiscal_year`` only, and the older ``ruleset: "XX_2025"`` +
    ``effective_year`` with a country name as ``jurisdiction``.

    * code: ``jurisdiction`` if it is a 2-letter code, else ``iso_code``, else
      the prefix of the ``ruleset`` id; all of these that are codes must agree.
    * year: every present field of ``year``, ``fiscal_year``,
      ``effective_year`` and the ``ruleset`` id suffix must agree. A year is
      never filled in: if none is present the ruleset has no key.

    Raises ValueError whose message starts with ``not-an-object``, ``no-year``,
    ``bad-year``, ``year-conflict``, ``no-iso-code`` or ``code-conflict``.
    """
    if not isinstance(ruleset, dict):
        raise ValueError("not-an-object")
    years: dict[str, Any] = {k: ruleset[k] for k in _YEAR_FIELDS if ruleset.get(k) is not None}
    codes: dict[str, str] = {}
    for field in ("jurisdiction", "iso_code"):
        value = ruleset.get(field)
        if isinstance(value, str) and _ISO.fullmatch(value):
            codes[field] = value
    ruleset_id = ruleset.get("ruleset")
    match = _RULESET_ID.fullmatch(ruleset_id) if isinstance(ruleset_id, str) else None
    if match:
        codes["ruleset"] = match.group(1)
        years["ruleset"] = int(match.group(2))
    if not years:
        raise ValueError("no-year: none of year, fiscal_year, effective_year")
    if any(type(v) is not int for v in years.values()):
        raise ValueError(f"bad-year: {years}")
    if len(set(years.values())) > 1:
        raise ValueError(f"year-conflict: {years}")
    if not codes:
        raise ValueError(f"no-iso-code: jurisdiction={ruleset.get('jurisdiction')!r}")
    if len(set(codes.values())) > 1:
        raise ValueError(f"code-conflict: {codes}")
    return next(iter(codes.values())), next(iter(years.values()))


class RulesetRegistry:
    """Local cache of tax rulesets, addressable by CID."""

    def __init__(self, rulesets_dir: str) -> None:
        self._dir = rulesets_dir
        # {(jurisdiction, year): ruleset_dict}
        self._by_jy: dict[tuple[str, int], dict] = {}
        # {cid: ruleset_dict}
        self._by_cid: dict[str, dict] = {}
        # {filename: reason} for every *.json file load_all() left out
        self.skipped: dict[str, str] = {}

    def load_all(self) -> None:
        """Load every ``{CC}_{YYYY}.json`` in rulesets_dir; record the rest in ``skipped``.

        The directory can hold files written by peers, so a bad file is
        skipped with its reason instead of raising.
        """
        if not os.path.isdir(self._dir):
            return
        for fname in sorted(os.listdir(self._dir)):
            if not fname.endswith(".json"):
                continue
            fpath = os.path.join(self._dir, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    ruleset = json.load(f)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                self.skipped[fname] = f"bad-json: {exc}"
                continue
            try:
                jur, year = ruleset_key(ruleset)
            except ValueError as exc:
                self.skipped[fname] = str(exc)
                continue
            if fname != f"{jur}_{year}.json":
                self.skipped[fname] = f"filename-mismatch: content is {jur}_{year}"
                continue
            self.skipped.pop(fname, None)
            self._register(ruleset)

    def _register(self, ruleset: dict) -> str:
        jur, year = ruleset_key(ruleset)
        cid = _compute_cid(ruleset)
        self._by_jy[(jur, year)] = ruleset
        self._by_cid[cid] = ruleset
        return cid

    def get(self, jurisdiction: str, year: int) -> dict | None:
        return self._by_jy.get((jurisdiction, int(year)))

    def get_by_cid(self, cid: str) -> dict | None:
        return self._by_cid.get(cid)

    def cid_for(self, jurisdiction: str, year: int) -> str | None:
        """SHA256 of canonical JSON for the given ruleset, or None if not found."""
        rs = self.get(jurisdiction, int(year))
        if rs is None:
            return None
        return _compute_cid(rs)

    def available_rulesets(self) -> list[dict]:
        """Return [{jurisdiction, year, cid}] for all loaded rulesets."""
        result = []
        for (jur, year), rs in self._by_jy.items():
            result.append({"jurisdiction": jur, "year": year, "cid": _compute_cid(rs)})
        return result

    def verify_cid(self, ruleset: dict, claimed_cid: str) -> bool:
        return _compute_cid(ruleset) == claimed_cid


class LedgerNode:
    """A LedgerField P2P node: manages rulesets + entities + vault."""

    def __init__(self, data_dir: str, password: str) -> None:
        self._data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)

        vault_dir = os.path.join(data_dir, "vault")
        os.makedirs(vault_dir, exist_ok=True)

        rulesets_dir = os.path.join(data_dir, "rulesets")
        os.makedirs(rulesets_dir, exist_ok=True)

        # Lazy import to allow vault.py to stand alone
        from ledgerfield.p2p.vault import LedgerVault

        self._vault = LedgerVault(vault_dir, password)
        self._registry = RulesetRegistry(rulesets_dir)
        self._registry.load_all()

        self._rulesets_dir = rulesets_dir
        self._node_id: str | None = None
        self._created_at: float = self._load_or_create_timestamp()

    # ------------------------------------------------------------------
    # Timestamp persistence for stable node_id
    # ------------------------------------------------------------------

    def _load_or_create_timestamp(self) -> float:
        ts_file = os.path.join(self._data_dir, ".node_ts")
        if os.path.isfile(ts_file):
            with open(ts_file, "r") as f:
                return float(f.read().strip())
        ts = time.time()
        with open(ts_file, "w") as f:
            f.write(str(ts))
        return ts

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def vault(self) -> "LedgerVault":
        return self._vault

    @property
    def rulesets(self) -> RulesetRegistry:
        return self._registry

    # ------------------------------------------------------------------
    # Node identity
    # ------------------------------------------------------------------

    def node_id(self) -> str:
        """SHA256 of (data_dir + creation_timestamp) — not PII."""
        if self._node_id is None:
            raw = f"{self._data_dir}:{self._created_at}"
            self._node_id = hashlib.sha256(raw.encode()).hexdigest()
        return self._node_id

    # ------------------------------------------------------------------
    # Ruleset sync
    # ------------------------------------------------------------------

    def sync_ruleset(self, jurisdiction: str, year: int, peer_data: dict) -> bool:
        """Accept a peer ruleset only after CID verification.

        peer_data must be {cid, ruleset} as returned by publish_ruleset().
        Returns True if accepted, False if CID mismatch or missing fields.
        """
        try:
            claimed_cid = peer_data["cid"]
            ruleset = peer_data["ruleset"]
        except (KeyError, TypeError):
            return False

        if not self._registry.verify_cid(ruleset, claimed_cid):
            return False
        try:
            if ruleset_key(ruleset) != (jurisdiction, int(year)):
                return False
        except (TypeError, ValueError):
            return False

        # Persist to disk
        fname = f"{jurisdiction}_{year}.json"
        fpath = os.path.join(self._rulesets_dir, fname)
        with open(fpath, "w") as f:
            json.dump(ruleset, f, indent=2, ensure_ascii=False)

        self._registry._register(ruleset)
        return True

    def publish_ruleset(self, jurisdiction: str, year: int) -> dict:
        """Return {cid, ruleset} for gossiping to peers.

        Only public tax parameters — no PII.
        Raises KeyError if ruleset not found.
        """
        rs = self._registry.get(jurisdiction, int(year))
        if rs is None:
            raise KeyError(f"Ruleset not found: {jurisdiction}/{year}")
        cid = self._registry.cid_for(jurisdiction, int(year))
        return {"cid": cid, "ruleset": rs}
