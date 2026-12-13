#!/usr/bin/env python3
"""
Build a durable JSON feed of recent astro-ph.CO papers.

Standard library only, so the GitHub Action needs no pip step.

WHY THERE ARE THREE SOURCES
---------------------------
The arXiv API refuses requests from GitHub-hosted runners: two runs twenty
minutes apart returned 429 on the very first request, then 503, despite a
single request per run and full Retry-After compliance. GitHub runners sit on
shared cloud address space, so the throttle is earned by other traffic on the
same IP. arXiv's terms forbid spreading requests across machines to evade a
limit, so there is deliberately no proxy or IP-rotation path here. The answer
is to ask a different, lighter door: the RSS feed, which is one small request
per day and is what syndication is for.

Sources are tried in order and their results are MERGED, so partial coverage
from one is topped up by another:

  arxiv-rss  one request. Complete for the day just announced, nothing older.
  inspire    windowed and good for backfill, but indexes only the HEP-relevant
             slice of astro-ph.CO, so roughly 60-75% of the category.
  arxiv-api  complete and windowed, but blocked from GitHub runners. OFF by
             default; set ARXIV_TRY_API=1 to attempt it (useful if you ever run
             this from a machine arXiv will talk to).

RSS only ever shows the current mailing, so a mailing that no run happens to
read while it is live is gone from RSS for good. That is how 4 Dec 2026 was
lost: the 00:20 UTC schedule fired at 01:06 UTC on Friday (before the rebuild,
so it re-read Thursday) and at 07:49 UTC on Saturday (after the weekend
rebuild, so empty). Weekday runs that found the feed empty lost 30 Oct and
3, 10, 13 and 17 Nov the same way. So after the sources above, a fourth step
BACKFILLS missed mailings:

  arxiv-catchup  arxiv.org/catchup/<cat>/<YYYY-MM-DD>: one page per announcement
                 day, with new, cross-list and replacement entries and their
                 abstracts. robots.txt allows /catchup with Crawl-delay 15, so
                 requests are spaced 15 s apart and capped per run. Only weekdays
                 in the last BACKFILL_DAYS with no entry in the mailing ledger are
                 asked for, so on a normal day this makes no request at all.

A catchup page is trusted only once it links to the next announcement day; the
newest day's page can be incomplete (11 Dec showed 13 of its 45 entries on
13 Dec). A settled page with no entries is recorded as "no announcement"
(arXiv skipped 29 Oct, 12 Nov and 27 Nov 2026), so it is not asked for again.

A source that raises, or returns nothing, is logged and skipped. The run fails
only if every source yields nothing, and in that case the existing feed file is
left untouched. A red build means "no new data", never "corrupted data".

Records are merged by arXiv id into a rolling archive retained for RETAIN_DAYS,
so a failed day loses nothing and coverage improves over successive runs.

ARRIVAL STAMPS, EVENTS AND THE MAILING LEDGER (schema 2)
---------------------------------------------------------
Every record carries `first_seen` (when this feed first held it) and `seen_at`
(when its latest screenable event arrived: the first announcement, or a new
revision). Downstream screening windows on `seen_at`, not on `published`:
INSPIRE dates papers by submission and indexes them days late, so a window on
`published` silently skipped about 30% of new papers in Oct-Dec 2026.

Records are never overwritten wholesale. Each arXiv announcement is appended to
`events`; INSPIRE only fills fields the RSS record lacks; a revision (new
version) updates the record and its `seen_at`, even when its abstract is
unchanged.

`mailings` records every RSS announcement captured, keyed by its mailing date,
and `rss_checks` records, per UTC day, how many runs after the RSS rebuild saw
an empty feed. Together they let a reader tell "no announcement" from "lost".

arXiv RSS help:  https://info.arxiv.org/help/rss.html
arXiv API terms: https://info.arxiv.org/help/api/tou.html
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

CATEGORY = os.environ.get("ARXIV_CATEGORY", "astro-ph.CO")
WINDOW_DAYS = int(os.environ.get("ARXIV_WINDOW_DAYS", "20"))
RETAIN_DAYS = int(os.environ.get("ARXIV_RETAIN_DAYS", "45"))
OUT_PATH = os.environ.get("ARXIV_OUT", f"feed/{CATEGORY}.json")
TRY_API = os.environ.get("ARXIV_TRY_API", "0") == "1"
REQUEST_GAP = float(os.environ.get("ARXIV_REQUEST_GAP", "3"))
BACKOFF = [60, 180, 420]
USER_AGENT = os.environ.get(
    "ARXIV_USER_AGENT",
    "arxiv-daily-digest/3.0 (+https://github.com/adam-gomulka/arxiv-fetch)",
)

RSS_URL = f"https://rss.arxiv.org/rss/{CATEGORY}"
INSPIRE_URL = "https://inspirehep.net/api/literature"
API_URL = "https://export.arxiv.org/api/query"
CATCHUP_URL = "https://arxiv.org/catchup/{category}/{day}?abs=True"

BACKFILL_DAYS = int(os.environ.get("ARXIV_BACKFILL_DAYS", "14"))
BACKFILL_MAX = int(os.environ.get("ARXIV_BACKFILL_MAX", "6"))
CATCHUP_GAP = float(os.environ.get("ARXIV_CATCHUP_GAP", "15"))     # robots.txt Crawl-delay
ANNOUNCE_SOURCES = ("arxiv-rss", "arxiv-catchup")                   # carry arXiv announcement data

SCHEMA = 2
RSS_REBUILT_UTC_HOUR = 5        # RSS rebuilds at midnight US Eastern: 04:00 UTC (EDT) / 05:00 UTC (EST)
EMPTY_RSS_RETRY = float(os.environ.get("ARXIV_EMPTY_RSS_RETRY", "120"))
TS = "%Y-%m-%dT%H:%M:%SZ"

ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5})(?:v(\d+))?")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def localname(tag):
    """'{http://purl.org/dc/elements/1.1/}creator' -> 'creator'."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def child_text(node, name):
    for kid in node:
        if localname(kid.tag) == name:
            return " ".join((kid.text or "").split())
    return ""


