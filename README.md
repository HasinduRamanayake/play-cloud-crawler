# Play new-games crawler

Finds games newly listed on Google Play and records each one's release date, so you can ask "which games were released on this day?". It runs on GitHub Actions nearly continuously, one 4.5-hour run after another, and copies its results to a Turso database.

It reads only what Google Play's robots.txt permits: the public sitemap and app store pages. It does not use search, internal endpoints or app binaries.

## How it works

1. Google Play publishes a sitemap "set": about 88,000 files listing every app. Sets appear at irregular intervals, from one day to two weeks apart.
2. The crawler keeps the name of every package it has ever seen. A package in a new set that it has not seen before is a new listing.
3. It opens the store page of each new listing and records whether it is a game, its release date (UTC) and its basic details.
4. Each run works for up to 4.5 hours, saves its progress, and the next run carries on.

## Where things are

| What | Where |
|---|---|
| Progress and counts from the latest run | [`status.md`](status.md), rewritten by every run |
| The crawler's memory (`state.sqlite3.gz`) and a list of all games (`games.csv.gz`) | The `crawl-state` release of this repo |
| Games, for querying | The `game` table in your Turso database |
| Which release days are complete | The `coverage` table in Turso (one row), and `status.md` |

Query a day in Turso:

```sql
SELECT title, developer, category, installs, app_id
FROM game WHERE released_on = '2026-12-01' ORDER BY rating_count DESC;

SELECT covered_from, covered_through, pending_packages FROM coverage;
```

A day is complete only if it lies between `covered_from` and `covered_through`. Outside that range the count is a floor.

## Setup

### 1. Use a public repo

Public repos get unlimited free Actions minutes; this crawler needs several hundred hours a month. Fork this repo, or push a copy to a public repo of your own.

### 2. Upload a starting state (optional)

Without one, the crawler spends its first full set building a baseline and finds nothing until the set after.

If you have a database from the desktop version of this crawler, build a starting state from it (the script refuses to overwrite an existing `state/state.sqlite3`, so delete that first):

```powershell
python seed_from_local_db.py path/to/crawl.sqlite3
```

Then, in the repo on GitHub: **Releases › Draft a new release**, tag `crawl-state`, attach `state/state.sqlite3.gz`, publish. Do this before the first run.

### 3. Connect Turso

1. Create a free account at turso.tech and a database.
2. Copy the database URL (`libsql://...turso.io`) and create a database token.
3. In the new repo: **Settings › Secrets and variables › Actions › New repository secret**. Add `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN`.

Without the secrets the crawl still runs and the sync is skipped; games found in the meantime are sent once the secrets exist.

### 4. Start it

**Actions › Crawl › Run workflow.** After that a start is scheduled every hour (UTC); a start waits while another run is still going.

## Run it on your own machine

```powershell
pip install -r requirements.txt
```

```powershell
python crawl.py --minutes 10
```

## Limits

- **Coverage lags.** A release day is complete only after Google publishes a later set and the crawler has read it and opened its new packages. That can be a day or two weeks.
- **Speed.** One store page every 1.5 seconds, about 10,000 pages per run. Reading a whole set takes roughly a day of run time alongside the page opening.
- **Missing pages.** About a fifth of new listings return "not found" on the US store page. They are recorded as missing and not retried.
- **US store, English.** Games not offered in the US are not found.
- **GitHub may object.** This is heavy use of free runners. GitHub's terms let it restrict Actions use it considers disproportionate; if that happens the same code runs anywhere with Python.
- **Google may refuse.** A 403 or 429 ends the run at once; the next scheduled run tries again.
- **The page parser depends on Google's page layout.** If every page suddenly comes back "missing", the layout has changed.
- **Scheduled workflows stop after 60 days without repo activity.** The `status.md` commit each run makes counts as activity.
