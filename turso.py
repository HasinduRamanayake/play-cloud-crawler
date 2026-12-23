"""Copy new results to a Turso database over its HTTP API.

Needs two environment variables (GitHub repository secrets):
    TURSO_DATABASE_URL   e.g. libsql://play-games-yourname.turso.io
    TURSO_AUTH_TOKEN     a database token
Without them the sync is skipped and the crawl still works.

Tables written:
    game          one row per game found on either store
    game_fts      full-text index over title and developer, kept by triggers
    day_count     games per store, release day and genre
    crawl_status  one row per store: totals and which release days are complete
"""
import os
import time

import requests

import state

BATCH = 100  # statements per HTTP call

# When a game first reached this database. Results arrive hours after a page
# was opened, so opened_at cannot answer "what is new since I last looked".
_COLUMNS = {**state.NEW_COLUMNS, "added_at": "TEXT"}

_CREATE = [
    """CREATE TABLE IF NOT EXISTS game (
        app_id TEXT PRIMARY KEY, title TEXT, category TEXT, developer TEXT, developer_id TEXT,
        website TEXT, released_on TEXT, updated_on TEXT, installs TEXT, price TEXT,
        contains_ads INTEGER, content_rating TEXT, rating REAL, rating_count INTEGER,
        first_set TEXT, opened_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS day_count (
        store TEXT NOT NULL, day TEXT NOT NULL, genre TEXT NOT NULL, games INTEGER NOT NULL,
        PRIMARY KEY (store, day, genre)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS crawl_status (
        store TEXT PRIMARY KEY, covered_from TEXT, covered_through TEXT,
        pending INTEGER, games_total INTEGER, updated_at TEXT)""",
]
_INDEXES = [
    "CREATE INDEX IF NOT EXISTS game_released ON game (released_on)",
    "CREATE INDEX IF NOT EXISTS game_store_released ON game (store, released_on)",
    "CREATE INDEX IF NOT EXISTS game_developer ON game (store, developer_id)",
    "CREATE INDEX IF NOT EXISTS game_bundle ON game (bundle_id) WHERE bundle_id IS NOT NULL",
]
_FTS = [
    "CREATE VIRTUAL TABLE IF NOT EXISTS game_fts USING fts5(title, developer, content='game', content_rowid='rowid')",
    "INSERT INTO game_fts(game_fts) VALUES ('rebuild')",
    """CREATE TRIGGER IF NOT EXISTS game_fts_insert AFTER INSERT ON game BEGIN
        INSERT INTO game_fts(rowid, title, developer) VALUES (new.rowid, new.title, new.developer); END""",
    """CREATE TRIGGER IF NOT EXISTS game_fts_delete AFTER DELETE ON game BEGIN
        INSERT INTO game_fts(game_fts, rowid, title, developer)
        VALUES ('delete', old.rowid, old.title, old.developer); END""",
    """CREATE TRIGGER IF NOT EXISTS game_fts_update AFTER UPDATE OF title, developer ON game
        WHEN old.title IS NOT new.title OR old.developer IS NOT new.developer BEGIN
        INSERT INTO game_fts(game_fts, rowid, title, developer)
        VALUES ('delete', old.rowid, old.title, old.developer);
        INSERT INTO game_fts(rowid, title, developer) VALUES (new.rowid, new.title, new.developer); END""",
]


def _arg(value):
    if value is None:
        return {"type": "null"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(int(value))}  # integers travel as strings
    if isinstance(value, float):
        return {"type": "float", "value": value}
    return {"type": "text", "value": str(value)}


