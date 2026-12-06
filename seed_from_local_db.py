"""Build a starting state file from an existing local crawl database, so the
cloud crawler does not have to spend its first set building a baseline.

    python seed_from_local_db.py path/to/crawl.sqlite3

The source needs `app`, `snapshot` and `sitemap_set` tables as written by
the desktop crawler this project grew out of.

Writes state/state.sqlite3 and state/state.sqlite3.gz. Upload the .gz file
to the crawler repo's `crawl-state` release before the first run.

Carried over: every Play package name seen, which of them are new listings
still to open, and the games already opened. The read position is not
carried over: the cloud crawler reads the current set from the start, which
finds nothing twice.
"""
import gzip
import json
import shutil
import sqlite3
import sys

import state


def main(source):
    if state.STATE_PATH.exists():
        sys.exit(f"{state.STATE_PATH} already exists; move it away first")
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=120)
    src.row_factory = sqlite3.Row
    baseline = src.execute("SELECT MIN(set_id) FROM sitemap_set WHERE completed_at IS NOT NULL").fetchone()[0]
    if not baseline:
        sys.exit("the source database has no fully read sitemap set to use as a baseline")
    con = state.connect()
    state.set_meta(con, "baseline_set", baseline)
    state.set_meta(con, "seeded_at", state.now())

    def rows():
        for r in src.execute("SELECT app_id, first_sitemap_set, discovered_via, is_game FROM app WHERE store='play'"):
            if r["discovered_via"] != "sitemap":
                status = state.BASELINE          # baseline, or found another way: not the sitemap's to open
            elif r["is_game"] is None:
                status = state.PENDING
            else:
                status = state.GAME if r["is_game"] else state.NOT_GAME
            yield r["app_id"], r["first_sitemap_set"], status
    con.executemany("INSERT OR IGNORE INTO pkg VALUES (?, ?, ?)", rows())

    games = 0
    for r in src.execute(
            "SELECT a.app_id, a.first_sitemap_set, a.store_release_date,"
            " (SELECT fields FROM snapshot n WHERE n.store='play' AND n.app_id=a.app_id AND n.status='ok'"
            "  ORDER BY fetched_at DESC LIMIT 1) fields,"
            " (SELECT MAX(fetched_at) FROM snapshot n WHERE n.store='play' AND n.app_id=a.app_id) opened_at"
            " FROM app a WHERE a.store='play' AND a.discovered_via='sitemap' AND a.is_game=1"):
        f = json.loads(r["fields"]) if r["fields"] else {}
        record = {
            "app_id": r["app_id"], "title": f.get("title"), "category": f.get("category"),
            "developer": f.get("developer_name"), "developer_id": f.get("developer_id"),
            "website": f.get("website"), "released_on": r["store_release_date"],
            "updated_on": f.get("updated_utc"), "installs": f.get("installs"),
            "price": None if f.get("price") is None else str(f.get("price")),
            "contains_ads": int(bool(f.get("contains_ads"))), "content_rating": f.get("content_rating"),
            "rating": float(f["rating"]) if f.get("rating") else None,
            "rating_count": int(f["rating_count"]) if f.get("rating_count") else None,
            "first_set": r["first_sitemap_set"], "opened_at": r["opened_at"],
        }
        con.execute(f"INSERT OR REPLACE INTO game ({', '.join(state.GAME_COLUMNS)}, synced)"
                    f" VALUES ({', '.join('?' * len(state.GAME_COLUMNS))}, 0)",
                    [record[c] for c in state.GAME_COLUMNS])
        games += 1
    con.commit()
    total = con.execute("SELECT COUNT(*) FROM pkg").fetchone()[0]
    pending = state.pending_count(con)
    con.execute("VACUUM")
    con.close()
    with open(state.STATE_PATH, "rb") as raw, gzip.open(f"{state.STATE_PATH}.gz", "wb", compresslevel=1) as out:
        shutil.copyfileobj(raw, out, 1 << 20)
    print(f"baseline {baseline}: {total} packages, {pending} waiting to be opened, {games} games carried over")
    print(f"wrote {state.STATE_PATH}.gz")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
