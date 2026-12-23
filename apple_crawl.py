"""One Apple App Store run, built to be stopped and resumed.

    python apple_crawl.py --minutes 150

Reads Apple's public new-app sitemap for app ids, then asks Apple's public
lookup API (150 apps a call) which are games and when they were released.
Uses its own state file, so it never waits for the Google Play crawl.
"""
import argparse
import csv
import gzip
import re
import time
from datetime import datetime, timedelta, timezone

import requests

import state
import turso
from playstore import USER_AGENT, Refused

INDEX = "https://apps.apple.com/sitemaps_apps_index_new-app_1.xml"
GAMES = 6014                    # Apple's genre id for Games
SUBGENRES = range(7001, 7020)   # its game subgenres: Action, Puzzle, ...
GENRE_NAMES = {"Roleplaying": "Role Playing"}   # where Google Play spells it differently
LOOKUP_BATCH = 150
SITEMAP_DELAY = 0.5
LOOKUP_DELAY = 3.2              # Apple asks for about 20 calls a minute
MAX_ATTEMPTS = 3                # lookups of an app the US store does not return, a day apart
COUNTRY = "us"
STATE_PATH = state.ROOT / "state" / "apple.sqlite3"

# Allowed by robots.txt on both hosts. The new-applications feed is not
# used: itunes.apple.com disallows /*/rss/*.
_ALLOWED = [re.compile(p) for p in (
    r"^https://apps\.apple\.com/sitemaps_apps_[\w.\-]+$",
    r"^https://itunes\.apple\.com/lookup\?id=[\d,]+&country=\w\w$",
)]
_LOC_ID = re.compile(r"<loc>[^<]*/id(\d+)")

SCHEMA = """
CREATE TABLE IF NOT EXISTS apple_app (
    app_id TEXT PRIMARY KEY,
    first_seen TEXT NOT NULL,
    status INTEGER NOT NULL DEFAULT 0,   -- as pkg.status: 0 pending | 1 game | 2 not a game | 3 missing
    attempts INTEGER NOT NULL DEFAULT 0,
    checked_at TEXT
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS apple_pending ON apple_app (attempts, first_seen) WHERE status = 0;
"""

_session = requests.Session()
_session.headers["User-Agent"] = USER_AGENT
_last_request = 0.0


def get(url, delay):
    global _last_request
    if not any(p.match(url) for p in _ALLOWED):
        raise ValueError(f"URL is outside the crawl allowlist: {url[:120]}")
    for attempt in (1, 2, 3):
        time.sleep(max(0, _last_request + delay - time.monotonic()))
        _last_request = time.monotonic()
        try:
            resp = _session.get(url, timeout=60)
        except requests.RequestException:
            if attempt == 3:
                raise
            time.sleep(10 * attempt)
            continue
        if resp.status_code in (403, 429):
            if attempt == 3:
                raise Refused(f"HTTP {resp.status_code} from Apple")
            time.sleep(60 * attempt)   # the lookup API answers 403 when asked too fast
            continue
        if resp.status_code >= 500 and attempt < 3:
            time.sleep(10 * attempt)
            continue
        resp.raise_for_status()
        return resp


def _text(resp):
    body = resp.content
    return (gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body).decode("utf-8", "replace")


def read_sitemap(con, stats, deadline):
    """Add unseen app ids, looking them up as they arrive so results do not
    wait for the last file. Returns True when every file was read."""
    files = re.findall(r"<loc>(.*?)</loc>", _text(get(INDEX, SITEMAP_DELAY)))
    if not files:
        raise RuntimeError("Apple's sitemap index has an unexpected format")
    complete = True
    for n, url in enumerate(files, 1):
        if time.monotonic() > deadline:
            return False
        try:
            ids = set(_LOC_ID.findall(_text(get(url, SITEMAP_DELAY))))
        except Refused:
            raise
        except Exception as exc:
            print(f"  sitemap file failed: {url[-30:]} ({type(exc).__name__})")
            complete = False
            continue
        before = con.total_changes
        con.executemany("INSERT OR IGNORE INTO apple_app (app_id, first_seen) VALUES (?, ?)",
                        [(i, state.now()) for i in ids])
        stats["new"] += con.total_changes - before
        stats["files"] += 1
        con.commit()
        while untried(con) >= LOOKUP_BATCH and time.monotonic() < deadline:
            look_up(con, [r[0] for r in con.execute(
                "SELECT app_id FROM apple_app INDEXED BY apple_pending WHERE status = 0 AND attempts = 0"
                " LIMIT ?", (LOOKUP_BATCH,))], stats)
        if n % 100 == 0:
            print(f"  {n}/{len(files)} sitemap files, {stats['new']} new apps, {stats['games']} games")
    return complete


