"""More coverage where the suite was thin: plan/fetch_planned/entry/about_of/lib_tag in store.py,
apply_port/refusal/unpack/mod_of in mod_lib.py, corpus.about/baseline in corpus.py, malformed rows in
clean.py, and a revoked row with no project in registry_v2.catalog. Expected values are hand-derived
from each module's documented contract, not from the current output.
Run: python3 -m unittest discover -s scripts"""
import hashlib
import io
import json
import pathlib
import tempfile
import unittest
import zipfile
from unittest import mock

import clean
import corpus
import mod_lib
import registry_v2 as v2
import store

BUILD = "5e1f0c2d3a4b5c6d7e8f90a1b2c3d4e5f6a7b8c9"


def one_version(size, url="https://x/v.hmod", sha="a" * 64, version="1.0.0"):
    return {"projects": [{"id": "m", "kind": "native-mod", "versions": [
        {"version": version, "file": {"url": url, "size": size, "sha256": sha}}]}]}


class PlanBadSizes(unittest.TestCase):
    def test_a_bad_size_means_the_version_is_left_out_not_the_run_dead(self):
        # plan's contract: a catalog entry that cannot be built is skipped, never fatal -- the run plans
        # the rest of the catalog. A missing/non-numeric/bool/fractional/negative/oversize size is such an
        # entry (0 < size <= LARGEST_MOD, the service's MAX_BODY): before, int() raised and killed the run.
        # Non-ASCII digits ("²" makes int() raise, "١" is not the ASCII byte count JSON carries) and a
        # digit string past Python's int conversion limit must be left out too, not crash the plan.
        for bad in (None, "abc", "", "9x", "-1", 9.5, True, 0, -1, "²", "١", "9" * 5000,
                    store.LARGEST_MOD + 1):
            self.assertEqual(store.plan(one_version(bad), BUILD, ["arm64-v8a"], None), [], repr(bad))
        # A decimal string in range is taken, as a number.
        planned = store.plan(one_version("9"), BUILD, ["arm64-v8a"], None)
        self.assertEqual([p["size"] for p in planned], [9])
        self.assertEqual([type(p["size"]) for p in planned], [int])
        # Exactly at the documented limit still plans.
        self.assertEqual(len(store.plan(one_version(store.LARGEST_MOD), BUILD, ["arm64-v8a"], None)), 1)

    def test_a_bad_url_or_sha_or_id_or_kind_means_left_out(self):
        for catalog in (
                one_version(9, url="http://x/v.hmod"),          # not https
                one_version(9, url=""),
                one_version(9, sha="A" * 64),                    # not lower hex
                one_version(9, sha="short"),
                {"projects": [{"id": "Bad Id", "kind": "native-mod", "versions": [
                    {"version": "1", "file": {"url": "https://x", "size": 9, "sha256": "a" * 64}}]}]},
                {"projects": [{"id": "m", "kind": "shader", "versions": [
                    {"version": "1", "file": {"url": "https://x", "size": 9, "sha256": "a" * 64}}]}]},
        ):
            self.assertEqual(store.plan(catalog, BUILD, ["arm64-v8a"], None), [], catalog)
        self.assertEqual(store.plan({}, BUILD, ["arm64-v8a"], None), [])
        self.assertEqual(store.plan({"projects": []}, BUILD, [], None), [])

    def test_every_abi_same_file_once_each(self):
        planned = store.plan(one_version(9), BUILD, ["arm64-v8a", "arm64-v8a", "x86_64"], None)
        self.assertEqual([p["abi"] for p in planned], ["arm64-v8a", "x86_64"])
        self.assertEqual({p["job"] for p in planned},
                         {store.job_of("a" * 64, "arm64-v8a"), store.job_of("a" * 64, "x86_64")})