def children_text(node, name):
    out = []
    for kid in node:
        if localname(kid.tag) == name:
            out.append(" ".join((kid.text or "").split()))
    return out


def retry_after_seconds(exc, default):
    try:
        raw = exc.headers.get("Retry-After")
    except Exception:  # noqa: BLE001
        return default
    if not raw:
        return default
    raw = raw.strip()
    if raw.isdigit():
        return min(int(raw), 900)
    try:
        when = parsedate_to_datetime(raw)
        return max(1, min(int((when - datetime.now(timezone.utc)).total_seconds()), 900))
    except Exception:  # noqa: BLE001
        return default


def http_get(url, backoff=None, _sleep=time.sleep, timeout=120):
    """GET with polite retry. Honours Retry-After; never routes around a limit."""
    waits = list(BACKOFF if backoff is None else backoff)
    attempts = len(waits) + 1
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    for i in range(attempts):
        if i > 0:
            log(f"    backing off {waits[i - 1]}s before attempt {i + 1}")
            _sleep(waits[i - 1])
        last = i == attempts - 1
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and not last:
                waits[i] = retry_after_seconds(exc, waits[i])
                log(f"    429 Too Many Requests (attempt {i + 1}); next wait {waits[i]}s")
                continue
            if 500 <= exc.code < 600 and not last:
                log(f"    HTTP {exc.code} (attempt {i + 1})")
                continue
            raise
        except Exception as exc:  # noqa: BLE001
            if last:
                raise
            log(f"    request failed: {exc} (attempt {i + 1})")
            continue
    raise RuntimeError("unreachable")


def split_authors(creators):
    """Split an RSS creator list on commas outside parentheses.

    RSS appends affiliations in brackets, and those contain commas:
    "A (Univ X, Country), B" must give two authors, not three fragments.
    """
    out, depth, cur = [], 0, []
    for ch in creators:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    if depth > 0:                 # unclosed bracket: never let it swallow later authors
        out = creators.split(",")
    names = [" ".join(a.split()) for a in out]
    return [re.sub(r"^and\s+", "", a) for a in names if a]


def blank_record(arxiv_id, version=""):
    return {
        "id": arxiv_id,
        "version": version,
        "title": "",
        "authors": [],
        "abstract": "",
        "primary_category": "",
        "categories": [],
        "cross_listed": False,
        "announce_type": "",
        "published": "",
        "updated": "",
        "comment": "",
        "journal_ref": "",
        "doi": "",
        "abs_url": f"https://arxiv.org/abs/{arxiv_id}",
        "pdf_url": f"https://arxiv.org/pdf/{arxiv_id}",
        "source": "",
    }


