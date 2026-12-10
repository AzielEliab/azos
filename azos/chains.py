"""Offline primary and secondary hash chains.

LATTICE-CUTOVER-1.0 (forward only). A ledger may carry one cutover marker row.
The marker and every row before it keep the original news-chain rule below
(newline-joined, chained secondary), byte for byte; nothing before it is ever
re-hashed or rewritten. Rows after the marker use the aziel-runtime rule
(AZRT-DUAL-LATTICE-1.0, canonical JSON, via azos.runtime_lattice) plus the
LATTICE-TIEBREAK-1.0 third chain on sync rows. The verifier picks the rule by
position relative to the marker. A ledger without a marker is unchanged.

A news item is appended to both chains with its wording, image, and score.
The secondary hash binds that user's primary hash plus their username, so
the same document cannot be stored twice for the same name.

Neither chain is marked live.

Author: Aziel Eliab.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from azos.errors import AzosError

AUTHOR = "Aziel Eliab"
DOUBLE_CODE = "NEWS-DOC-DOUBLED"
GENESIS = "0" * 64

_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_FORBIDDEN = ("legal name", "home address", "15:20")

LEGACY_RULE = "AZOS-NEWS-CHAIN-0"
CUTOVER_KIND = "lattice-cutover"
CUTOVER_SPEC = "LATTICE-CUTOVER-1.0"
CUTOVER_RULE = "AZRT-DUAL-LATTICE-1.0+LATTICE-TIEBREAK-1.0"
CUTOVER_USER = "azos-cutover"
CUTOVER_ALREADY = "LATTICE-CUTOVER-ALREADY"
CUTOVER_NONE = "LATTICE-CUTOVER-NONE"
SYNC_DOUBLE = "LATTICE-DOUBLE"
SYNC_NO_OFFLINE = "LATTICE-SYNC-NO-OFFLINE"
TIEBREAK_STATUS = "synced"


def canon(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def content_hash(document: dict[str, Any]) -> str:
    return sha_bytes(canon(document))


def primary_hash(prev_primary: str, document_hash: str) -> str:
    return sha_bytes(f"{prev_primary}\n{document_hash}".encode("utf-8"))


def secondary_hash(prev_secondary: str, user_primary: str, username: str) -> str:
    """Chain the offline secondary lattice.

    The binding for this user is their primary hash plus their username.
    That binding is chained to the previous secondary hash.
    """
    bound = sha_bytes(f"{user_primary}\n{username}".encode("utf-8"))
    return sha_bytes(f"{prev_secondary}\n{bound}".encode("utf-8"))


def clean_username(username: str | None) -> str:
    name = str(username or "").strip()
    if not name or not _USER_RE.match(name):
        raise AzosError("The name on this record must be 1–80 letters, digits, spaces, dots, or hyphens.")
    low = name.lower()
    for phrase in _FORBIDDEN:
        if phrase in low:
            raise AzosError("That name is refused.")
    return name


def scan_text(value: str, label: str) -> str:
    text = str(value or "").strip()
    low = text.lower()
    for phrase in _FORBIDDEN:
        if phrase in low:
            raise AzosError(f"{label} is refused.")
    return text


def image_record(
    *,
    image: dict[str, Any] | None = None,
    image_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Store image bytes as their content hash, or a supplied hash plus fetch URL.

    Raw bytes are not kept in the chain. The hash is sha256 of those bytes.
    A hash without the bytes still needs the fetch URL the bytes would come from.
    """
    if image_bytes is not None:
        if not isinstance(image_bytes, (bytes, bytearray)):
            raise AzosError("Image bytes must be bytes.")
        raw = bytes(image_bytes)
        if not raw:
            raise AzosError("Image bytes are empty.")
        fetch_url = None
        if isinstance(image, dict) and image.get("fetch_url"):
            fetch_url = scan_text(str(image.get("fetch_url")), "image URL")
        return {
            "content_hash": sha_bytes(raw),
            "byte_length": len(raw),
            "fetch_url": fetch_url,
            "from_bytes": True,
        }
    if not isinstance(image, dict):
        raise AzosError("An image needs bytes, or the content hash of the bytes plus a fetch URL.")
    digest = str(image.get("content_hash") or "").strip().lower()
    fetch_url = scan_text(str(image.get("fetch_url") or ""), "image URL")
    if not _HEX64_RE.match(digest) or not fetch_url:
        raise AzosError("An image needs the content hash of the bytes and a fetch URL.")
    return {
        "content_hash": digest,
        "byte_length": None,
        "fetch_url": fetch_url,
        "from_bytes": False,
    }


