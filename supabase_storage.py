"""Supabase PostgreSQL persistence for Blue Lock TCG.

Set DATABASE_URL (Supabase Postgres connection string) in Railway.
This module deliberately uses one JSONB document per legacy JSON file so the
existing bot data structures remain unchanged during migration.
"""
from __future__ import annotations
import json
import os
from typing import Any

DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("SUPABASE_DB_URL") or ""
ENABLED = bool(DATABASE_URL)


def _connect():
    if not ENABLED:
        raise RuntimeError("DATABASE_URL is not configured")
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError("Missing dependency: install psycopg[binary]>=3.2") from exc
    return psycopg.connect(DATABASE_URL, connect_timeout=10, sslmode="require")


def init_schema():
    if not ENABLED:
        return
    with _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bltcg_json_store (
                namespace TEXT PRIMARY KEY,
                data JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bltcg_counters (
                name TEXT PRIMARY KEY,
                last_value BIGINT NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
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
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_bltcg_arena_challenger ON arena_matches(challenger, ts DESC)")


def get_json(namespace: str, default: Any):
    if not ENABLED:
        return default
    with _connect() as conn:
        row = conn.execute("SELECT data FROM bltcg_json_store WHERE namespace=%s", (namespace,)).fetchone()
    return row[0] if row else default


def set_json(namespace: str, value: Any):
    if not ENABLED:
        raise RuntimeError("DATABASE_URL is not configured")
    with _connect() as conn:
        conn.execute("""
            INSERT INTO bltcg_json_store(namespace, data, updated_at)
            VALUES (%s, %s::jsonb, NOW())
            ON CONFLICT(namespace) DO UPDATE
            SET data=EXCLUDED.data, updated_at=NOW()
        """, (namespace, json.dumps(value, ensure_ascii=False)))


def reserve_serials(count: int, floor: int = 0) -> list[int]:
    if count <= 0:
        return []
    with _connect() as conn:
        row = conn.execute("""
            INSERT INTO bltcg_counters(name, last_value) VALUES ('card_copy_serial', %s)
            ON CONFLICT(name) DO UPDATE
              SET last_value = GREATEST(bltcg_counters.last_value, %s) + %s
            RETURNING last_value
        """, (floor + count, floor, count)).fetchone()
        end = int(row[0])
    return list(range(end - count + 1, end + 1))


def arena_insert(row: dict) -> bool:
    cols = ("match_id", "ts", "challenger", "opponent", "challenger_team", "opponent_team",
            "challenger_elo", "opponent_elo", "score_c", "score_o", "result", "elo_change",
            "elo_after", "coins", "opponent_snapshot")
    with _connect() as conn:
        cur = conn.execute(
            f"INSERT INTO arena_matches({','.join(cols)}) VALUES ({','.join(['%s'] * len(cols))}) ON CONFLICT(match_id) DO NOTHING",
            [row[c] for c in cols])
        return cur.rowcount == 1


def arena_delete(match_id: str):
    with _connect() as conn:
        conn.execute("DELETE FROM arena_matches WHERE match_id=%s", (match_id,))


def arena_recent(uid: str, limit: int) -> set[str]:
    with _connect() as conn:
        rows = conn.execute("SELECT opponent FROM arena_matches WHERE challenger=%s ORDER BY ts DESC LIMIT %s",
                            (uid, limit)).fetchall()
    return {r[0] for r in rows}


def import_document(namespace: str, value: Any):
    """Idempotent import: never overwrites an already-present namespace."""
    if not ENABLED:
        raise RuntimeError("DATABASE_URL is not configured")
    with _connect() as conn:
        conn.execute("""
            INSERT INTO bltcg_json_store(namespace, data) VALUES (%s, %s::jsonb)
            ON CONFLICT(namespace) DO NOTHING
        """, (namespace, json.dumps(value, ensure_ascii=False)))


def import_counter(last_value: int):
    with _connect() as conn:
        conn.execute("""
            INSERT INTO bltcg_counters(name, last_value) VALUES ('card_copy_serial', %s)
            ON CONFLICT(name) DO UPDATE SET last_value=GREATEST(bltcg_counters.last_value, EXCLUDED.last_value)
        """, (int(last_value),))


def import_arena_rows(rows):
    if not rows:
        return 0
    cols = ("match_id", "ts", "challenger", "opponent", "challenger_team", "opponent_team",
            "challenger_elo", "opponent_elo", "score_c", "score_o", "result", "elo_change",
            "elo_after", "coins", "opponent_snapshot")
    inserted = 0
    with _connect() as conn:
        for row in rows:
            cur = conn.execute(
                f"INSERT INTO arena_matches({','.join(cols)}) VALUES ({','.join(['%s'] * len(cols))}) ON CONFLICT(match_id) DO NOTHING",
                [row[c] for c in cols])
            inserted += cur.rowcount
    return inserted