# --------------------------------------------------------------------------
# Source 1: arXiv RSS
# --------------------------------------------------------------------------

def parse_rss(xml_bytes):
    root = ET.fromstring(xml_bytes)
    records = []
    for item in root.iter():
        if localname(item.tag) != "item":
            continue

        desc = child_text(item, "description")
        guid = child_text(item, "guid")
        link = child_text(item, "link")

        match = ARXIV_ID_RE.search(desc) or ARXIV_ID_RE.search(guid) or ARXIV_ID_RE.search(link)
        if not match:
            continue
        arxiv_id, version = match.group(1), match.group(2) or ""

        rec = blank_record(arxiv_id, version)

        title = child_text(item, "title")
        # Defensive: older feeds appended "(arXiv:XXXX.XXXXX [cat])" to titles.
        rec["title"] = re.sub(r"\s*\(arXiv:\S+\s*\[[^\]]+\]\)\s*$", "", title).strip()

        abstract = desc
        if "Abstract:" in desc:
            abstract = desc.split("Abstract:", 1)[1]
        rec["abstract"] = abstract.strip()

        rec["authors"] = split_authors(child_text(item, "creator"))

        cats = children_text(item, "category")
        rec["categories"] = cats
        rec["primary_category"] = cats[0] if cats else ""

        announce = child_text(item, "announce_type").lower()
        if not announce:
            m = re.search(r"Announce Type:\s*([\w-]+)", desc)
            announce = m.group(1).lower() if m else ""
        rec["announce_type"] = announce
        rec["cross_listed"] = announce.startswith("cross")

        pub = child_text(item, "pubDate")
        if pub:
            try:
                rec["published"] = (
                    parsedate_to_datetime(pub)
                    .astimezone(timezone.utc)
                    .strftime("%Y-%m-%dT%H:%M:%SZ")
                )
            except Exception:  # noqa: BLE001
                pass
        rec["updated"] = rec["published"]
        rec["source"] = "arxiv-rss"
        records.append(rec)
    return records


def source_rss(now, _sleep=time.sleep):
    log(f"  GET {RSS_URL}")
    got = parse_rss(http_get(RSS_URL))
    # Mailings are dated Monday to Friday. An empty feed on those days after the
    # rebuild has been seen at 06:00-08:00 UTC on ordinary announcement days, so
    # look once more before believing it.
    if not got and now.weekday() < 5 and now.hour >= RSS_REBUILT_UTC_HOUR and EMPTY_RSS_RETRY > 0:
        log(f"  empty on a weekday; retrying once in {EMPTY_RSS_RETRY:.0f}s")
        _sleep(EMPTY_RSS_RETRY)
        got = parse_rss(http_get(RSS_URL))
    return got


# --------------------------------------------------------------------------
# Source 2: INSPIRE-HEP
# --------------------------------------------------------------------------

def parse_inspire(payload):
    data = json.loads(payload)
    hits = (data.get("hits") or {}).get("hits") or []
    total = (data.get("hits") or {}).get("total")
    records = []

    for hit in hits:
        meta = hit.get("metadata") or {}
        eprints = meta.get("arxiv_eprints") or []
        if not eprints:
            continue
        raw = (eprints[0].get("value") or "").strip()
        match = ARXIV_ID_RE.search(raw)
        if not match:
            continue
        rec = blank_record(match.group(1), match.group(2) or "")

        titles = meta.get("titles") or []
        rec["title"] = " ".join((titles[0].get("title") or "").split()) if titles else ""

        abstracts = meta.get("abstracts") or []
        rec["abstract"] = (
            " ".join((abstracts[0].get("value") or "").split()) if abstracts else ""
        )

        rec["authors"] = [
            a.get("full_name", "") for a in (meta.get("authors") or []) if a.get("full_name")
        ]

        cats = eprints[0].get("categories") or []
        rec["categories"] = cats
        rec["primary_category"] = cats[0] if cats else ""
        rec["cross_listed"] = bool(cats) and cats[0] != CATEGORY

        date = meta.get("earliest_date") or ""
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            rec["published"] = f"{date}T00:00:00Z"
        rec["updated"] = rec["published"]

        dois = meta.get("dois") or []
        rec["doi"] = dois[0].get("value", "") if dois else ""
        rec["source"] = "inspire"
        records.append(rec)

    return records, total


