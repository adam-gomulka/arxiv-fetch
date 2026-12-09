#!/usr/bin/env python3
"""
One-off: replace estimated arrival stamps with real ones recovered from git history.

Schema-1 records migrate with first_seen = seen_at = published (marked
seen_estimated). This walks every commit of the feed file, oldest first, and sets
  first_seen = time of the first commit that held the id
  seen_at    = time of the first commit that held the record's current version
               (or its current announce_type, for INSPIRE-only records)
then drops seen_estimated. Records never seen in history keep their estimate.

Run from the repository root, with full history, then commit the feed:
    git fetch --unshallow        # only if the clone is shallow
    python3 tools/backfill_first_seen.py [feed/astro-ph.CO.json]
Standard library only.
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from fetch_arxiv import SCHEMA, migrate  # noqa: E402

TS = "%Y-%m-%dT%H:%M:%SZ"


def commits(path):
    out = subprocess.check_output(["git", "log", "--reverse", "--format=%H %cI", "--", path], text=True)
    for line in out.splitlines():
        sha, iso = line.split()
        yield sha, datetime.fromisoformat(iso).astimezone(timezone.utc).strftime(TS)


def main(path="feed/astro-ph.CO.json"):
    with open(path, encoding="utf-8") as fh:
        feed = json.load(fh)
    if feed.get("schema") != SCHEMA:       # still schema 1: migrate in place first
        feed["records"] = [migrate(r, feed.get("generated_at", "")) for r in feed["records"]]
        feed["schema"] = SCHEMA
    first_id, first_ver = {}, {}
    n = 0
    for sha, when in commits(path):
        try:
            snap = json.loads(subprocess.check_output(["git", "show", f"{sha}:{path}"]))
        except (subprocess.CalledProcessError, json.JSONDecodeError):
            continue
        n += 1
        for r in snap.get("records", []):
            first_id.setdefault(r["id"], when)
            first_ver.setdefault((r["id"], r.get("version", ""), r.get("announce_type", "")), when)
    fixed = 0
    for r in feed["records"]:
        if not r.get("seen_estimated") or r["id"] not in first_id:
            continue
        r["first_seen"] = first_id[r["id"]]
        r["seen_at"] = first_ver.get((r["id"], r.get("version", ""), r.get("announce_type", "")),
                                     r["first_seen"])
        if r.get("events"):
            r["events"][-1]["seen"] = r["seen_at"]
        del r["seen_estimated"]
        fixed += 1
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(feed, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    print(f"{n} commits read; {fixed} of {len(feed['records'])} records given real arrival stamps")


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
