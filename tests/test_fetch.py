"""Unit tests for fetch_arxiv.py. Standard library only: python -m unittest discover -s tests"""

import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import fetch_arxiv as fa  # noqa: E402

T1 = datetime(2026, 12, 8, 11, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 9, 11, 0, tzinfo=timezone.utc)
T3 = datetime(2026, 12, 9, 14, 0, tzinfo=timezone.utc)


def rss(i, kind="new", version="1", day="2026-12-08", abstract="An abstract."):
    r = fa.blank_record(i, version)
    r.update(title="T " + i, abstract=abstract, authors=["A B"], announce_type=kind,
             published=f"{day}T05:00:00Z", updated=f"{day}T05:00:00Z", source="arxiv-rss",
             categories=["astro-ph.CO"], primary_category="astro-ph.CO")
    return r


def inspire(i, day="2026-12-05", abstract="A much longer INSPIRE abstract than the RSS one."):
    r = fa.blank_record(i)
    r.update(title="T " + i, abstract=abstract, authors=["B, A"], published=f"{day}T00:00:00Z",
             updated=f"{day}T00:00:00Z", source="inspire", doi="10.1/x")
    return r


class SplitAuthors(unittest.TestCase):
    def test_affiliation_commas(self):
        self.assertEqual(
            fa.split_authors("Ana Ruiz (UConn, USA), Bo Li (KIAS, Seoul, Korea), Cy Do"),
            ["Ana Ruiz (UConn, USA)", "Bo Li (KIAS, Seoul, Korea)", "Cy Do"])

    def test_plain_and_trailing_and(self):
        self.assertEqual(fa.split_authors("A One, B Two, and C Three"), ["A One", "B Two", "C Three"])

    def test_unbalanced_bracket_does_not_swallow(self):
        self.assertIn("C Three", fa.split_authors("A One (X, B Two, C Three"))


class Merge(unittest.TestCase):
    def test_new_record_is_stamped(self):
        m, added, _ = fa.merge({}, [rss("2612.00001")], T1)
        r = m["2612.00001"]
        self.assertEqual(added, 1)
        self.assertEqual(r["first_seen"], "2026-12-08T11:00:00Z")
        self.assertEqual(r["seen_at"], r["first_seen"])
        self.assertEqual(len(r["events"]), 1)

    def test_same_mailing_twice_is_a_noop(self):
        m, _, _ = fa.merge({}, [rss("2612.00001")], T1)
        m, added, revised = fa.merge(m, [rss("2612.00001")], T2)
        self.assertEqual((added, revised), (0, 0))
        self.assertEqual(m["2612.00001"]["seen_at"], "2026-12-08T11:00:00Z")
        self.assertEqual(len(m["2612.00001"]["events"]), 1)

    def test_inspire_never_overwrites_rss(self):
        m, _, _ = fa.merge({}, [rss("2612.00001")], T1)
        m, _, _ = fa.merge(m, [inspire("2612.00001")], T2)
        r = m["2612.00001"]
        self.assertEqual(r["source"], "arxiv-rss")
        self.assertEqual(r["announce_type"], "new")
        self.assertEqual(r["published"], "2026-12-08T05:00:00Z")
        self.assertEqual(r["abstract"], "An abstract.")
        self.assertEqual(r["doi"], "10.1/x")          # filled, since RSS had none
        self.assertEqual(r["seen_at"], "2026-12-08T11:00:00Z")
        self.assertIn("inspire", r["sources"])

    def test_revision_with_identical_abstract_is_kept(self):
        m, _, _ = fa.merge({}, [rss("2612.00001")], T1)
        m, _, revised = fa.merge(m, [rss("2612.00001", "replace", "2", "2026-12-09")], T2)
        r = m["2612.00001"]
        self.assertEqual(revised, 1)
        self.assertEqual((r["announce_type"], r["version"]), ("replace", "2"))
        self.assertEqual(r["seen_at"], "2026-12-09T11:00:00Z")
        self.assertEqual(r["first_seen"], "2026-12-08T11:00:00Z")
        self.assertEqual([e["type"] for e in r["events"]], ["new", "replace"])

    def test_rereading_a_revision_does_not_retrigger(self):
        m, _, _ = fa.merge({}, [rss("2612.00001")], T1)
        m, _, _ = fa.merge(m, [rss("2612.00001", "replace", "2", "2026-12-09")], T2)
        m, _, revised = fa.merge(m, [rss("2612.00001", "replace", "2", "2026-12-09")], T3)
        self.assertEqual(revised, 0)
        self.assertEqual(m["2612.00001"]["seen_at"], "2026-12-09T11:00:00Z")

    def test_inspire_first_then_rss_announcement_does_not_retrigger(self):
        m, _, _ = fa.merge({}, [inspire("2612.00002")], T1)
        m, _, revised = fa.merge(m, [rss("2612.00002", "cross", "1", "2026-12-09")], T2)
        r = m["2612.00002"]
        self.assertEqual(revised, 0)
        self.assertEqual(r["source"], "arxiv-rss")
        self.assertEqual(r["announce_type"], "cross")
        self.assertEqual(r["seen_at"], "2026-12-08T11:00:00Z")

    def test_inspire_first_then_rss_revision_retriggers(self):
        m, _, _ = fa.merge({}, [inspire("2612.00003")], T1)
        m, _, revised = fa.merge(m, [rss("2612.00003", "replace", "2", "2026-12-09")], T2)
        self.assertEqual(revised, 1)
        self.assertEqual(m["2612.00003"]["seen_at"], "2026-12-09T11:00:00Z")


