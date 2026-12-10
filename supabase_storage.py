"""Supabase PostgreSQL persistence for Blue Lock TCG (fast version).

Same functions as before, but:
  * ONE long-lived database connection is reused (auto-reconnects if dropped).
  * JSON documents are cached in memory: reads are instant, no network.
  * Writes go to the database in a background thread (coalesced, ~0.5s delay),
    so slash commands no longer wait on the network and stop timing out.
  * Pending writes are flushed on a normal bot shutdown/restart.
"""
from __future__ import annotations
import atexit
import copy
import json
import os
import threading
import time
from typing import Any

DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("SUPABASE_DB_URL") or ""
ENABLED = bool(DATABASE_URL)
FLUSH_DELAY = 0.5          # seconds to wait so rapid saves are merged into one write

_lock = threading.RLock()
_conn = None


def _psycopg():
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError("Missing dependency: install psycopg[binary]>=3.2") from exc
    return psycopg


def _reset():
    global _conn
    try:
        if _conn is not None:
            _conn.close()
    except Exception:
        pass
    _conn = None


def _execute(sql: str, params=()):
    """Run one statement on the shared connection. Returns (rows_or_None, rowcount)."""
    if not ENABLED:
        raise RuntimeError("DATABASE_URL is not configured")
    pg = _psycopg()
    global _conn
    with _lock:
        for attempt in (0, 1):
            try:
                if _conn is None or _conn.closed:
                    _conn = pg.connect(DATABASE_URL, connect_timeout=10,
                                       sslmode="require", autocommit=True)
                cur = _conn.execute(sql, params)
                rows = cur.fetchall() if cur.description else None
                return rows, cur.rowcount
            except (pg.OperationalError, pg.InterfaceError):
                _reset()
                if attempt:
                    raise