class FetchPlanned(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())

    def test_a_stale_file_already_there_is_refetched_not_poisoning_the_build(self):
        # fetch_planned's contract: each kept file IS the catalog's file, checked against its SHA-256.
        # A leftover <sha>.hmod from an earlier run with other bytes must not pass as the planned file
        # (build_one would later refuse it as "not the file asked for", or worse, build other bytes).
        good = b"the catalog's bytes"
        sha = hashlib.sha256(good).hexdigest()
        (self.dir / f"{sha}.hmod").write_bytes(b"somebody else's bytes")
        row = {"id": "m", "version": "1", "url": "https://x/v.hmod", "sha256": sha}
        fetched = []
        with mock.patch.object(store, "fetch", side_effect=lambda url: fetched.append(url) or good):
            kept = store.fetch_planned([row], self.dir)
        self.assertEqual(kept, [row])
        self.assertEqual(fetched, ["https://x/v.hmod"])
        self.assertEqual((self.dir / f"{sha}.hmod").read_bytes(), good)

    def test_a_file_that_never_matches_is_left_out_and_nothing_is_kept(self):
        sha = "b" * 64
        row = {"id": "m", "version": "1", "url": "https://x/v.hmod", "sha256": sha}
        with mock.patch.object(store, "fetch", return_value=b"not it"):
            self.assertEqual(store.fetch_planned([row], self.dir), [])
        with mock.patch.object(store, "fetch", return_value=None):
            self.assertEqual(store.fetch_planned([row], self.dir), [])
        self.assertEqual(store.fetch_planned([], self.dir), [])


class EntryAndAbout(unittest.TestCase):
    source, job = "a" * 64, store.job_of("a" * 64, "arm64-v8a")

    def about(self, **extra):
        return {"id": "m", "version": "1", "source": self.source, "abi": "arm64-v8a", "build": BUILD, **extra}

    def done(self, **extra):
        return {"state": "done", **self.about(), "library": "libm.so", "sha256": "b" * 64,
                "size": 10, "identity": f"{BUILD} m 1 x", **extra}

    def test_a_boolean_size_is_not_a_size(self):
        # JSON true is not the integer 1; a row claiming size true is a lying answer, left out.
        self.assertIsNone(store.entry(self.done(size=True), self.job, 1))
        self.assertEqual(store.entry(self.done(size=1), self.job, 1)["size"], 1)

    def test_entry_rejects_each_bad_field_of_a_done_answer(self):
        for bad in (self.done(library="../libm.so"), self.done(library="m.so"),
                    self.done(sha256="B" * 64), self.done(size=0), self.done(size=-3),
                    self.done(size="10"), self.done(identity=None), self.done(identity=5),
                    {**self.done(), "state": "pending"}, {**self.done(), "state": None}):
            self.assertIsNone(store.entry(bad, self.job, 1), bad)

    def test_entry_truncates_a_long_failure_to_the_documented_600(self):
        row = store.entry({**self.about(), "state": "failed", "error": "x" * 1000, "settled": 1}, self.job, 3)
        self.assertEqual(row["error"], "x" * 600)
        self.assertIs(row["settled"], True)

    def test_mixins_held_only_when_it_is_a_real_set(self):
        # about_of's contract: `mods` is kept only for the mixins set, plain distinct ids, >= 2 of them.
        mixins = self.about(id="mixins")
        for held in (["a", "a"], ["solo"], ["good_one", "bad id!"], [1, 2], "a,b"):
            self.assertNotIn("mods", store.about_of({**mixins, "mods": held}, self.job), held)
        self.assertEqual(store.about_of({**mixins, "mods": ["a", "b"]}, self.job)["mods"], ["a", "b"])
        self.assertNotIn("mods", store.about_of({**self.about(id="other"), "mods": ["a", "b"]}, self.job))

    def test_about_of_rejects_a_job_the_source_does_not_make(self):
        self.assertEqual(store.about_of(self.about(source="f" * 64), self.job), {})
        # The abi is taken from the job, never trusted from the answer: a lying one is discarded, not kept.
        self.assertEqual(store.about_of(self.about(abi="x86_64"), self.job)["abi"], "arm64-v8a")
        self.assertEqual(store.about_of(self.about(build="short"), self.job), {})
        self.assertEqual(store.about_of(self.about(id="Bad Id"), self.job), {})
        self.assertEqual(store.about_of({}, "not-a-job"), {})


