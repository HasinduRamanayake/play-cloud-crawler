"""Google Play access: a polite HTTP client limited to three public URL
shapes, and the store-page parser. No search, no internal endpoints."""
import gzip
import html
import json
import re
import time
from datetime import datetime, timezone

import requests

# Generic client name; no contact details are sent.
USER_AGENT = "Mozilla/5.0 (compatible; play-new-games-crawler/0.1)"
TIMEOUT_SECONDS = 30
PAGE_DELAY = 1.5      # seconds between store pages
SITEMAP_DELAY = 0.2   # seconds between sitemap files (static files published for crawlers)
LOCALE = "&hl=en&gl=US"

SITEMAP_INDEXES = [
    "https://play.google.com/sitemaps/sitemaps-index-0.xml",
    "https://play.google.com/sitemaps/sitemaps-index-1.xml",
]
# Only these URL shapes may be fetched; all are permitted by Google Play's robots.txt.
_ALLOWED = [re.compile(p) for p in (
    r"^https://play\.google\.com/robots\.txt$",
    r"^https://play\.google\.com/sitemaps/[\w.\-]+$",
    r"^https://play\.google\.com/store/apps/details\?id=[\w.]+(&(hl|gl)=[\w\-]+)*$",
)]
_LOC = re.compile(r"<loc>(.*?)</loc>")
_DETAILS_ID = re.compile(r"/store/apps/details\?id=([A-Za-z0-9._]+)")
_SET_ID = re.compile(r"play_sitemaps_([\d\-]+_\d+)-\d+-of-(\d+)")
_LD_JSON = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
_DATE_STAMP = re.compile(
    r'\["((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}, \d{4})",\[(\d{9,10})')

_session = requests.Session()
_session.headers["User-Agent"] = USER_AGENT
_last_request = 0.0


class Refused(Exception):
    """Google Play answered 403 or 429: stop the run and try again later."""


def get(url, delay):
    """Fetch one allowed URL. Returns the response, or None for 404/410.
    Raises Refused on 403/429, and the underlying error if a second try
    after a network or server fault also fails."""
    global _last_request
    if not any(p.match(url) for p in _ALLOWED):
        raise ValueError(f"URL is outside the crawl allowlist: {url}")
    for attempt in (1, 2):
        wait = _last_request + delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        try:
            resp = _session.get(url, timeout=TIMEOUT_SECONDS)
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(10)
            continue
        if resp.status_code in (404, 410):
            return None
        if resp.status_code in (403, 429) or "/sorry/" in resp.url:
            raise Refused(f"HTTP {resp.status_code} for {url}")
        if resp.status_code >= 500 and attempt == 1:
            time.sleep(10)
            continue
        resp.raise_for_status()
        return resp


def details_url(package):
    return f"https://play.google.com/store/apps/details?id={package}{LOCALE}"


def current_set():
    """Read both sitemap indexes. Returns (set_id, sorted file URLs).
    Raises if the listing is incomplete, because a file's position in the
    sorted list is the read cursor."""
    urls = []
    for index in SITEMAP_INDEXES:
        resp = get(index, SITEMAP_DELAY)
        if resp is not None:
            urls += _LOC.findall(resp.text)
    urls = sorted(set(urls))
    match = _SET_ID.search(urls[0]) if urls else None
    if not match:
        raise RuntimeError("Play sitemap index has an unexpected format")
    set_id, total = match.group(1), int(match.group(2))
    if len(urls) != total or any(f"_{set_id}-" not in u for u in urls):
        raise RuntimeError(f"Play sitemap index lists {len(urls)} files for set {set_id}, expected {total}")
    return set_id, urls


def sitemap_packages(url):
    """Package names in one sitemap file, or None if the file is gone."""
    resp = get(url, SITEMAP_DELAY)
    if resp is None:
        return None
    return set(_DETAILS_ID.findall(gzip.decompress(resp.content).decode("utf-8", "replace")))


def _first(pattern, text):
    m = re.search(pattern, text)
    return html.unescape(m.group(1)).strip() if m else None


def _dates_utc(page):
    """The page's embedded data holds two dated entries in this order:
    first release, then last update. Their text labels follow the
    visitor's time zone, so both dates come from the Unix timestamps.
    Order matters, not size: a game updated during pre-registration shows
    an update date before its release date."""
    stamps = [int(ts) for _, ts in _DATE_STAMP.findall(page)]
    if not stamps:
        return None, None
    iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
    return iso(stamps[0]), iso(stamps[-1])


def parse_details(page):
    """Fields of a store page. `title` is None when the page holds no listing."""
    data = {}
    for block in _LD_JSON.findall(page):
        try:
            data = json.loads(block)
            break
        except json.JSONDecodeError:
            continue
    author = data.get("author") or {}
    rating = data.get("aggregateRating") or {}
    offers = data.get("offers") or [{}]
    dev_link = re.search(r"/store/apps/dev(?:eloper)?\?id=([^\"&]+)", page)
    released, updated = _dates_utc(page)
    return {
        "title": data.get("name"),
        "category": data.get("applicationCategory"),
        "developer": author.get("name"),
        "developer_id": html.unescape(dev_link.group(1)) if dev_link else None,
        "website": author.get("url"),
        "icon_url": data.get("image") if isinstance(data.get("image"), str) else None,
        "released_on": released,
        "updated_on": updated,
        "installs": _first(r">([\d,.]+[KMB]?\+)</div><div[^>]*>Downloads", page),
        "price": str(offers[0].get("price")) if isinstance(offers, list) and offers[0].get("price") is not None else None,
        "contains_ads": int("Contains ads" in page),
        "content_rating": data.get("contentRating"),
        "rating": float(rating["ratingValue"]) if rating.get("ratingValue") else None,
        "rating_count": int(rating["ratingCount"]) if rating.get("ratingCount") else None,
    }