def require_score(score: Any) -> int | float:
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise AzosError("A score must be a number supplied with the item.")
    return score


class DualLattice:
    """Offline primary and secondary hash chains. Not a live lattice."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.rows: list[dict[str, Any]] = []
        self._load()

    def __len__(self) -> int:
        return len(self.rows)

    def primary_chain(self) -> list[dict[str, Any]]:
        return [self._chain_row(row, "primary") for row in self.rows]

    def secondary_chain(self) -> list[dict[str, Any]]:
        return [self._chain_row(row, "secondary") for row in self.rows]

    def cutover_index(self) -> int | None:
        """Position of the cutover marker row, or None for a legacy-only ledger."""
        for i, row in enumerate(self.rows):
            if isinstance(row.get("cutover"), dict):
                return i
        return None

    def _is_marker(self, row: dict[str, Any], index: int) -> bool:
        mark = row.get("cutover")
        doc = row.get("document")
        return (
            isinstance(mark, dict)
            and isinstance(doc, dict)
            and mark.get("spec") == CUTOVER_SPEC
            and mark.get("rule") == CUTOVER_RULE
            and mark.get("index") == index
            and doc.get("kind") == CUTOVER_KIND
            and doc.get("rule") == CUTOVER_RULE
            and doc.get("legacy_rule") == LEGACY_RULE
            and doc.get("index") == index
            and doc.get("prior_primary_tip") == row.get("prev_primary")
            and doc.get("prior_secondary_tip") == row.get("prev_secondary")
            and row.get("username") == CUTOVER_USER
        )

    def verify(self) -> bool:
        from azos import runtime_lattice as rl

        prev_primary = GENESIS
        prev_secondary = GENESIS
        seen: set[tuple[str, str]] = set()
        marker = self.cutover_index()
        if marker is not None:
            if sum(1 for row in self.rows if "cutover" in row) != 1 or not self._is_marker(self.rows[marker], marker):
                return False
        offline_keys: set[tuple[str, str]] = set()
        synced_keys: set[tuple[str, str]] = set()
        tiebreak_tip = GENESIS
        for index, row in enumerate(self.rows):
            if row.get("live") is True:
                return False
            key = (str(row.get("content_hash") or ""), str(row.get("username") or ""))
            if not key[0] or not key[1]:
                return False
            document = row.get("document")
            if not isinstance(document, dict):
                return False
            if content_hash(document) != row.get("content_hash"):
                return False
            if row.get("prev_primary") != prev_primary:
                return False
            if row.get("prev_secondary") != prev_secondary:
                return False
            if marker is None or index <= marker:
                # Original rule, unchanged.
                if key in seen or "tiebreak" in row:
                    return False
                seen.add(key)
                offline_keys.add(key)
                if primary_hash(prev_primary, str(row["content_hash"])) != row.get("primary_hash"):
                    return False
                if (
                    secondary_hash(prev_secondary, str(row["primary_hash"]), str(row["username"]))
                    != row.get("secondary_hash")
                ):
                    return False
            else:
                # Runtime rule after the marker.
                if row.get("rule") != CUTOVER_RULE:
                    return False
                if rl.runtime_primary(key[0], prev_primary) != row.get("primary_hash"):
                    return False
                if row.get("offline") is not False:
                    if key in offline_keys or "tiebreak" in row:
                        return False
                    offline_keys.add(key)
                    if rl.runtime_offline_secondary(key[0], key[1]) != row.get("secondary_hash"):
                        return False
                else:
                    if rl.runtime_online_secondary(str(row["primary_hash"]), prev_secondary) != row.get("secondary_hash"):
                        return False
                    tb = row.get("tiebreak")
                    if tb is not None:
                        if not isinstance(tb, dict) or tb.get("status") != TIEBREAK_STATUS:
                            return False
                        if key not in offline_keys or key in synced_keys:
                            return False
                        off_secondary = rl.runtime_offline_secondary(key[0], key[1])
                        if tb.get("offline_secondary") != off_secondary or tb.get("prev") != tiebreak_tip:
                            return False
                        want = rl.runtime_tiebreak(str(row["primary_hash"]), off_secondary, key[1], tiebreak_tip)
                        if tb.get("hash") != want:
                            return False
                        synced_keys.add(key)
                        tiebreak_tip = want
            prev_primary = str(row["primary_hash"])
            prev_secondary = str(row["secondary_hash"])
        primary = self.primary_chain()
        secondary = self.secondary_chain()
        if len(primary) != len(self.rows) or len(secondary) != len(self.rows):
            return False
        for row, left, right in zip(self.rows, primary, secondary):
            if left["document"] != row["document"] or right["document"] != row["document"]:
                return False
            if left["hash"] != row["primary_hash"] or right["hash"] != row["secondary_hash"]:
                return False
            if left.get("live") is True or right.get("live") is True:
                return False
        return True

    def find(self, document_hash: str, username: str) -> dict[str, Any] | None:
        for row in self.rows:
            if row.get("content_hash") == document_hash and row.get("username") == username and row.get("offline", True) is not False:
                return row
        return None

    def append(self, document: dict[str, Any], username: str, *, save: bool = True) -> dict[str, Any]:
        name = clean_username(username)
        digest = content_hash(document)
        existing = self.find(digest, name)
        if existing is not None:
            raise AzosError(DOUBLE_CODE)
        prev_primary = str(self.rows[-1]["primary_hash"]) if self.rows else GENESIS
        prev_secondary = str(self.rows[-1]["secondary_hash"]) if self.rows else GENESIS
        if self.cutover_index() is None:
            primary = primary_hash(prev_primary, digest)
            secondary = secondary_hash(prev_secondary, primary, name)
        else:
            from azos import runtime_lattice as rl

            primary = rl.runtime_primary(digest, prev_primary)
            secondary = rl.runtime_offline_secondary(digest, name)
        row = {
            "username": name,
            "content_hash": digest,
            "prev_primary": prev_primary,
            "primary_hash": primary,
            "prev_secondary": prev_secondary,
            "secondary_hash": secondary,
            "document": document,
            "live": False,
            "offline": True,
            "author": AUTHOR,
        }
        if self.cutover_index() is not None:
            row["rule"] = CUTOVER_RULE
        self.rows.append(row)
        if save:
            self._save()
        return row

    def cutover(self, *, save: bool = True) -> dict[str, Any]:
        """Append the one cutover marker, hashed under the original rule.

        Nothing already stored is touched. Rows appended after this use the
        runtime rule. A second cutover is refused.
        """
        if self.cutover_index() is not None:
            raise AzosError(CUTOVER_ALREADY)
        index = len(self.rows)
        prev_primary = str(self.rows[-1]["primary_hash"]) if self.rows else GENESIS
        prev_secondary = str(self.rows[-1]["secondary_hash"]) if self.rows else GENESIS
        document = {
            "kind": CUTOVER_KIND,
            "spec": CUTOVER_SPEC,
            "rule": CUTOVER_RULE,
            "legacy_rule": LEGACY_RULE,
            "index": index,
            "prior_primary_tip": prev_primary,
            "prior_secondary_tip": prev_secondary,
            "author": AUTHOR,
        }
        row = self.append(document, CUTOVER_USER, save=False)
        row["cutover"] = {"spec": CUTOVER_SPEC, "rule": CUTOVER_RULE, "index": index}
        if save:
            self._save()
        return row

    def sync(self, document: dict[str, Any], username: str, *, save: bool = True) -> dict[str, Any]:
        """Sync an offline document online: one online row plus the tie-break block.

        Needs the cutover. The same user and document sync once (LATTICE-DOUBLE);
        with no offline row for that user and document nothing is written.
        """
        from azos import runtime_lattice as rl

        if self.cutover_index() is None:
            raise AzosError(CUTOVER_NONE)
        name = clean_username(username)
        digest = content_hash(document)
        if self.find(digest, name) is None:
            raise AzosError(SYNC_NO_OFFLINE)
        for row in self.rows:
            if row.get("content_hash") == digest and row.get("username") == name and isinstance(row.get("tiebreak"), dict):
                raise AzosError(SYNC_DOUBLE)
        prev_primary = str(self.rows[-1]["primary_hash"])
        prev_secondary = str(self.rows[-1]["secondary_hash"])
        primary = rl.runtime_primary(digest, prev_primary)
        off_secondary = rl.runtime_offline_secondary(digest, name)
        tip = GENESIS
        for row in self.rows:
            tb = row.get("tiebreak")
            if isinstance(tb, dict) and tb.get("status") == TIEBREAK_STATUS:
                tip = str(tb.get("hash"))
        row = {
            "username": name,
            "content_hash": digest,
            "prev_primary": prev_primary,
            "primary_hash": primary,
            "prev_secondary": prev_secondary,
            "secondary_hash": rl.runtime_online_secondary(primary, prev_secondary),
            "document": document,
            "live": False,
            "offline": False,
            "author": AUTHOR,
            "rule": CUTOVER_RULE,
            "tiebreak": {
                "status": TIEBREAK_STATUS,
                "hash": rl.runtime_tiebreak(primary, off_secondary, name, tip),
                "prev": tip,
                "offline_secondary": off_secondary,
            },
        }
        self.rows.append(row)
        if save:
            self._save()
        return row

    def extend(self, documents: list[dict[str, Any]], username: str) -> dict[str, Any]:
        """Append many documents, then write both chains once.

        A document already stored for this name is counted as doubled and skipped.
        """
        added = 0
        doubled = 0
        for document in documents:
            try:
                self.append(document, username, save=False)
            except AzosError as exc:
                if str(exc) != DOUBLE_CODE:
                    raise
                doubled += 1
                continue
            added += 1
        if added:
            self._save()
        return {"added": added, "doubled": doubled, "rows": len(self.rows), "live": False}

    def snapshot(self) -> dict[str, Any]:
        tip = self.rows[-1] if self.rows else None
        out = {
            "kind": "primary_secondary_hash_chain",
            "author": AUTHOR,
            "live": False,
            "offline": True,
            "verified": self.verify(),
            "rows": len(self.rows),
            "primary_tip": None if tip is None else tip["primary_hash"],
            "secondary_tip": None if tip is None else tip["secondary_hash"],
            "secondary_binds": "primary_hash + username",
            "primary_chain": len(self.primary_chain()),
            "secondary_chain": len(self.secondary_chain()),
        }
        marker = self.cutover_index()
        if marker is not None:
            out["cutover"] = {"spec": CUTOVER_SPEC, "index": marker, "rule_after": CUTOVER_RULE, "rule_through": LEGACY_RULE}
        return out

    def _chain_row(self, row: dict[str, Any], side: str) -> dict[str, Any]:
        return {
            "side": side,
            "username": row["username"],
            "content_hash": row["content_hash"],
            "hash": row["primary_hash"] if side == "primary" else row["secondary_hash"],
            "document": row["document"],
            "live": False,
            "offline": row.get("offline", True) is not False,
        }

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        rows = data.get("rows") if isinstance(data, dict) else None
        if isinstance(rows, list):
            self.rows = [row for row in rows if isinstance(row, dict)]

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "author": AUTHOR,
            "kind": "primary_secondary_hash_chain",
            "live": False,
            "offline": True,
            "secondary_binds": "primary_hash + username",
            "rows": self.rows,
            "primary_chain": self.primary_chain(),
            "secondary_chain": self.secondary_chain(),
        }
        self.path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