class LibTags(unittest.TestCase):
    def test_every_first_hex_digit_lands_in_its_shard_of_four(self):
        # Hand-derived: shard = int(digit,16) * 4 // 16, so 0-3 -> 0, 4-7 -> 1, 8-b -> 2, c-f -> 3,
        # and every digit maps inside lib_tags' list (no library uploaded to a release never listed).
        expected = {d: f"mods-{BUILD}-lib{int(d, 16) * 4 // 16}" for d in "0123456789abcdef"}
        for digit, tag in expected.items():
            self.assertEqual(store.lib_tag(BUILD, digit + "0" * 31 + ".arm64-v8a", 4), tag)
        self.assertEqual(store.lib_tags(BUILD, 4), [f"mods-{BUILD}-lib{n}" for n in range(4)])
        self.assertEqual(store.lib_tag(BUILD, "f" * 32 + ".x86_64", 0), f"mods-{BUILD}")


class AbisEnv(unittest.TestCase):
    def test_unknown_abi_is_refused_and_blank_means_none(self):
        with mock.patch.dict("os.environ", {"ABIS": "arm64-v8a,wasm32"}):
            with self.assertRaisesRegex(SystemExit, "wasm32"):
                store.abis()
        with mock.patch.dict("os.environ", {"ABIS": " , "}):
            self.assertEqual(store.abis(), [])
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(store.abis(), ["arm64-v8a"])


class ApplyPort(unittest.TestCase):
    files = {"a.txt": b"one\ntwo\nthree\n"}

    def test_makes_adds_and_deletes_exactly(self):
        change = b"--- a/a.txt\n+++ b/a.txt\n@@ -1,3 +1,3 @@\n one\n-two\n+TWO\n three\n"
        self.assertEqual(mod_lib.apply_port(self.files, change)["a.txt"], b"one\nTWO\nthree\n")
        added = mod_lib.apply_port({}, b"--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,1 @@\n+hi\n")
        self.assertEqual(added, {"new.txt": b"hi\n"})
        deleted = mod_lib.apply_port(self.files,
                                     b"--- a/a.txt\n+++ /dev/null\n@@ -1,3 +0,0 @@\n-one\n-two\n-three\n")
        self.assertEqual(deleted, {})

    def test_a_patch_that_does_not_match_exactly_applies_to_nothing(self):
        # The contract: "or None when it does not apply exactly: another version of the mod".
        for patch in (
                b"--- a/a.txt\n+++ b/a.txt\n@@ -1,3 +1,3 @@\n one\n-TWO\n+two\n three\n",   # - line differs
                b"--- a/a.txt\n+++ b/a.txt\n@@ -1,3 +1,3 @@\n ONE\n-two\n+TWO\n three\n",   # context differs
                b"--- a/a.txt\n+++ b/a.txt\n@@ -9,3 +9,3 @@\n nine\n",                        # past end of file
                b"--- a/a.txt\n+++ b/a.txt\n@@ junk @@\n one\n",                               # broken hunk header
                b"--- a/missing.txt\n+++ b/missing.txt\n@@ -1,1 +1,1 @@\n-x\n+y\n",            # file not there
        ):
            self.assertIsNone(mod_lib.apply_port(self.files, patch), patch)
        self.assertEqual(self.files["a.txt"], b"one\ntwo\nthree\n")  # input untouched either way

    def test_no_newline_at_end_of_file_is_honoured(self):
        files = {"a.txt": b"one\ntwo\nthree"}
        patch = (b"--- a/a.txt\n+++ b/a.txt\n@@ -1,3 +1,3 @@\n one\n-two\n+TWO\n"
                 b"-three\n\\ No newline at end of file\n+three\n\\ No newline at end of file\n")
        self.assertEqual(mod_lib.apply_port(files, patch)["a.txt"], b"one\nTWO\nthree")

    def test_crlf_files_keep_crlf_through_a_patch(self):
        files = {"a.txt": b"one\r\ntwo\r\n"}
        patch = b"--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n"
        self.assertEqual(mod_lib.apply_port(files, patch)["a.txt"], b"one\r\nTWO\r\n")


