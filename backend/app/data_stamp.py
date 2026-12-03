"""What the data looked like when a value was kept: table row-change counters, and a memo that keeps values while they
are the same (2026-12-03, finals maintenance M5).

Several API memories were thrown away after a fixed time (five minutes: "new collections show up within five minutes")
even when nothing had changed, so the first call after a quiet spell paid the full read again; two others already
checked PostgreSQL's per-table insert · update · delete counters (``pg_stat_user_tables``) each in their own copy. The
counters move shortly after any committed write from any process (a collection run in the worker included; a late move
only makes a value be read again). An unclean stop sets them back to 0, so the stamp also carries the server's start time
(see ``table_stamp``). ``table_stamp`` reads them in one place; ``StampedMemo``
keeps a value for the former fixed time as before and after it for as long as the stamp of its tables is unchanged
(asked at most every ``recheck_s`` seconds). New data shows up as soon as before; a quiet spell no longer re-reads, and a
running collection (the stamp moving all the time) re-reads no more often than before. Without counters (tests on
SQLite) only the fixed time applies.
"""
from __future__ import annotations

import time
from typing import Any, Callable

from sqlalchemy import text


def table_stamp(db: Any, names: tuple[str, ...] | list[str]) -> str | None:
    """'<server start>|name:ins,upd,del,hot;…' for the tables on PostgreSQL; None elsewhere or when one is not there.

    Accuracy re-check (2026-12-03): the counters only grow while one PostgreSQL server runs, but an unclean stop (Docker
    Desktop on this PC) sets them back to 0 (seen: every table at 0,0,0,0 after such a stop), so a stamp saved before the
    stop could match again after it with different rows. The server's start time is part of the stamp: after any restart
    every kept value is read once. The statistics snapshot of the transaction is cleared first
    (stats_fetch_consistency = cache would otherwise repeat an older reading within one transaction)."""
    try:
        if db.get_bind().dialect.name != "postgresql":
            return None
        # one round trip; the clear runs before the counters are read (a statement of its own, below)
        started = db.execute(text("SELECT extract(epoch FROM pg_postmaster_start_time()), pg_stat_clear_snapshot()")).first()[0]
        rows = {r[0]: r[1:] for r in db.execute(text(
            "SELECT relname, n_tup_ins, n_tup_upd, n_tup_del, n_tup_hot_upd FROM pg_stat_user_tables WHERE relname = ANY(:names)"),
            {"names": list(names)})}
        if set(rows) != set(names):
            return None
        return f"{started}|" + ";".join(name + ":" + ",".join(str(v) for v in rows[name]) for name in names)
    except Exception:  # noqa: BLE001 - not a real session / statistics not readable: treated as no counters
        db.rollback()
        return None


_ALL: list["StampedMemo"] = []


def forget_all() -> None:
    """Empty every memo (tests start clean, as with regions.forget_region_cache)."""
    for memo in _ALL:
        memo.clear()


class StampedMemo:
    """Values by key: kept ``ttl_s`` seconds, then while the stamp of ``tables`` is the one they were computed under.

    ``get(db, key, compute)`` returns the kept value or computes it; ``keep(value)`` says which results are kept (a failed
    or empty read is not). The stamp is read before computing, so a write during the computation is seen at the next check.
    """

    def __init__(self, tables: tuple[str, ...], ttl_s: float, recheck_s: float = 5.0, slots: int = 64,
                 keep: Callable[[Any], bool] = lambda value: True) -> None:
        self.tables, self.ttl_s, self.recheck_s, self.slots, self.keep = tuple(tables), ttl_s, recheck_s, slots, keep
        self._items: dict[Any, list[Any]] = {}  # key -> [stamp, computed at, checked at, value]
        _ALL.append(self)

    def get(self, db: Any, key: Any, compute: Callable[[], Any]) -> Any:
        now = time.monotonic()
        hit = self._items.get(key)
        if hit is not None:
            stamp, at, checked, value = hit
            if now - at < self.ttl_s:
                return value
            if stamp is not None and (now - checked < self.recheck_s or table_stamp(db, self.tables) == stamp):
                if now - checked >= self.recheck_s:
                    hit[2] = now
                return value
        stamp = table_stamp(db, self.tables)
        value = compute()
        if self.keep(value):
            if key not in self._items and len(self._items) >= self.slots:
                self._items.clear()
            self._items[key] = [stamp, now, now, value]
        return value

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)
