"""One crawl run, built to be stopped and resumed.

    python crawl.py --minutes 270

Each run reads the next files of the current Google Play sitemap set and
opens the store page of every package no earlier read has listed. It stops
when the time budget is used, when there is nothing left to do, or when
Google Play refuses requests. Progress is committed to the state file as it
goes, so the next run carries on from the same place.
"""
import argparse
import csv
import gzip
import time

import playstore
import state
import turso

FILES_PER_BATCH = 100       # sitemap files read between page batches (about 30 seconds)
PAGES_PER_BATCH = 40        # pages opened after each batch of files (about 60 seconds)
PAGES_WHEN_IDLE = 200       # pages per batch once the set is fully read
MAX_FAILURES = 5            # page failures in a row before the run stops


class SetReplaced(Exception):
    """A sitemap file is gone: Google has published a newer set. The next
    run picks the new set up; nothing is marked as read."""


def register_set(con, set_id, total):
    con.execute("INSERT OR IGNORE INTO sitemap_set (set_id, total_files, first_seen) VALUES (?, ?, ?)",
                (set_id, total, state.now()))
    con.commit()
    return con.execute("SELECT * FROM sitemap_set WHERE set_id=?", (set_id,)).fetchone()


def read_files(con, set_id, urls, count, stats):
    """Read up to `count` files: first the unread ones in order, then any
    that failed earlier. Returns False when the set has nothing left to read."""
    row = con.execute("SELECT next_file, completed_at FROM sitemap_set WHERE set_id=?", (set_id,)).fetchone()
    if row["completed_at"]:
        return False
    # Before a baseline exists nothing can be called new, so packages are only recorded.
    status = state.PENDING if state.get_meta(con, "baseline_set") else state.BASELINE
    positions = list(range(row["next_file"], min(row["next_file"] + count, len(urls))))
    retry = not positions
    if retry:
        positions = [r[0] for r in con.execute(
            "SELECT position FROM failed_file WHERE set_id=? ORDER BY position LIMIT ?", (set_id, count))]
    for position in positions:
        try:
            packages = playstore.sitemap_packages(urls[position])
            if packages is None:
                con.commit()
                raise SetReplaced(f"file {position} of set {set_id} no longer exists")
        except (playstore.Refused, SetReplaced):
            raise
        except Exception as exc:
            print(f"  sitemap file {position} failed, will retry: {type(exc).__name__}")
            con.execute("INSERT OR IGNORE INTO failed_file VALUES (?, ?)", (set_id, position))
            stats["files_failed"] += 1
            packages = None
        else:
            con.execute("DELETE FROM failed_file WHERE set_id=? AND position=?", (set_id, position))
            for package in packages:
                cur = con.execute("INSERT OR IGNORE INTO pkg (app_id, first_set, status) VALUES (?, ?, ?)",
                                  (package, set_id, status))
                stats["new"] += cur.rowcount
            stats["files"] += 1
        if not retry:
            con.execute("UPDATE sitemap_set SET next_file=? WHERE set_id=?", (position + 1, set_id))
    left = con.execute("SELECT (SELECT total_files - next_file FROM sitemap_set WHERE set_id=?)"
                       " + (SELECT COUNT(*) FROM failed_file WHERE set_id=?)", (set_id, set_id)).fetchone()[0]
    if left == 0:
        con.execute("UPDATE sitemap_set SET completed_at=? WHERE set_id=?", (state.now(), set_id))
        if not state.get_meta(con, "baseline_set"):
            state.set_meta(con, "baseline_set", set_id)
            print(f"  set {set_id} is fully read and becomes the baseline")
    con.commit()
    # A retry pass that still fails must not spin: one pass per run is enough.
    return left > 0 and not (retry and stats["files_failed"])


def open_pages(con, limit, skip, stats, deadline):
    """Open pending store pages, oldest set first. Returns False when the
    run should stop (pages keep failing)."""
    rows = con.execute("SELECT app_id, first_set FROM pkg INDEXED BY pkg_pending WHERE status = 0"
                       " ORDER BY first_set LIMIT ?", (limit + len(skip),)).fetchall()
    rows = [r for r in rows if r["app_id"] not in skip][:limit]
    failures = 0
    for n, row in enumerate(rows, 1):
        if time.monotonic() > deadline:
            break
        package = row["app_id"]
        try:
            resp = playstore.get(playstore.details_url(package), playstore.PAGE_DELAY)
        except playstore.Refused:
            con.commit()
            raise
        except Exception as exc:
            print(f"  page failed, will retry in a later run: {package} ({type(exc).__name__})")
            skip.add(package)
            failures += 1
            if failures >= MAX_FAILURES:
                con.commit()
                print(f"  {failures} pages failed in a row")
                return False
            continue
        failures = 0
        fields = playstore.parse_details(resp.text) if resp is not None else None
        if not fields or not fields["title"]:
            status = state.MISSING
        elif (fields["category"] or "").startswith("GAME"):
            status = state.GAME
            record = {**fields, "app_id": package, "first_set": row["first_set"], "opened_at": state.now()}
            con.execute(
                f"INSERT OR REPLACE INTO game ({', '.join(state.GAME_COLUMNS)}, synced)"
                f" VALUES ({', '.join('?' * len(state.GAME_COLUMNS))}, 0)",
                [record[c] for c in state.GAME_COLUMNS])
            stats["games"] += 1
        else:
            status = state.NOT_GAME
        con.execute("UPDATE pkg SET status=? WHERE app_id=?", (status, package))
        stats["pages"] += 1
        stats["missing"] += status == state.MISSING
        if n % 20 == 0:
            con.commit()
    con.commit()
    return True