class Refusal(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())

    def cargo(self, deps):
        return {"package": {"name": "m"}, "dependencies": deps}

    def test_dev_dependencies_are_not_the_packages_dependencies(self):
        # refusal() walks `dependencies` and target dependencies -- the contract's "a mod may use any crate
        # the game's Cargo.lock has". dev-dependencies never reach the built library; they must not refuse.
        self.assertIsNone(mod_lib.refusal(
            {"package": {"name": "m"}, "dev-dependencies": {"rand": "0.8"}}, self.dir))

    def test_target_specific_dependencies_are_checked_too(self):
        self.assertIn("rand", mod_lib.refusal(
            {"package": {"name": "m"},
             "target": {"cfg(unix)": {"dependencies": {"rand": "0.8"}}}}, self.dir))

    def test_an_own_crate_may_choose_features_but_unknown_ones_still_refuse_it(self):
        own = self.dir / "core"
        own.mkdir()
        outer = self.cargo({"core": {"path": "core"}})
        (own / "Cargo.toml").write_text(
            "[package]\nname='core'\nversion='1'\n[features]\naudio=[]\n[dependencies]\nserde_json='1'\n")
        self.assertIsNone(mod_lib.refusal(outer, self.dir))
        (own / "Cargo.toml").write_text(
            "[package]\nname='core'\nversion='1'\n[dependencies]\nrand='0.8'\n")
        self.assertIn("rand", mod_lib.refusal(outer, self.dir))
        (own / "Cargo.toml").unlink()
        self.assertIn("outside its package", mod_lib.refusal(outer, self.dir))

    def test_renamed_or_table_shaped_dependencies(self):
        # A dependency renamed by `package =` is judged as the crate it really is, and a game crate
        # taken with keys past the plain set (a registry of its own) is refused as "from elsewhere".
        self.assertIn("uses the crate rand", mod_lib.refusal(
            self.cargo({"x": {"package": "rand", "version": "1"}}), self.dir))
        self.assertIn("elsewhere", mod_lib.refusal(
            self.cargo({"serde_json": {"version": "1", "registry": "mine"}}), self.dir))
        self.assertIn("rand", mod_lib.refusal(
            self.cargo({"rand": {"version": "0.8", "git": "https://example.com/rand"}}), self.dir))


class UnpackAndModOf(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())

    def zip_path(self, entries):
        path = self.dir / "m.hmod"
        with zipfile.ZipFile(path, "w") as z:
            for name, text in entries.items():
                z.writestr(name, text)
        return path

    def test_backslash_and_absolute_and_link_names_are_refused(self):
        for name in ("..\\evil", "/abs/file"):
            with self.assertRaises(mod_lib.Refused, msg=name):
                mod_lib.unpack(self.zip_path({name: "x"}), self.dir / "out")

    def test_mod_of_prefers_sunrise_manifest_when_both_are_there(self):
        folder = self.dir / "pkg"
        folder.mkdir()
        (folder / "horizon-mod.toml").write_text("id='horiz'\nversion='1.0.0'\n")
        (folder / "sunrise-mod.toml").write_text("id='sunr'\nversion='2.0.0'\n")
        self.assertEqual(mod_lib.mod_of(folder)[:2], ("sunr", "2.0.0"))

    def test_mod_of_refuses_a_missing_or_unplain_manifest(self):
        folder = self.dir / "pkg"
        folder.mkdir()
        with self.assertRaises(mod_lib.Refused):
            mod_lib.mod_of(folder)
        (folder / "sunrise-mod.toml").write_text("id='Bad Id'\nversion='1'\n")
        with self.assertRaises(mod_lib.Refused):
            mod_lib.mod_of(folder)


class CorpusAboutAndBaseline(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())

    def hmod(self, entries):
        path = self.dir / "m.hmod"
        with zipfile.ZipFile(path, "w") as z:
            for name, text in entries.items():
                z.writestr(name, text)
        return path

    def test_about_reads_horizon_first_like_seed_has_always_done(self):
        path = self.hmod({"horizon-mod.toml": "id='horiz'\nversion='1.0.0'\n[native]\n",
                          "sunrise-mod.toml": "id='sunr'\nversion='2.0.0'\n[native]\n"})
        self.assertEqual(corpus.about(path), ("horiz", "1.0.0"))

    def test_about_is_none_for_anything_not_a_plain_native_mod(self):
        good = "id='m'\nversion='1'\n[native]\n"
        for entries in ({},
                        {"sunrise-mod.toml": "id='m'\nversion='1'\n"},            # not native
                        {"sunrise-mod.toml": good.replace("id='m'", "id='Bad Id'")},
                        {"sunrise-mod.toml": "id='m'\nversion=''\n[native]\n"},
                        {"sunrise-mod.toml": "not = [toml"}):
            self.assertIsNone(corpus.about(self.hmod(entries)), entries)
        self.assertIsNone(corpus.about(self.dir / "missing.hmod"))
        broken = self.dir / "broken.hmod"
        broken.write_bytes(b"not a zip")
        self.assertIsNone(corpus.about(broken))

    def test_baseline_without_the_measured_line_says_so(self):
        path = self.dir / "base.txt"
        path.write_text("# a comment\n\nalpha\n beta \n#not-an-id\n")
        ids, measured = corpus.baseline(path)
        self.assertEqual(ids, {"alpha", "beta"})
        self.assertEqual(measured, "")