class Migration(unittest.TestCase):
    def test_schema1_record(self):
        old = rss("2611.00001")
        r = fa.migrate(dict(old), "2026-12-09T11:27:02Z")
        self.assertEqual(r["seen_at"], old["published"])
        self.assertTrue(r["seen_estimated"])
        self.assertEqual(r["sources"], ["arxiv-rss"])
        m, added, _ = fa.merge({r["id"]: r}, [rss("2611.00001")], T2)
        self.assertEqual(added, 0)                    # the migrated event matches the re-read

    def test_ledger_seeded_from_rss_records(self):
        recs = [fa.migrate(rss(str(i), day="2026-12-08"), "") for i in range(3)]
        recs.append(fa.migrate(inspire("9"), ""))
        m = fa.seed_mailings(recs)
        self.assertEqual(list(m), ["2026-12-08"])
        self.assertEqual(m["2026-12-08"]["items"], 3)

    def test_idempotent(self):
        r = fa.migrate(rss("2611.00001"), "")
        self.assertIs(fa.migrate(r, ""), r)


class Ledger(unittest.TestCase):
    def test_mailing_and_empty_checks(self):
        mail, checks = fa.update_ledger({}, [rss("1"), rss("2", "cross")], True, T1, 45)
        self.assertEqual(mail["2026-12-08"]["items"], 2)
        self.assertEqual(checks["2026-12-08"]["empty"], 0)
        prev = {"mailings": mail, "rss_checks": checks}
        mail, checks = fa.update_ledger(prev, [], True, T2, 45)
        mail, checks = fa.update_ledger({"mailings": mail, "rss_checks": checks}, [], True, T3, 45)
        self.assertEqual(checks["2026-12-09"], {"runs": 2, "empty": 2, "failed": 0, "mailing_seen": None})

    def test_pre_rebuild_run_is_not_a_check(self):
        early = datetime(2026, 12, 9, 1, 6, tzinfo=timezone.utc)
        _, checks = fa.update_ledger({}, [rss("1")], True, early, 45)
        self.assertEqual(checks, {})


class Prune(unittest.TestCase):
    def test_revision_keeps_old_paper_alive(self):
        r = rss("2610.00001", day="2026-10-01")
        r.update(seen_at="2026-12-01T11:00:00Z")
        kept, dropped = fa.prune([r], T2, 45)
        self.assertEqual((len(kept), dropped), (1, 0))


FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "catchup-2026-12-04.html")


def catchup_page():
    with open(FIXTURE, encoding="utf-8") as fh:
        return fh.read()


