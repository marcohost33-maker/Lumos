"""Append-only, hash-chained log of every change Lumos makes.

Each entry names *what* happened to *which* record, never the content: no
reminder text, titles or notes. Deleting a record therefore really removes
its content, and the log can stay complete.

What the chain proves, and what it does not
-------------------------------------------
Editing, removing or reordering an entry breaks the chain, so accidental
damage and naive tampering are detected. Someone who can write the database
can also cut entries off the end or recompute the whole chain. To detect
that, keep a head hash somewhere else and pass it to :meth:`EventLog.verify`.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from .storage import Storage

GENESIS = "0" * 64
_DOMAIN = b"lumos-event-v1\n"


@dataclass(frozen=True)
class Event:
    seq: int
    at: datetime
    action: str
    kind: str
    object_id: Optional[int]
    data: dict
    hash: str


@dataclass(frozen=True)
class Verification:
    ok: bool
    entries: int
    head: str
    problem: Optional[str] = None


def _digest(seq, at, action, kind, object_id, data: str, prev_hash: str) -> str:
    payload = json.dumps(
        [seq, at, action, kind, object_id, data, prev_hash],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(_DOMAIN + payload.encode("ascii")).hexdigest()


class EventLog:
    def __init__(self, storage: "Storage") -> None:
        self.storage = storage

    def append(
        self,
        cur: sqlite3.Cursor,
        action: str,
        kind: str,
        object_id: Optional[int],
        **data: Any,
    ) -> str:
        """Add an entry inside the caller's transaction; returns its hash."""
        last = cur.execute(
            "SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        seq, prev_hash = (last["seq"] + 1, last["hash"]) if last else (1, GENESIS)
        at = datetime.now(timezone.utc).isoformat()
        encoded = json.dumps(data, sort_keys=True, separators=(",", ":"))
        digest = _digest(seq, at, action, kind, object_id, encoded, prev_hash)
        cur.execute(
            "INSERT INTO events (seq, at, action, kind, object_id, data, prev_hash, hash)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (seq, at, action, kind, object_id, encoded, prev_hash, digest),
        )
        return digest

    def tail(self, limit: int = 20) -> list[Event]:
        """The newest ``limit`` entries, oldest first."""
        rows = self.storage.conn.execute(
            "SELECT * FROM events ORDER BY seq DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [
            Event(
                seq=r["seq"],
                at=datetime.fromisoformat(r["at"]),
                action=r["action"],
                kind=r["kind"],
                object_id=r["object_id"],
                data=json.loads(r["data"]),
                hash=r["hash"],
            )
            for r in reversed(rows)
        ]

    def verify(self, *, expect: Optional[str] = None) -> Verification:
        """Recompute the chain.

        ``expect`` is a head hash noted earlier. It must still be part of the
        chain, otherwise history was cut off, rewritten or rolled back.
        """
        prev_hash, count, seen = GENESIS, 0, expect is None
        for r in self.storage.conn.execute("SELECT * FROM events ORDER BY seq"):
            count += 1
            digest = _digest(
                r["seq"], r["at"], r["action"], r["kind"], r["object_id"],
                r["data"], prev_hash,
            )
            if r["prev_hash"] != prev_hash or r["hash"] != digest:
                return Verification(
                    False, count, prev_hash, f"chain broken at entry {r['seq']}"
                )
            prev_hash = digest
            seen = seen or digest == expect
        if not seen:
            return Verification(
                False, count, prev_hash, "expected head is not part of the log"
            )
        return Verification(True, count, prev_hash)
