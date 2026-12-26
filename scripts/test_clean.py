"""clean.py's choice of what goes: python -m unittest discover -s scripts"""
import calendar
import os
import subprocess
import time
import unittest
from unittest import mock

import clean


def asset(name, days_ago, now):
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - days_ago * 86400))
    return {"name": name, "created_at": at}


class Stale(unittest.TestCase):
    now = calendar.timegm((2026, 11, 15, 12, 0, 0))

    def test_a_full_mods_release_drops_retryable_failures_and_older_versions(self):
        asset = lambda name, when="2026-11-20T00:00:00Z": {"name": name, "id": name, "created_at": when}
        listed = [asset("a.arm64-v8a.so"), asset("a.arm64-v8a.json", "2026-11-20T00:00:00Z"),
                  asset("b.arm64-v8a.so"), asset("b.arm64-v8a.json", "2026-11-22T00:00:00Z"),
                  asset("c.arm64-v8a.failed.json"), asset("d.arm64-v8a.failed.json"),
                  asset("e.arm64-v8a.failed.json"), asset("e.arm64-v8a.json")]
        index = {"mods": [{"id": "x", "job": "a.arm64-v8a", "version": "1"},
                          {"id": "x", "job": "b.arm64-v8a", "version": "2"},
                          {"id": "e", "job": "e.arm64-v8a", "version": "1"}],
                 "failed": [{"job": "c.arm64-v8a", "settled": False}, {"job": "d.arm64-v8a", "settled": True},
                            {"job": "e.arm64-v8a", "settled": True}]}
        gone = sorted(a["name"] for a in clean.mods_prunable(listed, index))
        self.assertEqual(gone, ["a.arm64-v8a.json", "a.arm64-v8a.so", "c.arm64-v8a.failed.json",
                                "e.arm64-v8a.failed.json"])

    def test_the_answers_the_index_holds_go_after_six_hours(self):
        # 0.9.2's store: 369 answers and 260 failures beside 370 libraries, full (2026-12-10).
        listed = [asset("a.arm64-v8a.so", 1, self.now), asset("a.arm64-v8a.json", 1, self.now),
                  asset("b.arm64-v8a.so", 0.1, self.now), asset("b.arm64-v8a.json", 0.1, self.now),
                  asset("c.arm64-v8a.failed.json", 1, self.now), asset("d.arm64-v8a.failed.json", 1, self.now),
                  asset("e.arm64-v8a.json", 1, self.now), asset("index.json", 0, self.now)]
        index = {"mods": [{"job": "a.arm64-v8a"}, {"job": "b.arm64-v8a"}, {"job": "e.arm64-v8a"}],
                 "failed": [{"job": "c.arm64-v8a", "settled": True}, {"job": "d.arm64-v8a", "settled": False}]}
        gone = sorted(a["name"] for a in clean.answers_prunable(listed, index, self.now))
        # b's is a few hours old (a phone may wait for it), d may pass another time, e has no library.
        self.assertEqual(gone, ["a.arm64-v8a.json", "c.arm64-v8a.failed.json"])

    def test_a_failure_no_index_holds_goes_once_read(self):
        # 0.9.2's store: 343 failures of sets, which named no mod, filled it for good (2026-12-26).
        listed = [asset("a.arm64-v8a.failed.json", 1, self.now), asset("b.arm64-v8a.failed.json", 0.1, self.now),
                  asset("c.arm64-v8a.failed.json", 1, self.now), asset("index.json", 1, self.now)]
        index = {"mods": [], "failed": [{"job": "c.arm64-v8a", "settled": False}]}
        gone = [a["name"] for a in clean.answers_prunable(listed, index, self.now)]
        self.assertEqual(gone, ["a.arm64-v8a.failed.json"])

    def test_old_builds_go_and_new_ones_stay(self):
        listed = [asset("new.so", 1, self.now), asset("old.so", 15, self.now)]
        self.assertEqual([a["name"] for a in clean.stale(listed, 14, 900, self.now)], ["old.so"])

    def test_beyond_the_newest_kept_go_oldest_first(self):
        listed = [asset(f"{i}.so", i / 10, self.now) for i in range(5)]
        self.assertEqual([a["name"] for a in clean.stale(listed, 14, 3, self.now)], ["3.so", "4.so"])


