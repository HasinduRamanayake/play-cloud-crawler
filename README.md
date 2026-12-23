# New mobile games crawler

Finds games newly listed on Google Play and the Apple App Store and records each one's release date, so you can ask "which games were released on this day?". It runs on GitHub Actions and copies its results to a Turso database.

It reads only what each store's robots.txt permits: public sitemaps, Google Play app pages and Apple's lookup API. It does not use search, internal endpoints or app binaries.

## How it works

**Google Play** (`crawl.py`, runs of up to 4.5 hours, one after another)

1. Google publishes a sitemap "set" of about 89,000 files listing every app, now roughly once a day.
2. The crawler keeps the name of every package it has ever seen. A package it has not seen before is a new listing.
3. It opens the store page of each new listing and records whether it is a game, its release date (UTC) and its basic details.

**Apple App Store** (`apple_crawl.py`, runs of up to 2.5 hours, several times a day)

1. Apple publishes a sitemap of recently added apps: about 880 files and 160,000 apps.
2. The crawler asks Apple's lookup API about every app it has not seen before, 150 at a time.
3. An app the US store does not return is tried three times, a day apart. A pre-order is checked again until it is released.

The two run as separate workflows with separate saved state. Each saves its progress, and the next run carries on.

## Where things are

| What | Where |
|---|---|
| Counts from the latest runs | [`status.md`](status.md) (Google Play) and [`status-apple.md`](status-apple.md) |
| Each crawler's memory, encrypted with `STATE_KEY` | The `crawl-state` and `crawl-state-apple` releases of this repo |
| Games of both stores | The `game` table in Turso. `store` is `play` or `apple` |
| Games per store, release day and genre | The `day_count` table |
| Which release days are complete, per store | The `crawl_status` table |

```sql
SELECT store, title, developer, genre, store_url
FROM game WHERE released_on = '2026-12-01' ORDER BY rating_count DESC;

SELECT store, covered_from, covered_through, pending FROM crawl_status;
```

A day is complete for a store only if it lies between `covered_from` and `covered_through`. Outside that range the count is a floor.

`game.bundle_id` is Apple's bundle identifier. Many developers use the same name on both stores, so `apple.bundle_id = play.app_id` finds games released on both.

## Setup

### 1. Use a public repo

Public repos get unlimited free Actions minutes; this crawler needs several hundred hours a month. Fork this repo, or push a copy to a public repo of your own.

### 2. Upload a starting state (optional)

Without one, the crawler spends its first full set building a baseline and finds nothing until the set after.

If you have a database from the desktop version of this crawler, build a starting state from it (the script refuses to overwrite an existing `state/state.sqlite3`, so delete that first):

```powershell
python seed_from_local_db.py path/to/crawl.sqlite3
```

Then, in the repo on GitHub: **Releases › Draft a new release**, tag `crawl-state`, attach `state/state.sqlite3.gz`, publish. Do this before the first run. A seed is uploaded unencrypted, so anyone can download it until the first run replaces it with an encrypted file.

### 3. Add an encryption key

Release files of a public repo can be downloaded by anyone, so the crawlers encrypt theirs. Under **Settings › Secrets and variables › Actions › New repository secret**, add `STATE_KEY`: at least 24 random characters. Keep a copy somewhere safe, because GitHub never shows it again and a saved state cannot be read without it. To change the key, or if it is lost, the saved state has to be replaced too.

Without `STATE_KEY` a run stops before it crawls. The code and the daily counts in the status files stay public.

### 4. Connect Turso

1. Create a free account at turso.tech and a database.
2. Copy the database URL (`libsql://...turso.io`) and create a database token.
3. In the new repo: **Settings › Secrets and variables › Actions › New repository secret**. Add `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN`.

Without the secrets the crawl still runs and the sync is skipped; games found in the meantime are sent once the secrets exist.

### 5. Start it

**Actions › Crawl Google Play › Run workflow**, and the same for **Crawl Apple App Store**. After that both start by themselves; a start waits while another run of the same store is still going.

## Run it on your own machine

```powershell
pip install -r requirements.txt
```

```powershell
python crawl.py --minutes 10
```

```powershell
python apple_crawl.py --minutes 10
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