def init_schema():
    if not ENABLED:
        return
    _execute("""
        CREATE TABLE IF NOT EXISTS bltcg_json_store (
            namespace TEXT PRIMARY KEY,
            data JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
    _execute("""
        CREATE TABLE IF NOT EXISTS bltcg_counters (
            name TEXT PRIMARY KEY,
            last_value BIGINT NOT NULL DEFAULT 0
        )""")
    _execute("""
        CREATE TABLE IF NOT EXISTS arena_matches (
            match_id TEXT PRIMARY KEY,
            ts BIGINT NOT NULL,
            challenger TEXT NOT NULL,
            opponent TEXT NOT NULL,
            challenger_team TEXT,
            opponent_team TEXT,
            challenger_elo INTEGER,
            opponent_elo INTEGER,
            score_c INTEGER,
            score_o INTEGER,
            result TEXT,
            elo_change INTEGER,
            elo_after INTEGER,
            coins INTEGER,
            opponent_snapshot TEXT
        )""")
    _execute("CREATE INDEX IF NOT EXISTS idx_bltcg_arena_challenger ON arena_matches(challenger, ts DESC)")


# ── JSON documents: in-memory cache + background writer ───────────────────────
_MISSING = object()
_cache: dict = {}            # namespace -> value (or _MISSING)
_pending: dict = {}          # namespace -> JSON text waiting to be written
_pcond = threading.Condition()
_writer_started = False


def _upsert(namespace: str, text: str):
    _execute("""
        INSERT INTO bltcg_json_store(namespace, data, updated_at)
        VALUES (%s, %s::jsonb, NOW())
        ON CONFLICT(namespace) DO UPDATE
        SET data=EXCLUDED.data, updated_at=NOW()
    """, (namespace, text))


def _writer_loop():
    while True:
        with _pcond:
            while not _pending:
                _pcond.wait()
        time.sleep(FLUSH_DELAY)
        with _pcond:
            batch = dict(_pending)
            _pending.clear()
        for ns, text in batch.items():
            try:
                _upsert(ns, text)
            except Exception as e:
                print(f"[storage] write of '{ns}' failed ({type(e).__name__}: {e}); will retry")
                with _pcond:
                    _pending.setdefault(ns, text)     # keep a newer value if one arrived
                time.sleep(2)


def _start_writer():
    global _writer_started
    if not _writer_started:
        _writer_started = True
        threading.Thread(target=_writer_loop, name="bltcg-db-writer", daemon=True).start()


def flush():
    """Write anything still waiting. Called automatically on normal exit."""
    with _pcond:
        batch = dict(_pending)
        _pending.clear()
    for ns, text in batch.items():
        try:
            _upsert(ns, text)
        except Exception as e:
            print(f"[storage] flush of '{ns}' failed: {type(e).__name__}: {e}")


atexit.register(flush)


def get_json(namespace: str, default: Any):
    if not ENABLED:
        return default
    with _pcond:
        hit = _cache.get(namespace, None)
        known = namespace in _cache
    if not known:
        rows, _ = _execute("SELECT data FROM bltcg_json_store WHERE namespace=%s", (namespace,))
        hit = rows[0][0] if rows else _MISSING
        with _pcond:
            if namespace not in _cache:          # don't overwrite a newer set_json
                _cache[namespace] = hit
            hit = _cache[namespace]
    if hit is _MISSING:
        return default
    return copy.deepcopy(hit)                    # callers may modify it freely


def set_json(namespace: str, value: Any):
    if not ENABLED:
        raise RuntimeError("DATABASE_URL is not configured")
    text = json.dumps(value, ensure_ascii=False)
    snapshot = json.loads(text)
    with _pcond:
        _cache[namespace] = snapshot
        _pending[namespace] = text
        _pcond.notify()
    _start_writer()


# ── Copy serial counter ───────────────────────────────────────────────────────
def reserve_serials(count: int, floor: int = 0) -> list[int]:
    if count <= 0:
        return []
    rows, _ = _execute("""
        INSERT INTO bltcg_counters(name, last_value) VALUES ('card_copy_serial', %s)
        ON CONFLICT(name) DO UPDATE
          SET last_value = GREATEST(bltcg_counters.last_value, %s) + %s
        RETURNING last_value
    """, (floor + count, floor, count))
    end = int(rows[0][0])
    return list(range(end - count + 1, end + 1))


# ── Arena matches ─────────────────────────────────────────────────────────────
_ARENA_COLS = ("match_id", "ts", "challenger", "opponent", "challenger_team", "opponent_team",
               "challenger_elo", "opponent_elo", "score_c", "score_o", "result", "elo_change",
               "elo_after", "coins", "opponent_snapshot")
_ARENA_INSERT = (f"INSERT INTO arena_matches({','.join(_ARENA_COLS)}) "
                 f"VALUES ({','.join(['%s'] * len(_ARENA_COLS))}) ON CONFLICT(match_id) DO NOTHING")


def arena_insert(row: dict) -> bool:
    _, n = _execute(_ARENA_INSERT, [row[c] for c in _ARENA_COLS])
    return n == 1


def arena_delete(match_id: str):
    _execute("DELETE FROM arena_matches WHERE match_id=%s", (match_id,))


def arena_recent(uid: str, limit: int) -> set[str]:
    rows, _ = _execute("SELECT opponent FROM arena_matches WHERE challenger=%s ORDER BY ts DESC LIMIT %s",
                       (uid, limit))
    return {r[0] for r in (rows or [])}


# ── One-time import helpers (used by migrate_to_supabase.py) ─────────────────
def import_document(namespace: str, value: Any):
    """Idempotent import: never overwrites an already-present namespace."""
    _execute("""
        INSERT INTO bltcg_json_store(namespace, data) VALUES (%s, %s::jsonb)
        ON CONFLICT(namespace) DO NOTHING
    """, (namespace, json.dumps(value, ensure_ascii=False)))


def import_counter(last_value: int):
    _execute("""
        INSERT INTO bltcg_counters(name, last_value) VALUES ('card_copy_serial', %s)
        ON CONFLICT(name) DO UPDATE SET last_value=GREATEST(bltcg_counters.last_value, EXCLUDED.last_value)
    """, (int(last_value),))


def import_arena_rows(rows):
    if not rows:
        return 0
    inserted = 0
    for row in rows:
        _, n = _execute(_ARENA_INSERT, [row[c] for c in _ARENA_COLS])
        inserted += n
    return inserted