class Database:
    def __init__(self, url, token):
        self.base = "https://" + url.split("://", 1)[-1].rstrip("/")
        self.token = token

    def run(self, statements):
        """Execute (sql, args) pairs in one call and one transaction (for
        speed). Raises if any fails. The others may still be committed, so
        callers send only statements that can be repeated. Returns the rows
        of each statement."""
        execute = lambda sql, args=(): {"type": "execute", "stmt": {"sql": sql, "args": [_arg(a) for a in args]}}
        body = {"requests": [execute("BEGIN IMMEDIATE")] + [execute(*s) for s in statements]
                + [execute("COMMIT"), {"type": "close"}]}
        for attempt in (1, 2, 3):
            try:
                resp = requests.post(self.base + "/v2/pipeline", json=body, timeout=120,
                                     headers={"Authorization": f"Bearer {self.token}"})
                resp.raise_for_status()
                results = resp.json()["results"]
                failed = [r for r in results if r.get("type") != "ok"]
                if failed:
                    raise RuntimeError(f"Turso statement failed: {str(failed[0])[:300]}")
                break
            except (requests.RequestException, RuntimeError):
                # A dropped connection, or the other store's job holding the lock.
                if attempt == 3:
                    raise
                time.sleep(5 * attempt)
        return [[[cell.get("value") for cell in row] for row in r["response"]["result"]["rows"]]
                for r in results[1:-2]]


def _prepare(db):
    """Create what is missing, and bring an older database up to date."""
    db.run([(sql,) for sql in _CREATE])
    columns, fts = db.run([("PRAGMA table_info(game)",),
                           ("SELECT name FROM sqlite_master WHERE name = 'game_fts_update'",)])
    have = {row[1] for row in columns}
    added = [(f"ALTER TABLE game ADD COLUMN {name} {kind}",)
             for name, kind in _COLUMNS.items() if name not in have]
    db.run(added + [(sql,) for sql in _INDEXES])
    if not fts:
        try:
            db.run([(sql,) for sql in _FTS])
        except Exception as exc:  # search is worth less than the data: carry on without it
            print(f"  text index not created, will retry next run: {exc}")


def sync(con, store, pending, coverage):
    url, token = os.environ.get("TURSO_DATABASE_URL", "").strip(), os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    if not url or not token:
        return "skipped (TURSO_DATABASE_URL and TURSO_AUTH_TOKEN are not set)"
    db = Database(url, token)
    _prepare(db)
    columns = state.GAME_COLUMNS
    # An upsert, not INSERT OR REPLACE: a replace would skip the delete
    # trigger and leave stale entries in the text index.
    upsert = (f"INSERT INTO game ({', '.join(columns)}, added_at) VALUES ({', '.join('?' * len(columns))}, ?)"
              f" ON CONFLICT (app_id) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in columns[1:])}")
    sent = 0
    while True:
        rows = con.execute(f"SELECT {', '.join(columns)} FROM game INDEXED BY game_unsynced"
                           " WHERE synced = 0 LIMIT ?", (BATCH,)).fetchall()
        if not rows:
            break
        db.run([(upsert, [*row, state.now()]) for row in rows])
        con.executemany("UPDATE game SET synced = 1 WHERE app_id = ?", [(row[0],) for row in rows])
        con.commit()
        sent += len(rows)
    _sync_day_counts(con, db)
    cov = coverage or (None, None)
    total = con.execute("SELECT COUNT(*) FROM game").fetchone()[0]
    db.run([("INSERT OR REPLACE INTO crawl_status VALUES (?, ?, ?, ?, ?, ?)",
             [store, cov[0], cov[1], pending, total, state.now()])])
    return f"{sent} games sent"


def _sync_day_counts(con, db):
    """Recount the release days that changed since the last sync."""
    while True:
        days = con.execute("SELECT store, day FROM dirty_day LIMIT 20").fetchall()
        if not days:
            return
        statements = []
        for store, day in days:
            statements.append(("DELETE FROM day_count WHERE store = ? AND day = ?", [store, day]))
            statements += [("INSERT INTO day_count VALUES (?, ?, ?, ?)", [store, day, genre, n])
                           for genre, n in con.execute(
                               "SELECT COALESCE(genre, 'Other'), COUNT(*) FROM game"
                               " WHERE released_on = ? AND store = ? GROUP BY 1", (day, store))]
        db.run(statements)
        con.executemany("DELETE FROM dirty_day WHERE store = ? AND day = ?", [tuple(d) for d in days])
        con.commit()