def to_record(item):
    subgenres = [name for name, gid in zip(item.get("genres", []), item.get("genreIds", []))
                 if int(gid) in SUBGENRES]
    count = item.get("userRatingCount") or None
    updated = (item.get("currentVersionReleaseDate") or "")[:10] or None
    return {
        "app_id": str(item["trackId"]), "store": "apple", "title": item.get("trackName"),
        "genre": GENRE_NAMES.get(subgenres[0], subgenres[0]) if subgenres else None,
        "category": "; ".join(item.get("genres", [])) or None,
        "icon_url": item.get("artworkUrl100"),
        "store_url": (item.get("trackViewUrl") or "").split("?")[0] or None,
        "bundle_id": item.get("bundleId"), "developer": item.get("artistName"),
        "developer_id": str(item.get("artistId") or "") or None, "website": item.get("sellerUrl"),
        "released_on": (item.get("releaseDate") or "")[:10] or None, "updated_on": updated,
        "price": None if item.get("price") is None else f"{item['price']:g}",
        "content_rating": item.get("trackContentRating"),
        "rating": float(item["averageUserRating"]) if count and item.get("averageUserRating") else None,
        "rating_count": count, "opened_at": state.now(),
    }


def look_up(con, ids, stats):
    resp = get(f"https://itunes.apple.com/lookup?id={','.join(ids)}&country={COUNTRY}", LOOKUP_DELAY)
    returned = set()
    for item in resp.json().get("results", []):
        app_id = str(item.get("trackId"))
        if app_id not in ids:
            continue
        returned.add(app_id)
        # Primary genre only: many utilities list Games as a secondary genre.
        is_game = item.get("primaryGenreId") == GAMES
        con.execute("UPDATE apple_app SET status=?, checked_at=? WHERE app_id=?",
                    (state.GAME if is_game else state.NOT_GAME, state.now(), app_id))
        if is_game:
            state.save_game(con, to_record(item))
            stats["games"] += 1
    for app_id in set(ids) - returned:
        # Not sold in this storefront, or not live yet. An app already known
        # as a game keeps its status.
        con.execute("UPDATE apple_app SET attempts=attempts+1, checked_at=?,"
                    " status=CASE WHEN status=0 AND attempts+1 >= ? THEN 3 ELSE status END WHERE app_id=?",
                    (state.now(), MAX_ATTEMPTS, app_id))
        stats["missing"] += 1
    stats["looked_up"] += len(ids)
    con.commit()


