"""One-time, safe migration of BLTCG JSON + SQLite data into Supabase Postgres.

Run locally after setting DATABASE_URL and installing psycopg[binary].
The import is idempotent: existing database namespaces/match IDs are not overwritten.
"""
import json
import os
import sqlite3
from pathlib import Path
import supabase_storage as db

BASE = Path(__file__).resolve().parent
FILES = {
    "player_data": "player_data.json",
    "custom_cards": "custom_cards.json",
    "clubs": "clubs.json",
    "copy_counter": "copy_counter.json",
    "redeem_codes": "redeem_codes.json",
    "banned_users": "banned_users.json",
}


def main():
    if not db.ENABLED:
        raise SystemExit("Set DATABASE_URL to your Supabase PostgreSQL connection string first.")
    db.init_schema()
    for namespace, filename in FILES.items():
        path = BASE / filename
        if not path.exists():
            print(f"SKIP {filename}: file not found")
            continue
        with path.open(encoding="utf-8") as f:
            payload = json.load(f)
        db.import_document(namespace, payload)
        print(f"IMPORTED {filename}: {len(payload) if hasattr(payload, '__len__') else 'ok'} entries (existing namespace preserved)")
        if namespace == "copy_counter":
            db.import_counter(int(payload.get("last", 0)))

    arena_path = BASE / "arena.db"
    if arena_path.exists():
        con = sqlite3.connect(str(arena_path))
        con.row_factory = sqlite3.Row
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "arena_matches" in tables:
                rows = [dict(r) for r in con.execute("SELECT * FROM arena_matches")]
                added = db.import_arena_rows(rows)
                print(f"IMPORTED arena.db: {len(rows)} rows found, {added} new rows inserted")
            else:
                print("SKIP arena.db: arena_matches table not found")
        finally:
            con.close()
    print("Migration finished. Original JSON and SQLite files were not modified.")


if __name__ == "__main__":
    main()