class Catchup(unittest.TestCase):
    def test_parse_sections(self):
        recs, info = fa.parse_catchup(catchup_page(), "astro-ph.CO")
        self.assertEqual(info, {"day": "2026-12-04", "settled": True, "complete": True, "total": 6})
        self.assertEqual([r["announce_type"] for r in recs],
                         ["new", "new", "cross", "cross", "replace", "replace"])
        first = recs[0]
        self.assertEqual(first["id"], "2612.04417")
        self.assertEqual(first["version"], "1")
        self.assertEqual(first["title"],
                         "Little Red Dots are merger-compacted galaxies with enveloped black holes")
        self.assertEqual(first["authors"],
                         ["Juan Urrutia", "Malcolm Fairbairn", "Ville Vaskonen", "John Ellis"])
        self.assertEqual(first["categories"], ["astro-ph.CO", "astro-ph.GA"])
        self.assertEqual(first["comment"], "19 pages, 12 figures")
        self.assertTrue(first["abstract"].startswith("The Little Red Dots (LRDs)"))
        self.assertEqual(first["published"], "2026-12-04T05:00:00Z")
        self.assertEqual(first["source"], "arxiv-catchup")
        cross = recs[2]
        self.assertEqual((cross["primary_category"], cross["cross_listed"]), ("hep-th", True))
        self.assertEqual(recs[3]["authors"][0], "Miguel A. García-Aspeitia")
        self.assertIn(r"\cite{Alcantara-Perez:2023jbv}", recs[3]["abstract"])
        self.assertEqual((recs[4]["id"], recs[4]["version"]), ("2506.21677", "2"))
        self.assertEqual(recs[5]["authors"], ["Joël Mayor", "M. Spinelli"])

    def test_replacement_of_cross_list(self):
        page = catchup_page().replace(
            '<span class="primary-subject">Cosmology and Nongalactic Astrophysics (astro-ph.CO)</span>\n'
            '        </div>\n\n        <p class=\'mathjax\'>\n          We present',
            '<span class="primary-subject">Astrophysics of Galaxies (astro-ph.GA)</span>; '
            'Cosmology and Nongalactic Astrophysics (astro-ph.CO)\n'
            '        </div>\n\n        <p class=\'mathjax\'>\n          We present')
        recs, _ = fa.parse_catchup(page, "astro-ph.CO")
        self.assertEqual(recs[4]["announce_type"], "replace-cross")

    def test_newest_day_is_not_settled(self):
        page = catchup_page().replace("Continue to the next day", "")
        _, info = fa.parse_catchup(page, "astro-ph.CO")
        self.assertFalse(info["settled"])

    def test_truncated_section_is_incomplete(self):
        page = catchup_page().replace("showing 2 of 2", "showing 1 of 2", 1)
        _, info = fa.parse_catchup(page, "astro-ph.CO")
        self.assertFalse(info["complete"])

    def test_fewer_entries_than_total_is_incomplete(self):
        page = catchup_page().replace("Total of 6 entries", "Total of 46 entries")
        _, info = fa.parse_catchup(page, "astro-ph.CO")
        self.assertFalse(info["complete"])

    def test_no_announcement_day(self):
        page = ("<h1>Catchup results for Cosmology and Nongalactic Astrophysics on Thu, 29 Oct 2026</h1>"
                '<a href="/catchup/astro-ph.CO/2026-10-30?abs=True&amp;page=1">Continue to the next day</a>'
                "Total of 0 entries for Thu, 29 Oct 2026 <p>No updates for Thu, 29 Oct 2026.</p>")
        recs, info = fa.parse_catchup(page, "astro-ph.CO")
        self.assertEqual((recs, info["day"], info["settled"], info["total"]), ([], "2026-10-29", True, 0))

    def test_summer_mailing_stamp_is_edt(self):
        self.assertEqual(fa.mailing_stamp("2026-10-30"), "2026-10-30T04:00:00Z")


