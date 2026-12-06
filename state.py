"""The crawler's state: one SQLite file, saved between runs as a release
asset. It holds every package name ever seen (so a new one can be
recognised), the read position in the current sitemap set, and the games
found."""
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "state" / "state.sqlite3"

# pkg.status
BASELINE = None   # listed before the baseline was complete; never opened
PENDING = 0       # new listing, page not opened yet
GAME = 1
NOT_GAME = 2
MISSING = 3       # page not found in the US store, or unreadable

GAME_COLUMNS = ["app_id", "title", "category", "developer", "developer_id", "website",
                "released_on", "updated_on", "installs", "price", "contains_ads",
                "content_rating", "rating", "rating_count", "first_set", "opened_at"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS pkg (
    app_id TEXT PRIMARY KEY,
    first_set TEXT,            -- first sitemap set that listed it
    status INTEGER             -- NULL baseline | 0 pending | 1 game | 2 not a game | 3 missing
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS pkg_pending ON pkg (first_set) WHERE status = 0;
CREATE TABLE IF NOT EXISTS sitemap_set (
    set_id TEXT PRIMARY KEY,
    total_files INTEGER NOT NULL,
    first_seen TEXT NOT NULL,
    next_file INTEGER NOT NULL DEFAULT 0,   -- position in the sorted file list
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS failed_file (
    set_id TEXT NOT NULL, position INTEGER NOT NULL, PRIMARY KEY (set_id, position)
);
CREATE TABLE IF NOT EXISTS game (
    app_id TEXT PRIMARY KEY, title TEXT, category TEXT, developer TEXT, developer_id TEXT,
    website TEXT, released_on TEXT, updated_on TEXT, installs TEXT, price TEXT,
    contains_ads INTEGER, content_rating TEXT, rating REAL, rating_count INTEGER,
    first_set TEXT, opened_at TEXT, synced INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS game_released ON game (released_on);
CREATE INDEX IF NOT EXISTS game_unsynced ON game (app_id) WHERE synced = 0;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

COVERAGE_MARGIN_DAYS = 3   # days Google is allowed to take to list a release


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path=None):
    path = Path(path or STATE_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    con.commit()
    return con


def get_meta(con, key):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(con, key, value):
    con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))


def pending_count(con, through_set=None):
    if through_set:
        return con.execute("SELECT COUNT(*) FROM pkg INDEXED BY pkg_pending WHERE status = 0"
                           " AND first_set <= ?", (through_set,)).fetchone()[0]
    return con.execute("SELECT COUNT(*) FROM pkg INDEXED BY pkg_pending WHERE status = 0").fetchone()[0]


def coverage(con):
    """Release days the sitemap accounts for, as (first_day, last_day,
    set_id), or None. A set covers releases once it is fully read and every
    new package first listed in it or earlier has been opened. The window
    starts the day after the baseline set (its packages are never opened)
    and ends COVERAGE_MARGIN_DAYS before the covering set's date."""
    baseline = get_meta(con, "baseline_set")
    if not baseline:
        return None
    done = [r[0] for r in con.execute(
        "SELECT set_id FROM sitemap_set WHERE completed_at IS NOT NULL AND set_id > ?"
        " ORDER BY set_id DESC", (baseline,))]
    for set_id in done:
        if pending_count(con, set_id) == 0:
            first, last = con.execute(
                "SELECT date(?, '+1 day'), date(?, ?)",
                (baseline[:10], set_id[:10], f"-{COVERAGE_MARGIN_DAYS} day")).fetchone()
            return (first, last, set_id) if first <= last else None
    return None
