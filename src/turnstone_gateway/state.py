"""Small SQLite state: what was delivered where, a key-value store, and the audit log.

Standard library only. Calls are short and synchronous; the file lives on a mounted volume so
the gateway survives restarts without sending messages twice.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Optional

class StateError(Exception):
    """The state file cannot be used. The message is safe to show."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (
    event_type TEXT NOT NULL, key TEXT NOT NULL, channel TEXT NOT NULL,
    ref TEXT NOT NULL, event_id TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
    PRIMARY KEY (event_type, key, channel)
);
CREATE TABLE IF NOT EXISTS kv (
    name TEXT PRIMARY KEY, value TEXT NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
    actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_people (
    addr TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT NOT NULL,
    added_by TEXT NOT NULL, added REAL NOT NULL,
    PRIMARY KEY (addr, user_id)
);
"""


class State:
    def __init__(self, path: str) -> None:
        self.path = path
        try:
            if path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        except (OSError, sqlite3.Error) as exc:
            raise StateError(
                f"cannot open the gateway's database at {path}: {exc}. "
                f"Check that the folder exists and that the user the container runs as may write to it "
                f"(on the NAS: `mkdir -p data` in the project folder, owned by alex)."
            ) from None
        self._db.execute("PRAGMA journal_mode=WAL" if path != ":memory:" else "PRAGMA journal_mode=MEMORY")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    def ping(self) -> bool:
        """True when the state file can be written."""
        try:
            self.kv_set("_ping", str(time.time()))
            return True
        except sqlite3.Error:
            return False

    # deliveries -----------------------------------------------------------------
    def save_delivery(self, event_type: str, key: str, channel: str, ref: str, event_id: str) -> None:
        now = time.time()
        self._db.execute(
            "INSERT INTO deliveries VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(event_type, key, channel) DO UPDATE SET ref=excluded.ref, "
            "event_id=excluded.event_id, updated=excluded.updated",
            (event_type, key, channel, ref, event_id, now, now),
        )

    def deliveries(self, event_type: str, key: str) -> dict[str, str]:
        """channel -> delivery ref for one logical message."""
        rows = self._db.execute(
            "SELECT channel, ref FROM deliveries WHERE event_type=? AND key=?", (event_type, key)
        ).fetchall()
        return dict(rows)

    def migrate_addresses(self) -> int:
        """Delivery rows written before bots existed named a channel; now they name a bot.

        "telegram" becomes "telegram/default". Without this, an approval that was pending during
        the upgrade would not be recognised as already delivered and would be sent a second time.
        Idempotent: a row that already holds an address is left alone.
        """
        rows = self._db.execute(
            "UPDATE deliveries SET channel = channel || '/default' WHERE instr(channel, '/') = 0")
        return rows.rowcount if rows.rowcount and rows.rowcount > 0 else 0

    def forget_deliveries(self, event_type: str, key: str, channel: str = "") -> None:
        """Forget one logical message, everywhere or in one channel.

        Per-channel matters when a mute ends: only the muted channel missed the message, so only
        its delivery may be forgotten. Forgetting all of them would send a second copy to the
        channels that were never muted.
        """
        if channel:
            self._db.execute("DELETE FROM deliveries WHERE event_type=? AND key=? AND channel=?",
                             (event_type, key, channel))
        else:
            self._db.execute("DELETE FROM deliveries WHERE event_type=? AND key=?", (event_type, key))

    # key-value ------------------------------------------------------------------
    def kv_set(self, name: str, value: str) -> None:
        self._db.execute(
            "INSERT INTO kv VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value, "
            "updated=excluded.updated",
            (name, value, time.time()),
        )

    def kv_prefix(self, prefix: str) -> dict[str, str]:
        """Every key starting with `prefix` (used for the mute entries)."""
        rows = self._db.execute("SELECT name, value FROM kv WHERE name LIKE ? ESCAPE '\\'",
                                (prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",)).fetchall()
        return dict(rows)

    def kv_delete(self, name: str) -> None:
        self._db.execute("DELETE FROM kv WHERE name=?", (name,))

    def kv_get(self, name: str, default: Optional[str] = None) -> Optional[str]:
        row = self._db.execute("SELECT value FROM kv WHERE name=?", (name,)).fetchone()
        return row[0] if row else default

    # the people of one bot ------------------------------------------------------
    def people(self, addr: str) -> dict[str, str]:
        """user id -> role, for what was changed from chat. Config seeds are not in here."""
        rows = self._db.execute("SELECT user_id, role FROM bot_people WHERE addr=?", (addr,)).fetchall()
        return dict(rows)

    def set_person(self, addr: str, user_id: str, role: str, added_by: str) -> None:
        """Give this person a role on this bot, or change it. One row per person per bot."""
        self._db.execute(
            "INSERT INTO bot_people VALUES (?,?,?,?,?) "
            "ON CONFLICT(addr, user_id) DO UPDATE SET role=excluded.role, "
            "added_by=excluded.added_by, added=excluded.added",
            (addr, user_id, role, added_by, time.time()),
        )

    def drop_person(self, addr: str, user_id: str) -> None:
        """Forget the chat-made row entirely, so any config seed applies again."""
        self._db.execute("DELETE FROM bot_people WHERE addr=? AND user_id=?", (addr, user_id))

    # audit ----------------------------------------------------------------------
    def audit(self, actor: str, action: str, target: str = "", detail: str = "") -> None:
        self._db.execute(
            "INSERT INTO audit (ts, actor, action, target, detail) VALUES (?,?,?,?,?)",
            (time.time(), actor, action, target, detail),
        )

    def audit_tail(self, limit: int = 20) -> list[dict]:
        rows = self._db.execute(
            "SELECT ts, actor, action, target, detail FROM audit ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(zip(("ts", "actor", "action", "target", "detail"), r)) for r in reversed(rows)]