def source_inspire(now):
    start = (now - timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%d")
    end = now.strftime("%Y-%m-%d")
    query = f"arxiv_eprints.categories:{CATEGORY} and de {start}->{end}"
    records, page = [], 1

    while page <= 10:
        params = {
            "sort": "mostrecent",
            "size": "200",
            "page": str(page),
            "q": query,
            "fields": "titles,abstracts,arxiv_eprints,authors,earliest_date,dois",
        }
        url = f"{INSPIRE_URL}?{urllib.parse.urlencode(params)}"
        log(f"  GET inspire page {page}")
        batch, total = parse_inspire(http_get(url))
        if not batch:
            break
        records.extend(batch)
        if total is not None and len(records) >= total:
            break
        if len(batch) < 200:
            break
        page += 1
        time.sleep(REQUEST_GAP)

    return records


# --------------------------------------------------------------------------
# Source 3: arXiv API (opt-in; blocked from GitHub runners)
# --------------------------------------------------------------------------

def parse_api(xml_bytes):
    root = ET.fromstring(xml_bytes)
    records = []
    for entry in root.iter():
        if localname(entry.tag) != "entry":
            continue
        raw_id = child_text(entry, "id")
        match = ARXIV_ID_RE.search(raw_id)
        if not match:
            continue
        rec = blank_record(match.group(1), match.group(2) or "")
        rec["title"] = child_text(entry, "title")
        rec["abstract"] = child_text(entry, "summary")
        rec["published"] = child_text(entry, "published")
        rec["updated"] = child_text(entry, "updated")
        rec["comment"] = child_text(entry, "comment")
        rec["journal_ref"] = child_text(entry, "journal_ref")
        rec["doi"] = child_text(entry, "doi")

        authors = []
        for kid in entry:
            if localname(kid.tag) == "author":
                authors.append(child_text(kid, "name"))
        rec["authors"] = [a for a in authors if a]

        cats, primary = [], ""
        for kid in entry:
            name = localname(kid.tag)
            if name == "category" and kid.get("term"):
                cats.append(kid.get("term"))
            elif name == "primary_category" and kid.get("term"):
                primary = kid.get("term")
        rec["categories"] = cats
        rec["primary_category"] = primary or (cats[0] if cats else "")
        rec["cross_listed"] = bool(primary) and primary != CATEGORY
        rec["source"] = "arxiv-api"
        records.append(rec)
    return records


def source_api(now):
    lo = (now - timedelta(days=WINDOW_DAYS)).strftime("%Y%m%d%H%M")
    hi = now.strftime("%Y%m%d%H%M")
    params = {
        "search_query": f"cat:{CATEGORY} AND submittedDate:[{lo} TO {hi}]",
        "start": "0",
        "max_results": "600",
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    }
    url = f"{API_URL}?{urllib.parse.urlencode(params)}"
    log("  GET arxiv api")
    return parse_api(http_get(url))


SOURCES = [("arxiv-rss", source_rss), ("inspire", source_inspire)]
if TRY_API:
    SOURCES.append(("arxiv-api", source_api))


# --------------------------------------------------------------------------
# Backfill: arXiv catchup pages, one per missed announcement day
# --------------------------------------------------------------------------

def mailing_stamp(day):
    """Midnight US Eastern on `day` (when that mailing reaches RSS), as UTC, like RSS pubDate."""
    try:
        from zoneinfo import ZoneInfo
        local = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=ZoneInfo("America/New_York"))
        return local.astimezone(timezone.utc).strftime(TS)
    except Exception:  # noqa: BLE001  (no tz database: EST is right for the winter months)
        return f"{day}T05:00:00Z"


def html_text(fragment):
    text = re.sub(r"<[^>]+>", " ", fragment)
    return " ".join(html.unescape(text).split())


def _div(dd, cls):
    m = re.search(rf"<div class=['\"]{cls}[^'\"]*['\"]>(.*?)</div>", dd, re.S)
    if not m:
        return ""
    return html_text(re.sub(r"<span class=['\"]descriptor['\"]>.*?</span>", "", m.group(1), flags=re.S))


