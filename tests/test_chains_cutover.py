"""LATTICE-CUTOVER-1.0: forward-only cutover in azos.chains."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from azos import runtime_lattice as rl
from azos.chains import (
    CUTOVER_RULE,
    GENESIS,
    DualLattice,
    content_hash,
    primary_hash,
    secondary_hash,
)
from azos.errors import AzosError

# Pinned cross-language tie-break vectors: aziel-runtime src/dual-lattice.js
# latticeTiebreak gives the same three hashes.
TIEBREAK_VECTORS = [
    (None, "1" * 64, "2" * 64, "aziel", "70b6a66a94ea0cc554ad1460b796cfa4d9439a6a770a3256753d7bd2c20a7820"),
    ("ab" * 32, "0f" * 32, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", "carol.x",
     "a83d4de83e5eef6e3a3638a92f452cee4c00974e4bf28da3ef159d4eb1128f0f"),
    (GENESIS, "9" * 64, "8" * 64, "Bob_01", "e1b9ddcee893adba1b2cd5b69bbfb07f5ed597d123b2ad37f724447eb16b9e36"),
]


def _legacy(tmp_path: Path, n: int = 5) -> DualLattice:
    lat = DualLattice(tmp_path / "lattice.json")
    for i in range(n):
        lat.append({"n": i}, "operator" if i % 2 else "offline-user")
    return lat


@pytest.mark.parametrize("prev,primary,secondary,user,want", TIEBREAK_VECTORS)
def test_tiebreak_vectors_match_runtime(prev, primary, secondary, user, want):
    assert rl.runtime_tiebreak(primary, secondary, user, prev) == want


def test_no_marker_ledger_is_unchanged(tmp_path: Path) -> None:
    lat = _legacy(tmp_path)
    assert lat.cutover_index() is None
    row = lat.rows[-1]
    assert row["primary_hash"] == primary_hash(row["prev_primary"], row["content_hash"])
    assert row["secondary_hash"] == secondary_hash(row["prev_secondary"], row["primary_hash"], row["username"])
    assert "rule" not in row and "cutover" not in lat.snapshot()
    assert lat.verify()


def test_cutover_keeps_prior_bytes_and_switches_forward(tmp_path: Path) -> None:
    lat = _legacy(tmp_path)
    before = json.dumps(lat.rows, sort_keys=True)
    marker = lat.cutover()
    assert json.dumps(lat.rows[:5], sort_keys=True) == before
    assert marker["primary_hash"] == primary_hash(marker["prev_primary"], marker["content_hash"])
    assert marker["document"]["index"] == 5 and marker["cutover"]["index"] == 5
    row = lat.append({"n": "after"}, "operator")
    assert row["rule"] == CUTOVER_RULE
    assert row["primary_hash"] == rl.runtime_primary(row["content_hash"], marker["primary_hash"])
    assert row["secondary_hash"] == rl.runtime_offline_secondary(row["content_hash"], "operator")
    assert lat.verify()
    reloaded = DualLattice(tmp_path / "lattice.json")
    assert reloaded.verify() and reloaded.cutover_index() == 5
    assert reloaded.snapshot()["cutover"]["index"] == 5


def test_second_cutover_refused(tmp_path: Path) -> None:
    lat = _legacy(tmp_path, 1)
    lat.cutover()
    with pytest.raises(AzosError, match="LATTICE-CUTOVER-ALREADY"):
        lat.cutover()


def test_sync_tiebreak_chain_and_refusals(tmp_path: Path) -> None:
    lat = _legacy(tmp_path, 2)
    with pytest.raises(AzosError, match="LATTICE-CUTOVER-NONE"):
        lat.sync({"n": 0}, "offline-user")
    lat.cutover()
    s1 = lat.sync({"n": 0}, "offline-user")  # legacy offline row syncs forward
    tb = s1["tiebreak"]
    off = rl.runtime_offline_secondary(content_hash({"n": 0}), "offline-user")
    assert tb["prev"] == GENESIS and tb["offline_secondary"] == off
    assert tb["hash"] == rl.runtime_tiebreak(s1["primary_hash"], off, "offline-user", GENESIS)
    assert s1["secondary_hash"] == rl.runtime_online_secondary(s1["primary_hash"], s1["prev_secondary"])
    with pytest.raises(AzosError, match="LATTICE-DOUBLE"):
        lat.sync({"n": 0}, "offline-user")
    with pytest.raises(AzosError, match="LATTICE-SYNC-NO-OFFLINE"):
        lat.sync({"n": 99}, "offline-user")
    lat.append({"n": 7}, "bob")
    s2 = lat.sync({"n": 7}, "bob")
    assert s2["tiebreak"]["prev"] == tb["hash"]
    assert lat.verify()


def test_tamper_after_cutover_fails(tmp_path: Path) -> None:
    lat = _legacy(tmp_path, 2)
    lat.cutover()
    lat.append({"n": 5}, "bob")
    lat.sync({"n": 5}, "bob")
    lat.rows[-1]["tiebreak"]["hash"] = "f" * 64
    assert not lat.verify()


def test_marker_cannot_be_moved_or_doubled(tmp_path: Path) -> None:
    lat = _legacy(tmp_path, 3)
    lat.cutover()
    lat.rows[1]["cutover"] = dict(lat.rows[3]["cutover"])
    assert not lat.verify()
