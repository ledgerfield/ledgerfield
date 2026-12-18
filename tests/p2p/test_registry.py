"""RulesetRegistry loads every bundled ruleset shape and says why it skips a file (#84)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from ledgerfield.p2p.node import LedgerNode, RulesetRegistry, ruleset_key

REPO = Path(__file__).resolve().parents[2]
BUNDLED = [REPO / "src" / "ledgerfield" / "rulesets", REPO / "rulesets"]


def _canonical_sha256(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


@pytest.mark.parametrize("directory", BUNDLED, ids=["package", "repo"])
def test_every_bundled_ruleset_loads(directory):
    files = sorted(directory.glob("*.json"))
    registry = RulesetRegistry(str(directory))
    registry.load_all()

    assert registry.skipped == {}
    assert len(files) == 25
    loaded = {f"{row['jurisdiction']}_{row['year']}.json" for row in registry.available_rulesets()}
    assert loaded == {path.name for path in files}
    # Loading reads, never rewrites: each CID is still the hash of the file as shipped.
    for path in files:
        code, year = path.stem.split("_")
        assert registry.cid_for(code, int(year)) == _canonical_sha256(path)


@pytest.mark.parametrize(
    "ruleset, key",
    [
        ({"jurisdiction": "NL", "fiscal_year": 2025, "year": 2025}, ("NL", 2025)),
        ({"jurisdiction": "BE", "fiscal_year": 2025}, ("BE", 2025)),
        ({"ruleset": "AU_2025", "jurisdiction": "Australia", "effective_year": 2025}, ("AU", 2025)),
        ({"ruleset": "IE_2025", "jurisdiction": "Ireland", "iso_code": "IE", "effective_year": 2025}, ("IE", 2025)),
    ],
    ids=["year", "fiscal_year", "legacy", "legacy-iso_code"],
)
def test_ruleset_key_reads_all_three_shapes(ruleset, key):
    assert ruleset_key(ruleset) == key


def test_bundled_shapes_resolve_to_iso_keys():
    registry = RulesetRegistry(str(BUNDLED[0]))
    registry.load_all()
    assert registry.get("AU", 2025)["jurisdiction"] == "Australia"
    assert registry.get("BE", 2025)["fiscal_year"] == 2025
    assert registry.get("IE", 2025)["iso_code"] == "IE"
    assert registry.get("Australia", 2025) is None


EXCLUDED = {
    "XX_2025.json": ({"jurisdiction": "XX", "notes": "no year at all"}, "no-year"),
    "XY_2025.json": ({"jurisdiction": "XY", "year": 2025, "fiscal_year": 2024}, "year-conflict"),
    "XZ_2025.json": ({"jurisdiction": "XZ", "year": "2025"}, "bad-year"),
    "XW_2025.json": ({"jurisdiction": "Neverland", "effective_year": 2025}, "no-iso-code"),
    "XV_2025.json": ({"ruleset": "XU_2025", "jurisdiction": "XV", "year": 2025}, "code-conflict"),
    "XT_2025.json": ({"jurisdiction": "XS", "year": 2025}, "filename-mismatch"),
    "XR_2024.json": ({"jurisdiction": "XR", "year": 2025}, "filename-mismatch"),
    "XQ_2025.json": ([1, 2], "not-an-object"),
}


def test_each_excluded_file_has_a_documented_reason(tmp_path):
    for name, (content, _) in EXCLUDED.items():
        (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")
    (tmp_path / "XP_2025.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "OK_2025.json").write_text(json.dumps({"jurisdiction": "OK", "fiscal_year": 2025}))

    registry = RulesetRegistry(str(tmp_path))
    registry.load_all()

    assert [(r["jurisdiction"], r["year"]) for r in registry.available_rulesets()] == [("OK", 2025)]
    expected = {name: reason for name, (_, reason) in EXCLUDED.items()} | {"XP_2025.json": "bad-json"}
    assert {name: why.split(":")[0] for name, why in registry.skipped.items()} == expected


def test_sync_ruleset_accepts_fiscal_year_shape_and_checks_the_key(tmp_path):
    source = RulesetRegistry(str(BUNDLED[0]))
    source.load_all()
    be = source.get("BE", 2025)
    peer_data = {"cid": source.cid_for("BE", 2025), "ruleset": be}

    node = LedgerNode(str(tmp_path / "node"), "pw")
    assert node.sync_ruleset("DE", 2025, peer_data) is False
    assert node.sync_ruleset("BE", 2025, peer_data) is True
    assert node.rulesets.get("BE", 2025) == be

    reloaded = RulesetRegistry(str(tmp_path / "node" / "rulesets"))
    reloaded.load_all()
    assert reloaded.skipped == {} and reloaded.cid_for("BE", 2025) == peer_data["cid"]
