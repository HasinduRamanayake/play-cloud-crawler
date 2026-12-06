"""Copy new results to a Turso database over its HTTP API.

Needs two environment variables (GitHub repository secrets):
    TURSO_DATABASE_URL   e.g. libsql://play-games-yourname.turso.io
    TURSO_AUTH_TOKEN     a database token
Without them the sync is skipped and the crawl still works.

Tables written:
    game       one row per game found, keyed by package name
    coverage   one row: which release days are complete
"""
import os

import requests

import state

BATCH = 100  # statements per HTTP call

_TABLES = [
    """CREATE TABLE IF NOT EXISTS game (
        app_id TEXT PRIMARY KEY, title TEXT, category TEXT, developer TEXT, developer_id TEXT,
        website TEXT, released_on TEXT, updated_on TEXT, installs TEXT, price TEXT,
        contains_ads INTEGER, content_rating TEXT, rating REAL, rating_count INTEGER,
        first_set TEXT, opened_at TEXT)""",
    "CREATE INDEX IF NOT EXISTS game_released ON game (released_on)",
    """CREATE TABLE IF NOT EXISTS coverage (
        id INTEGER PRIMARY KEY CHECK (id = 1), covered_from TEXT, covered_through TEXT,
        covering_set TEXT, pending_packages INTEGER, games_total INTEGER, updated_at TEXT)""",
]


def _arg(value):
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool) or isinstance(value, int):
        return {"type": "integer", "value": str(int(value))}  # integers travel as strings
    if isinstance(value, float):
        return {"type": "float", "value": value}
    return {"type": "text", "value": str(value)}


def _run(base, token, statements):
    """Execute (sql, args) pairs in one call. Raises if any statement fails."""
    body = {"requests": [{"type": "execute", "stmt": {"sql": sql, "args": [_arg(a) for a in args]}}
                         for sql, args in statements] + [{"type": "close"}]}
    resp = requests.post(base + "/v2/pipeline", json=body, timeout=60,
                         headers={"Authorization": f"Bearer {token}"})
    resp.raise_for_status()
    for result in resp.json().get("results", []):
        if result.get("type") != "ok":
            raise RuntimeError(f"Turso statement failed: {str(result)[:300]}")


def sync(con):
    url, token = os.environ.get("TURSO_DATABASE_URL", "").strip(), os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    if not url or not token:
        return "skipped (TURSO_DATABASE_URL and TURSO_AUTH_TOKEN are not set)"
    base = "https://" + url.split("://", 1)[-1].rstrip("/")
    _run(base, token, [(sql, []) for sql in _TABLES])
    columns = state.GAME_COLUMNS
    upsert = (f"INSERT OR REPLACE INTO game ({', '.join(columns)})"
              f" VALUES ({', '.join('?' * len(columns))})")
    sent = 0
    while True:
        rows = con.execute(f"SELECT {', '.join(columns)} FROM game INDEXED BY game_unsynced"
                           " WHERE synced = 0 LIMIT ?", (BATCH,)).fetchall()
        if not rows:
            break
        _run(base, token, [(upsert, list(row)) for row in rows])
        con.executemany("UPDATE game SET synced = 1 WHERE app_id = ?", [(row[0],) for row in rows])
        con.commit()
        sent += len(rows)
    cov = state.coverage(con) or (None, None, None)
    _run(base, token, [(
        "INSERT OR REPLACE INTO coverage VALUES (1, ?, ?, ?, ?, ?, ?)",
        [cov[0], cov[1], cov[2], state.pending_count(con),
         con.execute("SELECT COUNT(*) FROM game").fetchone()[0], state.now()])])
    return f"{sent} games sent"