class Backfill(unittest.TestCase):
    NOW = datetime(2026, 12, 13, 13, 29, tzinfo=timezone.utc)   # Sunday

    def test_missed_weekdays_only(self):
        known = {"2026-12-03", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"}
        self.assertEqual(fa.missed_mailings(self.NOW, known, days=10), ["2026-12-04"])
        self.assertEqual(fa.missed_mailings(self.NOW, known, days=3), [])   # weekend, nothing due

    def test_fetches_missed_day_and_records_it(self):
        urls, sleeps = [], []

        def get(url):
            urls.append(url)
            return catchup_page().encode()

        known = {"2026-12-03", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"}
        old_days = fa.BACKFILL_DAYS
        fa.BACKFILL_DAYS = 10
        try:
            recs, results = fa.backfill(self.NOW, known, _get=get, _sleep=sleeps.append)
        finally:
            fa.BACKFILL_DAYS = old_days
        self.assertEqual(urls, ["https://arxiv.org/catchup/astro-ph.CO/2026-12-04?abs=True"])
        self.assertEqual(sleeps, [])
        self.assertEqual(results["2026-12-04"]["items"], 6)
        mail, _ = fa.update_ledger({"mailings": {d: {} for d in known}}, [], True, self.NOW, 45,
                                   recs, results)
        self.assertEqual(mail["2026-12-04"]["via"], "arxiv-catchup")
        self.assertEqual(mail["2026-12-04"]["items"], 6)
        self.assertEqual(mail["2026-12-04"]["by_type"], {"new": 2, "cross": 2, "replace": 2})

    def test_unsettled_day_is_not_recorded(self):
        page = catchup_page().replace("Continue to the next day", "")
        recs, info = fa.parse_catchup(page, "astro-ph.CO")
        res = {"2026-12-04": {"settled": False, "complete": True, "items": len(recs)}}
        mail, _ = fa.update_ledger({}, [], True, self.NOW, 45, recs, res)
        self.assertNotIn("2026-12-04", mail)

    def test_failure_stops_the_run(self):
        calls = []

        def get(url):
            calls.append(url)
            raise OSError("HTTP 403")

        _, results = fa.backfill(self.NOW, set(), _get=get, _sleep=lambda s: None)
        self.assertEqual(len(calls), 1)
        self.assertIn("error", list(results.values())[0])

    def test_backfilled_paper_is_new_and_screenable(self):
        recs, _ = fa.parse_catchup(catchup_page(), "astro-ph.CO")
        m, added, _ = fa.merge({}, recs, self.NOW)
        self.assertEqual(added, 6)
        self.assertEqual(m["2612.04417"]["seen_at"], "2026-12-13T13:29:00Z")

    def test_catchup_then_rss_copy_is_one_event(self):
        recs, _ = fa.parse_catchup(catchup_page(), "astro-ph.CO")
        m, _, _ = fa.merge({}, recs[:1], T1)
        again = rss("2612.04417", day="2026-12-04")
        m, added, revised = fa.merge(m, [again], T2)
        self.assertEqual((added, revised), (0, 0))
        self.assertEqual(len(m["2612.04417"]["events"]), 1)

    def test_catchup_fills_an_inspire_only_record(self):
        m, _, _ = fa.merge({}, [inspire("2612.04417")], T1)
        recs, _ = fa.parse_catchup(catchup_page(), "astro-ph.CO")
        m, _, revised = fa.merge(m, recs[:1], T2)
        r = m["2612.04417"]
        self.assertEqual(revised, 0)
        self.assertEqual((r["source"], r["announce_type"]), ("arxiv-catchup", "new"))
        self.assertEqual(r["seen_at"], "2026-12-08T11:00:00Z")      # already screened via INSPIRE

    def test_catchup_revision_retriggers(self):
        m, _, _ = fa.merge({}, [rss("2506.21677", day="2026-11-20")], T1)
        recs, _ = fa.parse_catchup(catchup_page(), "astro-ph.CO")
        m, _, revised = fa.merge(m, [r for r in recs if r["id"] == "2506.21677"], T2)
        self.assertEqual(revised, 1)
        self.assertEqual(m["2506.21677"]["version"], "2")


if __name__ == "__main__":
    unittest.main()