def due(con):
    """Apps to look up now: new ones newest first, then retries that have
    waited a day, then games not released when last checked (pre-orders)."""
    yesterday = (datetime.now(timezone.utc) - timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ids = [r[0] for r in con.execute(
        "SELECT app_id FROM apple_app INDEXED BY apple_pending WHERE status = 0"
        " AND (attempts = 0 OR checked_at < ?) ORDER BY attempts, first_seen DESC", (yesterday,))]
    ids += [r[0] for r in con.execute(
        "SELECT app_id FROM game WHERE released_on >= date(opened_at) AND opened_at < ?", (yesterday,))]
    return ids


def untried(con):
    return con.execute("SELECT COUNT(*) FROM apple_app INDEXED BY apple_pending"
                       " WHERE status = 0 AND attempts = 0").fetchone()[0]


def crawl(con, minutes):
    deadline = time.monotonic() + minutes * 60
    stats = dict(files=0, new=0, looked_up=0, games=0, missing=0)
    try:
        started = state.now()
        # Apps left over from an earlier run go first, so a short budget
        # still turns known ids into games.
        complete = False
        for phase in ("leftovers", "new"):
            if phase == "new":
                complete = read_sitemap(con, stats, deadline)
            ids = due(con)
            for start in range(0, len(ids), LOOKUP_BATCH):
                if time.monotonic() > deadline:
                    return "time budget used", stats
                look_up(con, ids[start:start + LOOKUP_BATCH], stats)
                if start // LOOKUP_BATCH % 50 == 49:
                    print(f"  {start + LOOKUP_BATCH}/{len(ids)} looked up, {stats['games']} games")
        if complete and not untried(con):
            if not state.get_meta(con, "first_full_read"):
                state.set_meta(con, "first_full_read", started)
            state.set_meta(con, "last_full_read", started)
            return "sitemap fully read and looked up", stats
        return "time budget used" if time.monotonic() > deadline else "finished with some files unread", stats
    except Refused as exc:
        return f"stopped: {exc}", stats
    except Exception as exc:
        return f"stopped: {type(exc).__name__}: {exc}", stats
    finally:
        con.commit()


def coverage(con):
    """Release days that are complete, as (first, last), or None. Starts at
    the first full read, which is cautious: Apple's sitemap also lists
    earlier releases, but how far back it is complete is not known."""
    first, last = state.get_meta(con, "first_full_read"), state.get_meta(con, "last_full_read")
    if not last:
        return None
    end = con.execute("SELECT date(?, ?)", (last[:10], f"-{state.COVERAGE_MARGIN_DAYS} day")).fetchone()[0]
    return (first[:10], end) if first[:10] <= end else None


def write_status(con, outcome, stats, sync_note, path):
    cov = coverage(con)
    lines = [
        "# Apple App Store crawl status", "",
        f"Last run finished {state.now()}: {outcome}.", "",
        f"- This run: {stats['files']} sitemap files read, {stats['new']} new apps found,"
        f" {stats['looked_up']} apps looked up, {stats['games']} games, {stats['missing']} not in the US store.",
        f"- Database sync: {sync_note}.",
        f"- New apps waiting to be looked up: {untried(con)}.",
        f"- Games found in total: {con.execute('SELECT COUNT(*) FROM game').fetchone()[0]}.",
        "- Release days covered: " + (f"{cov[0]} to {cov[1]}." if cov else "none yet; counts are a floor."),
        "", "## Games by release day (latest 21 days with games)", "",
        "| Released | Games found |", "|---|---|",
    ]
    lines += [f"| {r[0]} | {r[1]} |" for r in con.execute(
        "SELECT released_on, COUNT(*) FROM game WHERE released_on <= date('now') GROUP BY 1 ORDER BY 1 DESC LIMIT 21")]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--minutes", type=float, default=150, help="time budget for this run")
    parser.add_argument("--state", default=None, help="state file (default state/apple.sqlite3)")
    args = parser.parse_args()
    con = state.connect(args.state or STATE_PATH)
    con.executescript(SCHEMA)
    outcome, stats = crawl(con, args.minutes)
    print(f"run ended: {outcome}; {stats}")
    try:
        sync_note = turso.sync(con, "apple", untried(con), coverage(con))
    except Exception as exc:  # results stay marked unsynced and go up with the next run
        sync_note = f"failed, will retry next run ({type(exc).__name__}: {exc})"
    print(f"database sync: {sync_note}")
    with gzip.open(state.ROOT / "state" / "apple_games.csv.gz", "wt", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(state.GAME_COLUMNS)
        writer.writerows(con.execute(
            f"SELECT {', '.join(state.GAME_COLUMNS)} FROM game ORDER BY released_on DESC, app_id"))
    write_status(con, outcome, stats, sync_note, state.ROOT / "status-apple.md")
    con.close()


if __name__ == "__main__":
    main()