def parse_catchup(page, category=None):
    """Parse an arXiv catchup page. Returns (records, info).

    info: day (YYYY-MM-DD), settled (the page links to a later announcement day),
    complete (every section shows all its entries), total (entries arXiv reports).
    """
    category = category or CATEGORY
    info = {"day": "", "settled": False, "complete": True, "total": None}
    m = re.search(r"<h1>[^<]*\bon\s+\w{3},\s+(\d{1,2}\s+\w{3}\s+\d{4})\s*</h1>", page)
    if m:
        info["day"] = datetime.strptime(m.group(1), "%d %b %Y").strftime("%Y-%m-%d")
    info["settled"] = "Continue to the next day" in page
    m = re.search(r"Total of (\d+) entries", page)
    if m:
        info["total"] = int(m.group(1))
    stamp = mailing_stamp(info["day"]) if info["day"] else ""

    records = []
    sections = re.split(r"<h3>", page)[1:]
    for sec in sections:
        head = sec.split("</h3>", 1)[0]
        shown = re.search(r"showing (\d+) of (\d+)", head)
        if shown and shown.group(1) != shown.group(2):
            info["complete"] = False
        kind = head.split()[0].lower() if head.split() else ""
        for dt, dd in re.findall(r"<dt>(.*?)</dt>\s*<dd>(.*?)</dd>", sec, re.S):
            idm = re.search(r'/abs/(\d{4}\.\d{4,5})', dt)
            if not idm:
                continue
            arxiv_id = idm.group(1)
            vm = re.search(rf"/html/{re.escape(arxiv_id)}v(\d+)", dt)
            version = vm.group(1) if vm else ("1" if kind in ("new", "cross") else "")
            rec = blank_record(arxiv_id, version)
            rec["title"] = _div(dd, "list-title")
            am = re.search(r"<div class=['\"]list-authors['\"]>(.*?)</div>", dd, re.S)
            rec["authors"] = [html_text(a) for a in re.findall(r"<a [^>]*>(.*?)</a>", am.group(1), re.S)] if am else []
            rec["comment"] = _div(dd, "list-comments")
            rec["journal_ref"] = _div(dd, "list-journal-ref")
            subjects = _div(dd, "list-subjects")
            cats = re.findall(r"\(([a-z-]+(?:\.[A-Za-z-]+)?)\)", subjects)
            rec["categories"] = cats
            rec["primary_category"] = cats[0] if cats else ""
            pm = re.search(r"<p class=['\"]mathjax['\"]>(.*?)</p>", dd, re.S)
            rec["abstract"] = html_text(pm.group(1)) if pm else ""
            if kind == "replacement":
                rec["announce_type"] = "replace" if rec["primary_category"] == category else "replace-cross"
            elif kind == "cross":
                rec["announce_type"] = "cross"
            else:
                rec["announce_type"] = "new"
            rec["cross_listed"] = rec["announce_type"].endswith("cross") or (
                bool(rec["primary_category"]) and rec["primary_category"] != category)
            rec["published"] = rec["updated"] = stamp
            rec["source"] = "arxiv-catchup"
            records.append(rec)
    if info["total"] is not None and info["total"] != len(records):
        info["complete"] = False
    return records, info


def missed_mailings(now, known, days=None):
    """Weekdays in the last `days` days, before today (UTC), with no ledger entry."""
    days = BACKFILL_DAYS if days is None else days
    today = now.date()
    out = []
    for back in range(days, 0, -1):
        d = today - timedelta(days=back)
        if d.weekday() < 5 and d.strftime("%Y-%m-%d") not in known:
            out.append(d.strftime("%Y-%m-%d"))
    return out


