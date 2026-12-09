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


if __name__ == "__main__":
    unittest.main()