class Main(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(os.environ, {"GH_REPO": "owner/repo"})
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(setattr, clean, "left", clean.DELETIONS)

    def test_the_tags_come_from_gh_release_list_without_the_assets(self):
        done = subprocess.CompletedProcess([], 0, stdout="mods-a\nrequests\n")
        with mock.patch.object(clean.subprocess, "run", return_value=done) as run:
            self.assertEqual(clean.release_tags(), ["mods-a", "requests"])
        self.assertEqual(run.call_args.args[0][:3], ["gh", "release", "list"])

    def test_a_listing_that_fails_leaves_the_other_releases_and_fails_the_job(self):
        def fails():
            raise subprocess.CalledProcessError(1, ["gh", "release", "list"], stderr="HTTP 502")
        pruned = []
        with mock.patch.object(clean, "release_tags", side_effect=fails), \
                mock.patch.object(clean, "prune_release", side_effect=lambda tag, *_: pruned.append(tag)):
            with self.assertRaises(SystemExit) as stop:
                clean.main()
        self.assertEqual(pruned[:2], ["requests", "results"])
        self.assertIn("results-f", pruned)
        self.assertEqual(stop.exception.code, "Not cleaned: releases")

    def test_each_store_release_is_pruned_on_its_own(self):
        tried = []

        b = "mods-" + "b" * 40

        def prune(tag, shards=()):
            tried.append((tag, shards))
            if tag == "mods-a":
                raise subprocess.CalledProcessError(1, ["gh"], stderr=b"HTTP 502")
        # A build's library releases go with its mods-<build>, never on their own.
        with mock.patch.object(clean, "release_tags", return_value=["mods-a", "requests", f"{b}-lib1", b, f"{b}-lib0"]), \
                mock.patch.object(clean, "prune_mods", side_effect=prune), \
                mock.patch.object(clean, "prune_release"):
            with self.assertRaises(SystemExit) as stop:
                clean.main()
        self.assertEqual(tried, [("mods-a", []), (b, [f"{b}-lib0", f"{b}-lib1"])])
        self.assertEqual(stop.exception.code, "Not cleaned: mods-a")

    def test_the_index_is_written_again_when_a_deletion_fails_halfway(self):
        listed = [{"name": f"{i}.so", "id": i} for i in range(clean.MODS_PRUNE_AT)] + [{"name": "index.json", "id": -1}]
        gone = listed[:3]
        calls = []

        def delete(asset):
            calls.append(asset["id"])
            if asset["id"] == 1:
                raise subprocess.CalledProcessError(1, ["gh"])
        with mock.patch.object(clean, "assets", return_value=listed), \
                mock.patch.object(clean, "mods_prunable", return_value=gone), \
                mock.patch.object(clean, "delete", side_effect=delete), \
                mock.patch("store.fetch_json", return_value={}), \
                mock.patch("store.write_index") as write:
            with self.assertRaises(subprocess.CalledProcessError):
                clean.prune_mods("mods-" + "a" * 40)
        self.assertEqual(calls, [0, 1])
        self.assertEqual(write.call_args.args[0], "a" * 40)

    def test_a_small_release_whose_index_lists_a_library_gone_gets_its_index_again(self):
        listed = [{"name": "index.json", "id": 1}, {"name": "a.arm64-v8a.so", "id": 2}]
        stale = {"mods": [{"job": "a.arm64-v8a", "file": "a.arm64-v8a.so"},
                          {"job": "b.arm64-v8a", "file": "b.arm64-v8a.so"}]}
        with mock.patch.object(clean, "assets", return_value=listed), \
                mock.patch.object(clean, "delete") as delete, \
                mock.patch("store.fetch_json", return_value=stale), \
                mock.patch("store.write_index") as write:
            clean.prune_mods("mods-" + "b" * 40)
        delete.assert_not_called()
        self.assertEqual(write.call_args.args[0], "b" * 40)

    def test_deletions_stop_at_the_runs_budget(self):
        clean.left = 2
        with mock.patch.object(clean.subprocess, "run") as run:
            clean.delete({"id": 1})
            clean.delete({"id": 2})
            with self.assertRaises(clean.Spent):
                clean.delete({"id": 3})
        self.assertEqual(run.call_count, 2)

    def test_an_asset_another_run_deleted_is_no_failure(self):
        def answer(stderr):
            return mock.patch.object(clean.subprocess, "run",
                                     side_effect=subprocess.CalledProcessError(1, ["gh"], stderr=stderr))
        clean.left = 2
        with answer("gh: Not Found (HTTP 404)"):
            clean.delete({"id": 1})
        with answer("gh: Bad Gateway (HTTP 502)"), self.assertRaises(subprocess.CalledProcessError):
            clean.delete({"id": 2})

    def test_a_spent_budget_ends_the_run_without_failing_it(self):
        with mock.patch.object(clean, "release_tags", return_value=["mods-a", "mods-b"]), \
                mock.patch.object(clean, "prune_mods", side_effect=clean.Spent) as prune, \
                mock.patch.object(clean, "prune_release") as release:
            clean.main()
        self.assertEqual(prune.call_count, 1)
        release.assert_not_called()
        self.assertEqual(clean.left, clean.DELETIONS)

    def test_a_release_is_listed_with_one_call(self):
        with mock.patch.object(clean, "gh_json", return_value={"id": 7, "assets": [{"name": "a.so"}]}) as get:
            self.assertEqual(clean.assets("results-0"), [{"name": "a.so"}])
        get.assert_called_once_with("repos/owner/repo/releases/tags/results-0")

    def test_a_small_release_whose_index_holds_is_left_alone(self):
        listed = [{"name": "index.json", "id": 1}, {"name": "a.arm64-v8a.so", "id": 2}]
        held = {"mods": [{"job": "a.arm64-v8a", "file": "a.arm64-v8a.so"}]}
        with mock.patch.object(clean, "assets", return_value=listed), \
                mock.patch("store.fetch_json", return_value=held), \
                mock.patch("store.write_index") as write:
            clean.prune_mods("mods-" + "c" * 40)
        write.assert_not_called()

    def test_a_full_release_with_no_index_drops_retryable_failures_and_gets_one(self):
        # 2026-12-10: the 0.9.2 store filled before the catalog wrote its index, and nothing was pruned.
        libraries = [{"name": f"{i}.arm64-v8a.so", "id": i} for i in range(clean.RELEASE_HOLDS - 3)]
        failures = [{"name": f"f{i}.arm64-v8a.failed.json", "id": 2000 + i, "created_at": f"2026-12-10T1{i}:00:00Z"}
                    for i in range(3)]
        answers = {"f0.arm64-v8a.failed.json": {"settled": True}, "f1.arm64-v8a.failed.json": {"settled": False},
                   "f2.arm64-v8a.failed.json": {}}
        deleted = []
        with mock.patch.object(clean, "assets", return_value=libraries + failures), \
                mock.patch.object(clean, "delete", side_effect=lambda a: deleted.append(a["id"])), \
                mock.patch("store.download_url", side_effect=lambda tag, name: name), \
                mock.patch("store.fetch_json", side_effect=lambda name: answers.get(name)), \
                mock.patch("store.write_index") as write:
            clean.prune_mods("mods-" + "d" * 40)
        self.assertEqual(deleted, [2001, 2002])
        self.assertEqual(write.call_args.args[0], "d" * 40)

    def test_a_full_release_with_no_index_and_only_settled_failures_makes_room_for_one(self):
        libraries = [{"name": f"{i}.arm64-v8a.so", "id": i} for i in range(clean.RELEASE_HOLDS - 2)]
        failures = [{"name": "new.arm64-v8a.failed.json", "id": 2001, "created_at": "2026-12-10T19:00:00Z"},
                    {"name": "old.arm64-v8a.failed.json", "id": 2000, "created_at": "2026-12-10T18:00:00Z"}]
        deleted = []
        with mock.patch.object(clean, "assets", return_value=libraries + failures), \
                mock.patch.object(clean, "delete", side_effect=lambda a: deleted.append(a["id"])), \
                mock.patch("store.fetch_json", return_value={"settled": True}), \
                mock.patch("store.write_index") as write:
            clean.prune_mods("mods-" + "e" * 40)
        self.assertEqual(deleted, [2000])
        write.assert_called_once()

    def test_a_small_release_with_no_index_gets_one(self):
        listed = [{"name": "a.arm64-v8a.so", "id": 2}, {"name": "a.arm64-v8a.json", "id": 3}]
        with mock.patch.object(clean, "assets", return_value=listed), \
                mock.patch.object(clean, "delete") as delete, \
                mock.patch("store.write_index") as write:
            clean.prune_mods("mods-" + "f" * 40)
        delete.assert_not_called()
        self.assertEqual(write.call_args.args[0], "f" * 40)


if __name__ == "__main__":
    unittest.main()