def backfill(now, known, _get=None, _sleep=time.sleep):
    """Fetch catchup pages for missed mailings. Returns (records, results by day).

    A result is {"settled", "complete", "items", "total"} or {"error"}. Only
    settled days are written to the ledger, so an unsettled one is asked for
    again on the next run.
    """
    get = _get or (lambda url: http_get(url, backoff=[60], _sleep=_sleep))
    records, results = [], {}
    todo = missed_mailings(now, known)
    if len(todo) > BACKFILL_MAX:
        log(f"  {len(todo)} missed mailings; taking the newest {BACKFILL_MAX} this run")
        todo = todo[-BACKFILL_MAX:]
    for n, day in enumerate(todo):
        if n:
            _sleep(CATCHUP_GAP)
        url = CATCHUP_URL.format(category=CATEGORY, day=day)
        log(f"  GET {url}")
        try:
            got, info = parse_catchup(get(url).decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            # One retry inside http_get, then stop: if arxiv.org is refusing us,
            # asking for the other days only makes it worse. The next run retries.
            log(f"    FAILED: {exc}; stopping backfill for this run")
            results[day] = {"error": str(exc)[:200]}
            break
        if info["day"] and info["day"] != day:
            log(f"    page is for {info['day']}, not {day}; ignored")
            results[day] = {"error": f"page dated {info['day']}"}
            continue
        results[day] = {"settled": info["settled"], "complete": info["complete"],
                        "items": len(got), "total": info["total"]}
        log(f"    {len(got)} entries (settled={info['settled']}, complete={info['complete']})")
        records.extend(got)
    return records, results


# --------------------------------------------------------------------------
# Archive handling
# --------------------------------------------------------------------------

REVISION = ("replace", "replace-cross")
FILLABLE = ("title", "abstract", "authors", "categories", "primary_category", "doi")


def load_existing(path):
    """Return (records by id, previous payload). Migrates schema-1 records."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}, {}
    records = {}
    for r in data.get("records", []):
        if r.get("id"):
            records[r["id"]] = migrate(r, data.get("generated_at", ""))
    if "mailings" not in data:
        data["mailings"] = seed_mailings(records.values())
    return records, data


def seed_mailings(records):
    """Rebuild the mailing ledger from schema-1 RSS records (one-off, at migration)."""
    out = {}
    for r in records:
        for e in r.get("events", []):
            if e.get("source") != "arxiv-rss" or not e.get("mailing"):
                continue
            m = out.setdefault(e["mailing"], {"first_fetched": e["seen"], "items": 0, "by_type": {},
                                              "seeded": True})
            m["items"] += 1
            m["by_type"][e["type"]] = m["by_type"].get(e["type"], 0) + 1
            m["first_fetched"] = min(m["first_fetched"], e["seen"])
            m["last_fetched"] = max(m.get("last_fetched", ""), e["seen"])
    return out


def migrate(rec, generated_at):
    """Give a schema-1 record the schema-2 fields.

    Its true arrival time is unknown; `published` is the best stand-in and puts
    it where the old published-date windows already screened (or missed) it.
    tools/backfill_first_seen.py can replace the estimate from git history.
    """
    if "events" in rec:
        return rec
    stamp = rec.get("published") or generated_at
    rec["first_seen"] = rec.get("first_seen") or stamp
    rec["seen_at"] = rec.get("seen_at") or stamp
    rec["seen_estimated"] = True
    rec["sources"] = [rec["source"]] if rec.get("source") else []
    rec["events"] = [event_of(rec, stamp)]
    return rec


def event_of(rec, seen):
    return {
        "type": rec.get("announce_type") or rec.get("source") or "",
        "version": rec.get("version", ""),
        "mailing": (rec.get("published") or "")[:10],
        "source": rec.get("source", ""),
        "seen": seen,
    }


def same_event(a, b):
    return all(a.get(k) == b.get(k) for k in ("type", "version", "mailing", "source"))


def same_announcement(a, b):
    """One arXiv announcement read twice, once from RSS and once from catchup."""
    return (a.get("source") in ANNOUNCE_SOURCES and b.get("source") in ANNOUNCE_SOURCES
            and a.get("mailing") and a.get("mailing") == b.get("mailing")
            and a.get("type") == b.get("type"))


def fill_missing(old, new):
    for k in FILLABLE:
        if not old.get(k) and new.get(k):
            old[k] = new[k]


def take_announcement(old, new):
    """Copy the arXiv announcement fields of `new` (an RSS or catchup record) onto `old`."""
    for k in ("version", "title", "abstract", "authors", "categories", "primary_category",
              "cross_listed", "announce_type", "published", "updated"):
        if new.get(k) not in (None, "", []):
            old[k] = new[k]
    for k in ("comment", "journal_ref"):
        if new.get(k) and not old.get(k):
            old[k] = new[k]
    old["source"] = new.get("source") or "arxiv-rss"


def ver(v):
    return int(v) if str(v).isdigit() else 0


def fresh(rec, now_s):
    rec = dict(rec)
    rec["first_seen"] = now_s
    rec["seen_at"] = now_s
    rec["sources"] = [rec["source"]]
    rec["events"] = [event_of(rec, now_s)]
    return rec


def merge(existing, fetched, now):
    """Merge fetched records into the archive. Returns (records, added, revised).

    Rules:
      * a new id is added, stamped first_seen = seen_at = now;
      * an event already recorded is a no-op (several runs a day re-read the same mailing);
      * INSPIRE never replaces arXiv announcement data; it only fills empty fields;
      * an arXiv announcement (RSS, or a catchup backfill) replaces INSPIRE-only
        data, without re-triggering screening unless it is a revision;
      * an arXiv revision with a higher version, or a later mailing, updates the
        record and moves seen_at to now, whatever the abstract length;
      * RSS and catchup copies of one announcement are the same event.
    """
    now_s = now.strftime(TS)
    merged = dict(existing)
    added = revised = 0
    for rec in fetched:
        rid = rec["id"]
        old = merged.get(rid)
        if old is None:
            merged[rid] = fresh(rec, now_s)
            added += 1
            continue
        ev = event_of(rec, now_s)
        if any(same_event(ev, e) or same_announcement(ev, e) for e in old["events"]):
            fill_missing(old, rec)
            continue
        if rec["source"] not in old["sources"]:
            old["sources"].append(rec["source"])
        if rec["source"] not in ANNOUNCE_SOURCES:
            fill_missing(old, rec)
            continue
        had_rss = any(e["source"] in ANNOUNCE_SOURCES for e in old["events"])
        old["events"].append(ev)
        is_rev = rec.get("announce_type") in REVISION
        newer = ver(rec.get("version")) > ver(old.get("version")) or \
            (rec.get("published", "") > old.get("published", "") and old.get("source") in ANNOUNCE_SOURCES)
        if not had_rss and not is_rev:
            take_announcement(old, rec)          # INSPIRE-only record now has its announcement
        elif is_rev and (newer or not had_rss):
            take_announcement(old, rec)
            old["seen_at"] = now_s
            old.pop("seen_estimated", None)
            revised += 1
        else:
            fill_missing(old, rec)
    return merged, added, revised


def prune(records, now, retain_days):
    """Drop records with no activity (arrival or revision) for retain_days."""
    cutoff = (now - timedelta(days=retain_days)).strftime(TS)
    kept = [r for r in records if (r.get("seen_at") or r.get("published") or cutoff) >= cutoff]
    return kept, len(records) - len(kept)


def update_ledger(prev, rss, rss_ok, now, retain_days, backfilled=None, backfill_results=None):
    """Maintain `mailings` (one entry per announcement captured) and
    `rss_checks` (per UTC day: runs after the rebuild, and how many were empty).

    Mailings recovered from catchup pages carry via="arxiv-catchup"; a settled
    catchup day with no entries is recorded with no_announcement=True."""
    mailings = dict(prev.get("mailings") or {})
    checks = dict(prev.get("rss_checks") or {})
    now_s = now.strftime(TS)
    by_day = {}
    for r in rss:
        by_day.setdefault((r.get("published") or "")[:10], []).append(r)
    for day, recs in by_day.items():
        if not day:
            continue
        counts = {}
        for r in recs:
            t = r.get("announce_type") or "?"
            counts[t] = counts.get(t, 0) + 1
        entry = mailings.get(day) or {"first_fetched": now_s}
        entry["items"] = max(entry.get("items", 0), len(recs))
        entry["by_type"] = counts
        entry["last_fetched"] = now_s
        mailings[day] = entry
    by_bf = {}
    for r in backfilled or []:
        by_bf.setdefault((r.get("published") or "")[:10], []).append(r)
    for day, res in (backfill_results or {}).items():
        if not res.get("settled") or day in mailings:
            continue
        recs = by_bf.get(day, [])
        counts = {}
        for r in recs:
            t = r.get("announce_type") or "?"
            counts[t] = counts.get(t, 0) + 1
        entry = {"first_fetched": now_s, "last_fetched": now_s, "items": len(recs),
                 "by_type": counts, "via": "arxiv-catchup"}
        if not recs:
            entry["no_announcement"] = True
        if not res.get("complete", True):
            entry["incomplete"] = True
        mailings[day] = entry
    if now.hour >= RSS_REBUILT_UTC_HOUR:
        day = now.strftime("%Y-%m-%d")
        c = checks.get(day) or {"runs": 0, "empty": 0, "failed": 0}
        c["runs"] += 1
        if not rss_ok:
            c["failed"] += 1
        elif not rss:
            c["empty"] += 1
        c["mailing_seen"] = max(by_day) if by_day else c.get("mailing_seen")
        checks[day] = c
    cutoff = (now - timedelta(days=retain_days)).strftime("%Y-%m-%d")
    mailings = {k: v for k, v in sorted(mailings.items()) if k >= cutoff}
    checks = {k: v for k, v in sorted(checks.items()) if k >= cutoff}
    return mailings, checks


def main(now=None):
    now = now or datetime.now(timezone.utc)
    existing, prev = load_existing(OUT_PATH)
    log(f"existing feed holds {len(existing)} records")

    fetched, report, rss = [], {}, []
    for name, fn in SOURCES:
        log(f"source {name}:")
        try:
            got = fn(now)
        except Exception as exc:  # noqa: BLE001
            log(f"  FAILED: {exc}")
            report[name] = {"ok": False, "records": 0, "error": str(exc)[:200]}
            continue
        log(f"  got {len(got)} records")
        report[name] = {"ok": bool(got), "records": len(got)}
        if not got:
            report[name]["error"] = "returned no records"
        if name == "arxiv-rss":
            rss = got
        fetched.extend(got)

    known = set((prev.get("mailings") or {}).keys())
    known.update((r.get("published") or "")[:10] for r in rss)
    log("backfill arxiv-catchup:")
    try:
        caught, bf_results = backfill(now, known)
    except Exception as exc:  # noqa: BLE001
        log(f"  FAILED: {exc}")
        caught, bf_results = [], {}
        report["arxiv-catchup"] = {"ok": False, "records": 0, "error": str(exc)[:200]}
    if bf_results:
        failed = sorted(d for d, r in bf_results.items() if r.get("error"))
        report["arxiv-catchup"] = {"ok": not failed, "records": len(caught), "days": bf_results}
        if failed:
            report["arxiv-catchup"]["error"] = "failed for " + ", ".join(failed)
    elif "arxiv-catchup" not in report:
        log("  no missed mailings")
    fetched.extend(caught)

    if not fetched:
        log("FATAL: every source returned nothing; existing feed left untouched")
        return 1

    merged_map, added, revised = merge(existing, fetched, now)
    records = sorted(merged_map.values(),
                     key=lambda r: (r.get("seen_at", ""), r.get("published", "")), reverse=True)
    records, dropped = prune(records, now, RETAIN_DAYS)
    rss_ok = "error" not in report.get("arxiv-rss", {}) or report["arxiv-rss"]["error"] == "returned no records"
    mailings, checks = update_ledger(prev, rss, rss_ok, now, RETAIN_DAYS, caught, bf_results)

    payload = {
        "schema": SCHEMA,
        "generated_at": now.strftime(TS),
        "category": CATEGORY,
        "sources": report,
        "sources_ok": [n for n, r in report.items() if r["ok"]],
        "window_days": WINDOW_DAYS,
        "retain_days": RETAIN_DAYS,
        "fetched_this_run": len(fetched),
        "added_this_run": added,
        "revised_this_run": revised,
        "pruned_this_run": dropped,
        "record_count": len(records),
        "oldest_retained": min((r.get("published", "") for r in records), default=None),
        "newest_retained": max((r.get("published", "") for r in records), default=None),
        "mailings": mailings,
        "rss_checks": checks,
        "records": records,
    }

    os.makedirs(os.path.dirname(OUT_PATH) or ".", exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=1, ensure_ascii=False)
        fh.write("\n")

    log(
        f"wrote {OUT_PATH}: {len(records)} retained "
        f"({len(fetched)} fetched, {added} new, {revised} revised, {dropped} pruned) "
        f"via {payload['sources_ok']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
