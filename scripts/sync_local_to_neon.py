#!/usr/bin/env python3
"""
Sync a subset of bookmarks & documents from the LOCAL Postgres DB to Neon.

Migrates newest-first (by document.created_at), starting with a small subset so
you can validate before moving everything. Re-running with a larger --limit is
safe: existing rows are skipped (ON CONFLICT DO NOTHING) unless --update is given.

For each selected document it also carries over the rows it depends on / owns,
in foreign-key-safe order:

    users (referenced) -> research_session (referenced) -> document
      -> bookmarks (document-scoped) -> embedding (source_type='document')

Special column types (pgvector `vector`, full-text `tsvector`, `json`/`jsonb`)
are round-tripped through text so their values transfer intact. After copying,
serial sequences on the target are advanced past the migrated ids so new rows
created on Neon won't collide.

Usage (run from repo root or anywhere):

    # dry run — show what the first 10 newest docs would bring over
    python scripts/sync_local_to_neon.py --limit 10 --dry-run

    # actually migrate the 10 newest docs + their bookmarks/embeddings
    python scripts/sync_local_to_neon.py --limit 10

    # migrate the next older batch (docs 11..30), skipping already-synced rows
    python scripts/sync_local_to_neon.py --limit 20 --offset 10

    # refresh already-migrated rows with the latest local values
    python scripts/sync_local_to_neon.py --limit 10 --update

Defaults:
    --source  local:  postgresql://app:2214@127.0.0.1:5432/icog_dev_db
    --target  Neon:   DATABASE_URL from backend/.env
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from dotenv import dotenv_values

DEFAULT_SOURCE = "postgresql://app:2214@127.0.0.1:5432/icog_dev_db"

# Column udt_names that must be round-tripped through text to copy cleanly.
_TEXT_ROUNDTRIP = {"vector", "tsvector", "json", "jsonb"}

# Tables copied, in FK-safe insert order. `id` is the conflict key for all of them.
ORDER = ["users", "research_session", "document", "bookmarks", "embedding"]


def _repo_backend_env() -> Path:
    # scripts/ lives at the repo root; backend/.env sits next to it.
    return Path(__file__).resolve().parent.parent / "backend" / ".env"


def _default_target() -> str | None:
    env = dotenv_values(_repo_backend_env())
    return env.get("DATABASE_URL")


def _to_libpq(url: str) -> str:
    """psycopg wants a bare postgresql:// URL — drop any +driver suffix."""
    if url.startswith("postgresql+"):
        scheme, rest = url.split("://", 1)
        return "postgresql://" + rest
    return url


def _host(url: str) -> str:
    return (urlsplit(_to_libpq(url)).hostname or "").lower()


def _columns(cur, table: str) -> list[tuple[str, str]]:
    """Ordered (column_name, udt_name) for a public table."""
    cur.execute(
        """
        SELECT column_name, udt_name
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s
        ORDER BY ordinal_position
        """,
        (table,),
    )
    return [(r[0], r[1]) for r in cur.fetchall()]


def _read_expr(name: str, udt: str) -> str:
    if udt in _TEXT_ROUNDTRIP:
        return f'"{name}"::text'
    return f'"{name}"'


def _write_expr(name: str, udt: str) -> str:
    if udt in _TEXT_ROUNDTRIP:
        return f"%({name})s::{udt}"
    return f"%({name})s"


def copy_table(
    scur,
    tcur,
    table: str,
    where_sql: str,
    params: tuple,
    *,
    update: bool,
    dry_run: bool,
) -> int:
    """Copy rows of `table` matching `where_sql` from source cursor to target cursor."""
    cols = _columns(tcur, table)
    if not cols:
        raise RuntimeError(f"target has no columns for table {table!r}")
    names = [c[0] for c in cols]

    select_list = ", ".join(_read_expr(n, u) for n, u in cols)
    scur.execute(f'SELECT {select_list} FROM "{table}" {where_sql}', params)
    rows = scur.fetchall()
    if dry_run or not rows:
        return len(rows)

    insert_cols = ", ".join(f'"{n}"' for n in names)
    placeholders = ", ".join(_write_expr(n, u) for n, u in cols)
    if update:
        sets = ", ".join(f'"{n}" = EXCLUDED."{n}"' for n in names if n != "id")
        conflict = f"DO UPDATE SET {sets}" if sets else "DO NOTHING"
    else:
        conflict = "DO NOTHING"

    sql = (
        f'INSERT INTO "{table}" ({insert_cols}) VALUES ({placeholders}) '
        f'ON CONFLICT ("id") {conflict}'
    )
    tcur.executemany(sql, [dict(zip(names, r)) for r in rows])
    return len(rows)