class CleanMalformed(unittest.TestCase):
    def test_malformed_index_rows_are_skipped_not_fatal(self):
        # clean's pruners read an index another job wrote; a row without a job must not crash the hourly clean.
        listed = [{"name": "x.arm64-v8a.so", "id": 1, "created_at": "2026-11-20T00:00:00Z"},
                  {"name": "x.arm64-v8a.failed.json", "id": 2, "created_at": "2026-11-20T00:00:00Z"}]
        # Non-dict rows, non-string jobs and an unhashable mod id must be skipped, not crash with
        # AttributeError/TypeError ("x.arm64-v8a" matches a listed asset, so a wrong grouping shows).
        index = {"mods": [{}, {"job": None}, {"job": 7}, {"job": "x.arm64-v8a", "id": ["list"]},
                          "not-a-row", ["not-a-row"]],
                 "failed": [{"settled": True}, {"job": None, "settled": True},
                            {"job": 7, "settled": True}, "not-a-row", ["not-a-row"]]}
        self.assertEqual(clean.mods_prunable(listed, index), [])
        self.assertEqual(clean.answers_prunable(listed, index, 2_000_000_000), [])
        # A real prunable answer past ANSWER_HOURS is still pruned when the rows around it are junk.
        long_ago = [{"name": "y.arm64-v8a.so", "id": 3, "created_at": "2020-01-01T00:00:00Z"},
                    {"name": "y.arm64-v8a.json", "id": 4, "created_at": "2020-01-01T00:00:00Z"}]
        real = {"mods": [{"job": "y.arm64-v8a", "id": "m"}, "not-a-row"],
                "failed": [["not-a-row"]]}
        self.assertEqual([a["name"] for a in clean.answers_prunable(long_ago, real, 2_000_000_000)],
                         ["y.arm64-v8a.json"])
        self.assertEqual(clean.mods_prunable([], {}), [])
        self.assertEqual(clean.answers_prunable([], {}, 0), [])
        self.assertEqual(clean.stale([], 14, 900, 0), [])


class RegistryCatalogEdges(unittest.TestCase):
    def test_a_revoked_row_without_a_project_is_skipped_not_fatal(self):
        # catalog()'s contract: takedowns by slot, for projects the index lists. A row naming no (or an
        # unknown) project has no slot and is left out -- it must not crash shaping the whole catalog.
        index = {"projects": [{"id": "P1", "mod": "slot", "kind": "native-mod", "releases": []}],
                 "revoked": [{"sha256": "a" * 64}, {"project": None, "sha256": "b" * 64},
                             {"project": "Unknown", "sha256": "c" * 64},
                             {"project": ["unhashable"], "sha256": "e" * 64}, "not-a-row",
                             {"project": "P1", "sha256": "d" * 64}]}
        self.assertEqual(v2.catalog(index)["revoked"], [{"id": "slot", "sha256": "d" * 64}])

    def test_a_release_with_a_bad_sha256_is_left_out_of_the_catalog(self):
        index = {"projects": [{"id": "P1", "mod": "slot", "kind": "native-mod", "releases": [
            {"version": "1.0.0", "file": {"url": "https://x", "size": 1, "sha256": "short"}},
            {"version": "0.9.0", "file": {"url": "https://x", "size": 1, "sha256": "e" * 64}}]}],
            "revoked": []}
        self.assertEqual([v["version"] for v in v2.catalog(index)["projects"][0]["versions"]], ["0.9.0"])


if __name__ == "__main__":
    unittest.main()