def crawl(con, minutes):
    deadline = time.monotonic() + minutes * 60
    stats = dict(files=0, files_failed=0, new=0, pages=0, games=0, missing=0)
    skip = set()
    outcome = "time budget used"
    try:
        set_id, urls = playstore.current_set()
        register_set(con, set_id, len(urls))
        print(f"current set {set_id}: {len(urls)} files")
        reading = True
        batch = 0
        while time.monotonic() < deadline:
            if reading:
                reading = read_files(con, set_id, urls, FILES_PER_BATCH, stats)
            pending = state.pending_count(con)
            if not reading and not pending:
                outcome = "nothing left to do"
                break
            if pending and not open_pages(con, PAGES_PER_BATCH if reading else PAGES_WHEN_IDLE,
                                          skip, stats, deadline):
                outcome = "stopped: store pages kept failing"
                break
            if not reading and skip and state.pending_count(con) <= len(skip):
                outcome = "only failing pages are left"
                break
            batch += 1
            if batch % 25 == 0:
                print(f"  {stats['files']} files read, {stats['new']} new packages,"
                      f" {stats['pages']} pages opened, {stats['games']} games")
    except playstore.Refused as exc:
        outcome = f"stopped: Google Play refused a request ({exc})"
    except SetReplaced as exc:
        outcome = f"stopped: Google replaced the sitemap set mid-run ({exc}); the next run reads the new one"
    except Exception as exc:
        outcome = f"stopped: {type(exc).__name__}: {exc}"
    con.commit()
    return outcome, stats


def export_csv(con, path):
    """Every game found so far, newest release first."""
    with gzip.open(path, "wt", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(state.GAME_COLUMNS)
        writer.writerows(con.execute(
            f"SELECT {', '.join(state.GAME_COLUMNS)} FROM game ORDER BY released_on DESC, app_id"))


def write_status(con, outcome, stats, sync_note, path):
    cov = state.coverage(con)
    current = con.execute("SELECT * FROM sitemap_set ORDER BY set_id DESC LIMIT 1").fetchone()
    lines = [
        "# Crawl status", "",
        f"Last run finished {state.now()}: {outcome}.", "",
        f"- This run: {stats['files']} sitemap files read, {stats['new']} new packages found,"
        f" {stats['pages']} store pages opened, {stats['games']} games, {stats['missing']} pages missing.",
        f"- Database sync: {sync_note}.",
        f"- Baseline set: {state.get_meta(con, 'baseline_set') or 'not complete yet'}.",
    ]
    if current:
        lines.append(f"- Current set {current['set_id']}: {current['next_file']} of {current['total_files']}"
                     f" files read{' (complete)' if current['completed_at'] else ''}.")
    lines += [
        f"- New packages waiting to be opened: {state.pending_count(con)}.",
        f"- Games found in total: {con.execute('SELECT COUNT(*) FROM game').fetchone()[0]}.",
        "- Release days covered: " + (f"{cov[0]} to {cov[1]} (by set {cov[2]})." if cov else
                                      "none yet. Counts for any day are a floor until a later set is fully read and opened."),
        "", "## Games by release day (latest 21 days with games)", "",
        "| Released | Games found |", "|---|---|",
    ]
    lines += [f"| {r[0]} | {r[1]} |" for r in con.execute(
        "SELECT released_on, COUNT(*) FROM game WHERE released_on IS NOT NULL"
        " GROUP BY 1 ORDER BY 1 DESC LIMIT 21")]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--minutes", type=float, default=270, help="time budget for this run")
    parser.add_argument("--state", default=None, help="state file (default state/state.sqlite3)")
    args = parser.parse_args()
    con = state.connect(args.state)
    outcome, stats = crawl(con, args.minutes)
    print(f"run ended: {outcome}; {stats}")
    try:
        sync_note = turso.sync(con)
    except Exception as exc:  # results stay marked unsynced and go up with the next run
        sync_note = f"failed, will retry next run ({type(exc).__name__}: {exc})"
    print(f"database sync: {sync_note}")
    export_csv(con, state.ROOT / "state" / "games.csv.gz")
    write_status(con, outcome, stats, sync_note, state.ROOT / "status.md")
    con.close()


if __name__ == "__main__":
    main()