def reset_sequence(tcur, table: str) -> None:
    """Advance the serial sequence for table.id past the max migrated id (if any).

    Tables with a non-integer PK (e.g. users.id is a Firebase UID string) have no
    serial sequence, so pg_get_serial_sequence returns NULL and we skip them —
    this also avoids type-checking MAX(id) on a text column.
    """
    tcur.execute("SELECT pg_get_serial_sequence(%s, 'id')", (table,))
    seq = tcur.fetchone()[0]
    if not seq:
        return
    tcur.execute(
        f'SELECT setval(%s, GREATEST((SELECT COALESCE(MAX(id), 1) FROM "{table}"), 1))',
        (seq,),
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Sync latest local bookmarks/docs to Neon.")
    ap.add_argument("--source", default=DEFAULT_SOURCE, help="source DSN (local DB)")
    ap.add_argument("--target", default=_default_target(), help="target DSN (Neon); defaults to backend/.env DATABASE_URL")
    ap.add_argument("--limit", type=int, default=10, help="number of newest documents to sync (default 10)")
    ap.add_argument("--offset", type=int, default=0, help="skip this many newest documents (for paging older batches)")
    ap.add_argument("--update", action="store_true", help="refresh existing rows instead of skipping them")
    ap.add_argument("--dry-run", action="store_true", help="show what would be synced without writing")
    args = ap.parse_args()

    if not args.target:
        print("ERROR: no --target and no DATABASE_URL in backend/.env", file=sys.stderr)
        return 2

    source = _to_libpq(args.source)
    target = _to_libpq(args.target)

    if _host(source) == _host(target) and source == target:
        print("ERROR: source and target are the same database", file=sys.stderr)
        return 2

    print(f"source: {_host(source)}")
    print(f"target: {_host(target)}")
    print(f"mode  : {'DRY RUN' if args.dry_run else ('UPDATE' if args.update else 'INSERT missing')}")
    print(f"scope : newest {args.limit} documents (offset {args.offset})\n")

    with psycopg.connect(source, connect_timeout=8) as sconn, \
         psycopg.connect(target, connect_timeout=15) as tconn:
        sconn.read_only = True
        scur = sconn.cursor()
        tcur = tconn.cursor()

        # 1. Pick the newest N document ids from the source.
        scur.execute(
            """
            SELECT id FROM document
            ORDER BY created_at DESC NULLS LAST, id DESC
            OFFSET %s LIMIT %s
            """,
            (args.offset, args.limit),
        )
        doc_ids = [r[0] for r in scur.fetchall()]
        if not doc_ids:
            print("No documents match the requested range. Nothing to do.")
            return 0
        print(f"documents selected: {len(doc_ids)}  (ids {doc_ids[0]}..{doc_ids[-1]})")

        # 2. Gather referenced parents (users, research_sessions).
        scur.execute(
            "SELECT DISTINCT user_id FROM document WHERE id = ANY(%s) AND user_id IS NOT NULL",
            (doc_ids,),
        )
        user_ids = {r[0] for r in scur.fetchall()}
        scur.execute(
            "SELECT DISTINCT user_id FROM bookmarks WHERE document_id = ANY(%s) AND user_id IS NOT NULL",
            (doc_ids,),
        )
        user_ids |= {r[0] for r in scur.fetchall()}
        scur.execute(
            "SELECT DISTINCT research_session_id FROM document WHERE id = ANY(%s) AND research_session_id IS NOT NULL",
            (doc_ids,),
        )
        rs_ids = {r[0] for r in scur.fetchall()}

        # 3. Copy in FK-safe order.
        plan = [
            ("users", 'WHERE id = ANY(%s)', (list(user_ids),)) if user_ids else ("users", "WHERE false", ()),
            ("research_session", 'WHERE id = ANY(%s)', (list(rs_ids),)) if rs_ids else ("research_session", "WHERE false", ()),
            ("document", "WHERE id = ANY(%s)", (doc_ids,)),
            ("bookmarks", "WHERE document_id = ANY(%s)", (doc_ids,)),
            ("embedding", "WHERE source_type = 'document' AND source_id = ANY(%s)", (doc_ids,)),
        ]

        counts: dict[str, int] = {}
        for table, where_sql, params in plan:
            n = copy_table(scur, tcur, table, where_sql, params, update=args.update, dry_run=args.dry_run)
            counts[table] = n
            print(f"  {table:18s} {n:6d} rows {'(would copy)' if args.dry_run else 'copied'}")

        if args.dry_run:
            tconn.rollback()
            print("\nDry run only — nothing was written.")
            return 0

        # 4. Keep serial sequences ahead of migrated ids.
        for table in ORDER:
            reset_sequence(tcur, table)

        tconn.commit()
        print("\nCommitted. Sequences advanced. ✅")
        print("Re-run with a larger --limit (or --offset) to bring over older items.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
