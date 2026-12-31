"""store.py and mod_lib.py with a GitHub CLI and a compiler of their own: python -m unittest discover -s scripts"""
import hashlib
import io
import json
import pathlib
import sys
import tempfile
import textwrap
import unittest
import zipfile

import mod_lib
import store

BUILD = "5e1f0c2d3a4b5c6d7e8f90a1b2c3d4e5f6a7b8c9"
RUST = "1.92.0"


def hmod(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buffer.getvalue()


MANIFEST = "id = 'veinminer'\nversion = '0.3.0'\napi = '0.2'\n[native]\ngame = '26.3'\nhorizon = 'x'\nmixins = 'y'\n"
CARGO = "[package]\nname = 'veinminer'\nversion = '0.3.0'\nedition = '2024'\n[dependencies]\nhorizon-mod-api = { path = '.horizon/sdk/api/crates/horizon-mod-api' }\n"
MOD = hmod({"horizon-mod.toml": MANIFEST, "Cargo.toml": CARGO, "src/lib.rs": "pub fn hooks() {}"})
# Starling's tools/android_native_sdk.py `mods`, as the base's checkout has it: the library and native-mods.json in
# OUT, and the error a mod that doesn't compile makes Cargo say.
ANDROID_SDK = textwrap.dedent(
    r"""
    import hashlib, json, os, pathlib, sys, tomllib, zipfile
    out, hmod = pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3])
    args = dict(zip(sys.argv[4::2], sys.argv[5::2]))
    assert os.environ["RUSTFLAGS"] == "-C prefer-dynamic"
    with zipfile.ZipFile(hmod) as z:
        manifest = tomllib.loads(z.read("horizon-mod.toml").decode())
        if "src/again.rs" in z.namelist():
            print("   Compiling serde_json v1.0.151\n   Compiling hmod-veinminer v0.3.0 (/x)", file=sys.stderr)
        else:
            print("   Compiling hmod-veinminer v0.3.0 (/x)", file=sys.stderr)
        if "src/broken.rs" in z.namelist():
            sys.exit("error[E0425]: cannot find value `x` in this scope; could not compile `hmod-veinminer`")
    out.mkdir(parents=True)
    library = out / f"lib{manifest['id']}.so"
    library.write_bytes(b"ELF " + args["--abi"].encode())
    identity = f"{os.environ['HORIZON_GAME_BUILD_ID']} {manifest['id']} {manifest['version']} RUST_RELEASE"
    (out / "native-mods.json").write_text(json.dumps({"libraries": [{"file": library.name, "mod": manifest["id"],
        "sha256": hashlib.sha256(library.read_bytes()).hexdigest(), "identity": identity}]}))
    """.replace("RUST_RELEASE", RUST)
)


class Builds(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.mods = self.dir / "mods"
        self.mods.mkdir()
        self.result = self.dir / "result"
        self.result.mkdir()
        self.source = self.dir / "source"
        (self.source / "tools").mkdir(parents=True)
        (self.source / "tools" / "android_native_sdk.py").write_text(ANDROID_SDK)

    def job(self, body, abi="arm64-v8a"):
        source = hashlib.sha256(body).hexdigest()
        (self.mods / f"{source}.hmod").write_bytes(body)
        return {"job": store.job_of(source, abi), "abi": abi, "sha256": source}

    def build(self, body):
        row = self.job(body)
        return mod_lib.build_one(row, self.mods, self.source, self.result, BUILD, "quick"), row["job"]

    def test_a_mod_builds_into_its_library_and_says_who_it_is(self):
        status, job = self.build(MOD)
        self.assertEqual(status["state"], "done", status)
        self.assertEqual(status["identity"], f"{BUILD} veinminer 0.3.0 {RUST}")
        self.assertEqual(status["library"], "libveinminer.so")
        library = self.result / f"{job}.so"
        self.assertEqual(library.read_bytes(), b"ELF arm64-v8a")
        self.assertEqual(status["sha256"], hashlib.sha256(library.read_bytes()).hexdigest())
        # And store.py reads it back as the store keeps it.
        state, kept, _ = store.answer(self.result, job, True)
        self.assertEqual(state, "done")
        self.assertEqual(kept["id"], "veinminer")
        self.assertEqual(kept["source"], hashlib.sha256(MOD).hexdigest())

    def test_what_the_api_route_does_not_take_fails_for_good(self):
        cases = {
            "build script": {"build.rs": "fn main() {}"},
            "crate": {"Cargo.toml": CARGO + "rand = '0.8'\n"},
            "features": {"Cargo.toml": CARGO + "[features]\nx = []\n"},
        }
        for why, files in cases.items():
            body = hmod({"horizon-mod.toml": MANIFEST, "Cargo.toml": CARGO, "src/lib.rs": "", **files})
            status, _ = self.build(body)
            self.assertEqual(status["state"], "failed", why)
            self.assertTrue(status["settled"], why)
            self.assertIn("whole-game Compile", status["error"], why)

    def test_a_crate_of_the_games_own_is_taken_plainly_and_only_while_the_game_stays_as_built(self):
        files = {"horizon-mod.toml": MANIFEST, "src/lib.rs": ""}
        for line in ("serde_json = '1'\n", "sha2 = { version = '0.10' }\n", "log = '0.4'\n"):
            status, _ = self.build(hmod({**files, "Cargo.toml": CARGO + line}))
            self.assertEqual(status["state"], "done", (line, status))
        # Features of a crate the game has are taken (serde's derive, say).
        status, _ = self.build(hmod({**files, "Cargo.toml": CARGO + "serde_json = { version = '1', features = ['raw_value'] }\n"}))
        self.assertEqual(status["state"], "done", status)
        for line in ("log = { git = 'https://example.com/log' }\n", "rand = '0.8'\n",
                     "core = { path = '../outside' }\n"):
            status, _ = self.build(hmod({**files, "Cargo.toml": CARGO + line}))
            self.assertEqual((status["state"], status["settled"]), ("failed", True), line)
            self.assertIn("whole-game Compile", status["error"], line)
        # The game's crates compiled again: no APK has them so.
        status, _ = self.build(hmod({**files, "Cargo.toml": CARGO + "serde_json = '1'\n", "src/again.rs": ""}))
        self.assertEqual(status["state"], "done", status)

    def test_a_crate_of_the_mods_own_inside_its_package_is_taken_by_the_same_rules(self):
        files = {"horizon-mod.toml": MANIFEST, "src/lib.rs": "", "core/src/lib.rs": ""}
        own = "[package]\nname = 'core'\nversion = '1.0.0'\n[features]\naudio = []\n[dependencies]\nserde_json = '1'\n"
        status, _ = self.build(hmod({**files, "Cargo.toml": CARGO + "core = { path = 'core' }\n", "core/Cargo.toml": own}))
        self.assertEqual(status["state"], "done", status)
        for inner in (own + "rand = '0.8'\n", own + "[build-dependencies]\ncc = '1'\n"):
            status, _ = self.build(hmod({**files, "Cargo.toml": CARGO + "core = { path = 'core' }\n", "core/Cargo.toml": inner}))
            self.assertEqual((status["state"], status["settled"]), ("failed", True), inner)

    def test_a_wasm_mod_is_told_it_does_not_run_on_starling_and_content_alone_is_no_native_mod(self):
        plain = "id = 'zoom'\nversion = '3.0.3'\napi = '0.2'\n"
        status, _ = self.build(hmod({"horizon-mod.toml": plain + "[wasm]\nsha512 = 'x'\n", "mod.wasm": "\0asm"}))
        self.assertEqual((status["state"], status["settled"], status["id"], status["version"]),
                         ("failed", True, "zoom", "3.0.3"), status)
        self.assertIn("doesn't run on Starling", status["error"])
        status, _ = self.build(hmod({"horizon-mod.toml": plain, "assets/zoom/lang/en_us.json": "{}"}))
        self.assertEqual((status["state"], status["settled"], status["id"]), ("failed", True, "zoom"), status)
        self.assertNotIn("doesn't run on Starling", status["error"])

    def test_a_file_outside_the_mod_or_a_mod_not_native_is_refused(self):
        for body in (hmod({"../evil": "x", "horizon-mod.toml": MANIFEST, "Cargo.toml": CARGO}),
                     hmod({"horizon-mod.toml": "id = 'x'\nversion = '1'\n", "Cargo.toml": CARGO}),
                     b"not a zip at all"):
            status, _ = self.build(body)
            self.assertEqual(status["state"], "failed")
            self.assertTrue(status["settled"])
        self.assertFalse((self.dir / "evil").exists())

    def test_a_package_refused_before_its_manifest_is_still_an_answer_about_the_catalogs_mod(self):
        row = {**self.job(b"not a zip at all"), "id": "wrench", "version": "1.0.0"}
        status = mod_lib.build_one(row, self.mods, self.source, self.result, BUILD, "quick")
        self.assertEqual((status["state"], status["id"], status["version"]), ("failed", "wrench", "1.0.0"))
        self.assertEqual(store.about_of(status, row["job"])["id"], "wrench")

    def test_a_compile_error_is_the_mods_own_and_settled(self):
        body = hmod({"horizon-mod.toml": MANIFEST, "Cargo.toml": CARGO, "src/lib.rs": "", "src/broken.rs": ""})
        status, _ = self.build(body)
        self.assertEqual(status["state"], "failed")
        self.assertIn("E0425", status["error"])
        self.assertTrue(status["settled"])

    def test_a_mod_with_native_tables_needs_the_whole_game(self):
        manifest = MANIFEST + "[[native.mixin]]\nclass = 'x'\n"
        status, _ = self.build(hmod({"horizon-mod.toml": manifest, "Cargo.toml": CARGO, "src/lib.rs": ""}))
        self.assertEqual((status["state"], status["settled"]), ("failed", True))
        self.assertIn("[native.mixin]", status["error"])

    def test_a_file_not_the_one_asked_for_is_not_built(self):
        row = self.job(MOD)
        (self.mods / f"{row['sha256']}.hmod").write_bytes(MOD + b"changed")
        status = mod_lib.build_one(row, self.mods, self.source, self.result, BUILD, "quick")
        self.assertEqual(status["state"], "failed")


class Publish(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.calls = []

    def gh(self, *args, check=True, quiet=False):
        uploaded = pathlib.Path(args[3]).read_bytes() if args[:2] == ("release", "upload") else None
        self.calls.append((args, uploaded))
        return 1 if args[:2] == ("release", "view") else 0

    def test_a_built_mod_goes_up_library_first_and_its_request_goes(self):
        builds = Builds()
        builds.setUp()
        _, job = builds.build(MOD)
        import os
        os.environ["JOB"] = job
        try:
            store.publish(builds.result, BUILD, self.gh, self.dir / "answer", "0" * 32)
        finally:
            del os.environ["JOB"]
        names = [c[0] for c in self.calls]
        self.assertIn(("release", "create", f"mods-{BUILD}", "--prerelease", "--title", f"Mods for {BUILD[:12]}",
                       "--notes", ""), names)
        uploads = [pathlib.Path(a[3]).name for a in names if a[1] == "upload"]
        self.assertEqual(uploads, [f"{job}.so", f"{job}.json"])
        self.assertEqual(names[-1], ("release", "delete-asset", "requests", f"{'0' * 32}.bin", "-y"))
        status = json.loads(next(data for args, data in self.calls if args[1] == "upload" and args[3].endswith(".json")))
        self.assertEqual(set(status), {"state", "id", "version", "source", "abi", "build", "library", "sha256", "size",
                                       "identity"})

    def test_a_build_of_shards_puts_its_library_in_its_release_and_names_it(self):
        # 0.9.1 and 0.9.2 kept libraries and answers in one release and filled it (2026-12-10).
        builds = Builds()
        builds.setUp()
        _, job = builds.build(MOD)
        import os
        os.environ["JOB"] = job
        try:
            store.publish(builds.result, BUILD, self.gh, self.dir / "answer", "0" * 32, shards=store.SHARDS)
        finally:
            del os.environ["JOB"]
        home = f"mods-{BUILD}-lib{int(job[0], 16) * store.SHARDS // 16}"
        self.assertEqual(store.lib_tag(BUILD, job, store.SHARDS), home)
        uploads = [(a[2], pathlib.Path(a[3]).name) for a, _ in self.calls if a[:2] == ("release", "upload")]
        self.assertEqual(uploads, [(home, f"{job}.so"), (f"mods-{BUILD}", f"{job}.json")])
        status = json.loads(next(data for args, data in self.calls if args[1] == "upload" and args[3].endswith(".json")))
        self.assertEqual(status["release"], home)
        self.assertEqual(store.entry(status, job, 7)["release"], home)
        self.assertNotIn("release", store.entry({**status, "release": "elsewhere"}, job, 7))

    def test_an_error_says_where_it_is_in_the_mod(self):
        said = ("error[E0308]: mismatched types\n   --> native-mods-build/x/src/game/a.rs:177:28\n    |\n"
                "error: could not compile `smod-x` (lib) due to 1 previous error\nwarning: build failed\n")
        self.assertEqual(mod_lib.error_lines(said), ["error[E0308]: mismatched types (src/game/a.rs:177:28)",
                                                     "error: could not compile `smod-x` (lib) due to 1 previous error"])

    def test_a_library_built_again_is_told_as_it_is_now_and_its_old_answer_goes(self):
        # Shoulder Surfing's row went back to the library before: every phone's download "came out damaged" (2026-12-31).
        from unittest import mock
        job = "a" * 32 + ".arm64-v8a"
        old = {"state": "done", "job": job, "id": "x", "version": "1", "source": "a" * 64, "abi": "arm64-v8a",
               "build": BUILD, "file": f"{job}.so", "library": "libx.so", "sha256": "1" * 64, "size": 5, "identity": "i"}
        listed = [{"name": f"{job}.so", "id": 1, "size": 7, "digest": "sha256:" + "2" * 64}, {"name": f"{job}.json", "id": 2}]
        for before in ({"mods": [{**old, "asset": 0, "sha256": "2" * 64, "size": 7}]}, {"mods": [{**old, "asset": 2}]}):
            self.calls.clear()
            put = []
            with mock.patch.object(store, "release_assets", return_value=listed), \
                    mock.patch.object(store, "build_row", return_value=None), mock.patch.dict("os.environ", {"GH_REPO": "owner/repo"}), \
                    mock.patch.object(store, "index_now", return_value=before), \
                    mock.patch.object(store, "fetch_json", return_value=old), \
                    mock.patch.object(store, "put_index", side_effect=lambda tag, made, out, gh: put.append(made)):
                store.write_index(BUILD, self.gh, self.dir / "answer")
            self.assertEqual([(r["sha256"], r["size"]) for r in put[0]["mods"]], [("2" * 64, 7)])
            self.assertIn(f"{job}.json", [a[3] for a, _ in self.calls if a[:2] == ("release", "delete-asset")])

    def test_a_catalogs_answers_go_into_the_index_not_up_as_files(self):
        # Hundreds of answer files from one catalog filled the 0.9.1 store (2026-12-10).
        builds = Builds()
        builds.setUp()
        _, job = builds.build(MOD)
        put = []
        store.publish(builds.result, BUILD, self.gh, self.dir / "answer", into_index=put.extend)
        uploads = [pathlib.Path(a[3]).name for a, _ in self.calls if a[:2] == ("release", "upload")]
        self.assertEqual(uploads, [f"{job}.so"])
        self.assertEqual([(r["job"], r["state"]) for r in put], [(job, "done")])
        failed = {"state": "failed", "job": "f" * 32 + ".arm64-v8a", "id": "x", "error": "no", "settled": True}
        made = store.with_rows({"mods": [], "failed": [{**failed, "job": job}]}, BUILD, put + [failed])
        self.assertEqual([r["job"] for r in made["mods"]], [job])
        self.assertEqual([r["job"] for r in made["failed"]], [failed["job"]])
        # The index after keeps them: the library is there, the failure is for good.
        listed = [{"name": f"{job}.so", "id": 1}]
        again = store.index(BUILD, listed, lambda name: None, made)
        self.assertEqual(([r["job"] for r in again["mods"]], [r["job"] for r in again["failed"] if r["job"] == failed["job"]]),
                         ([job], [failed["job"]]))
    def test_a_build_that_never_ended_may_be_asked_again(self):
        job = store.job_of("a" * 64, "arm64-v8a")
        import os
        os.environ["JOB"] = job
        try:
            store.publish(self.dir / "nothing", BUILD, self.gh, self.dir / "answer", "1" * 32, built=False)
        finally:
            del os.environ["JOB"]
        failure = json.loads(next(data for args, data in self.calls if args[1] == "upload"))
        self.assertEqual((failure["error"], failure["settled"]), (store.DID_NOT_FINISH, False))

    def test_names_that_are_not_a_request_stop_it(self):
        with self.assertRaises(SystemExit):
            store.publish(self.dir, "../etc", self.gh, self.dir / "answer", "0" * 32)
        self.assertEqual(self.calls, [])


class Room(unittest.TestCase):
    def test_a_full_release_loses_its_oldest_held_answers_before_a_publish(self):
        # The 0.9.1 catalog filled its store with hundreds of answers in one run (2026-12-10).
        import time
        from unittest import mock
        import clean
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7200))
        new = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
        listed = [{"name": "index.json", "id": 0, "created_at": old}]
        listed += [{"name": f"{i:032x}.arm64-v8a.so", "id": 1, "created_at": old} for i in range(495)]
        listed += [{"name": f"{i:032x}.arm64-v8a.json", "id": 2, "created_at": old if i < 300 else new} for i in range(495)]
        index = {"mods": [{"id": f"m{i}", "job": f"{i:032x}.arm64-v8a"} for i in range(495)], "failed": []}
        gone = []
        with mock.patch.object(clean, "assets", return_value=listed), \
                mock.patch.object(clean, "delete", side_effect=gone.append), \
                mock.patch.object(store, "index_now", return_value=index), \
                mock.patch.dict("os.environ", {"GH_REPO": "owner/repo"}):
            store.make_room("mods-x", 40)
        # 991 there, 40 coming, 990 at most: 41 go, answers only, the ones a phone may wait on kept.
        self.assertEqual(len(gone), 41)
        self.assertTrue(all(a["name"].endswith(".json") and int(a["name"][:32], 16) < 300 for a in gone))
        gone.clear()
        with mock.patch.object(clean, "assets", return_value=listed[:900]), \
                mock.patch.object(clean, "delete", side_effect=gone.append):
            store.make_room("mods-x", 40)
        self.assertEqual(gone, [])

class IndexNow(unittest.TestCase):
    def test_the_index_is_read_by_its_asset_never_the_cached_download_link(self):
        # 0.9.2's catalog read back a cached copy of the index it had just put up and lost its rows (2026-12-11).
        from unittest import mock
        listed = [{"name": "a.so", "id": 5}, {"name": "index.json", "id": 9}]
        ran = []

        def run(args, **kwargs):
            ran.append(args)
            return mock.Mock(stdout=b'{"mods": [1]}')
        with mock.patch.object(store.subprocess, "run", side_effect=run), \
                mock.patch.object(store, "fetch_json", side_effect=AssertionError("cached link")), \
                mock.patch.dict("os.environ", {"GH_REPO": "owner/repo"}):
            self.assertEqual(store.index_now("mods-x", listed), {"mods": [1]})
            self.assertIsNone(store.index_now("mods-x", []))
        self.assertEqual(ran, [["gh", "api", "-H", "Accept: application/octet-stream",
                                "repos/owner/repo/releases/assets/9"]])

    def test_an_index_another_run_replaced_is_read_again_and_never_taken_for_none(self):
        from unittest import mock
        old, new = [{"name": "index.json", "id": 9}], [{"name": "index.json", "id": 10}]

        def run(args, **kwargs):
            if args[-1].endswith("/9"):
                raise store.subprocess.CalledProcessError(1, args, stderr=b"HTTP 404")
            return mock.Mock(stdout=b'{"mods": [2]}')

        def reading(listings):
            return (mock.patch.object(store.subprocess, "run", side_effect=run),
                    mock.patch.object(store, "release_assets", side_effect=listings),
                    mock.patch.object(store.time, "sleep"),
                    mock.patch.dict("os.environ", {"GH_REPO": "owner/repo"}))
        a, b, c, d = reading([[], new])
        with a, b, c, d:
            self.assertEqual(store.index_now("mods-x", old), {"mods": [2]})
        lone = [{"name": "a.so", "id": 5}]
        a, b, c, d = reading([lone, lone, lone, lone])
        with a, b, c, d, self.assertRaises(SystemExit):
            store.index_now("mods-x", old)

    def test_an_index_cut_short_is_read_from_its_copy_and_never_made_from_nothing(self):
        # 0.9.4's upload died half way on 2026-12-30: an asset by the index's name, "starter", with no file.
        from unittest import mock
        page = [{"name": "index.json", "id": 9, "state": "starter"}, {"name": "a.so", "id": 5, "state": "uploaded"}]
        copy = {"name": "index.previous.json", "id": 8, "state": "uploaded"}

        def at(assets):
            def run(args, **kwargs):
                path = args[-1]
                if path.endswith("/assets/8"):
                    return mock.Mock(stdout=b'{"mods": [3]}')
                self.assertNotIn("/assets/9", path)
                return mock.Mock(stdout=store.json.dumps([assets] if "/assets?" in path else [{"id": 1}]).encode())
            return mock.patch.object(store.subprocess, "run", side_effect=run)
        with mock.patch.dict("os.environ", {"GH_REPO": "owner/repo"}):
            with at(page + [copy]):
                self.assertEqual(store.index_now("mods-x"), {"mods": [3]})
            with at(page), self.assertRaises(SystemExit):
                store.index_now("mods-x")

    def test_the_copy_goes_up_before_the_index(self):
        import tempfile
        ran = []
        with tempfile.TemporaryDirectory() as d:
            store.put_index("mods-x", {"mods": []}, pathlib.Path(d), lambda *a: ran.append(pathlib.Path(a[3]).name))
        self.assertEqual(ran, ["index.previous.json", "index.json"])


class Index(unittest.TestCase):
    def status(self, mod, version, abi="arm64-v8a", state="done"):
        source = hashlib.sha256(f"{mod} {version}".encode()).hexdigest()
        job = store.job_of(source, abi)
        about = {"id": mod, "version": version, "source": source, "abi": abi, "build": BUILD}
        if state == "done":
            return job, {"state": "done", **about, "library": f"lib{mod}.so", "sha256": "e" * 64, "size": 10,
                         "identity": f"{BUILD} {mod} {version} {RUST}"}
        return job, {"state": "failed", **about, "error": "error[E0425]", "settled": True, "at": 1}

    def test_the_index_lists_each_mod_with_its_library_and_the_failures(self):
        a, done = self.status("veinminer", "0.3.0")
        b, failed = self.status("wrench", "1.0.0", state="failed")
        answers = {f"{a}.json": done, f"{b}.failed.json": failed}
        listed = [{"name": n, "id": i} for i, n in enumerate([f"{a}.so", f"{a}.json", f"{b}.failed.json", "index.json"])]
        made = store.index(BUILD, listed, answers.get)
        self.assertEqual([m["id"] for m in made["mods"]], ["veinminer"])
        row = made["mods"][0]
        self.assertEqual((row["file"], row["library"], row["source"]), (f"{a}.so", "libveinminer.so", done["source"]))
        self.assertEqual([m["id"] for m in made["failed"] if not m["job"].startswith("unplayable-")], ["wrench"])

    def test_the_index_lists_the_unplayable_mods_as_failed_for_good(self):
        made = store.index(BUILD, [], {}.get)
        zoom = [row for row in made["failed"] if row["id"] == "zoom"]
        self.assertEqual(len(zoom), 1)
        self.assertTrue(zoom[0]["settled"])
        self.assertNotIn("#", [row["id"] for row in made["failed"]])

    def test_the_index_reads_only_answers_it_doesnt_hold_and_drops_a_library_gone(self):
        a, done = self.status("veinminer", "0.3.0")
        b, other = self.status("carryblock", "0.1.0")
        listed = [{"name": f"{a}.so", "id": 1}, {"name": f"{a}.json", "id": 2}]
        first = store.index(BUILD, listed, {f"{a}.json": done}.get)
        read = []
        listed += [{"name": f"{b}.so", "id": 3}, {"name": f"{b}.json", "id": 4}]
        second = store.index(BUILD, listed, lambda name: read.append(name) or other, first)
        self.assertEqual(read, [f"{b}.json"])
        self.assertEqual(sorted(m["id"] for m in second["mods"]), ["carryblock", "veinminer"])
        third = store.index(BUILD, listed[1:], lambda name: read.append(name), second)
        self.assertEqual([m["id"] for m in third["mods"]], ["carryblock"])

    def test_an_answer_pruned_keeps_its_row_while_the_library_stays(self):
        a, done = self.status("veinminer", "0.3.0")
        b, failed = self.status("wrench", "1.0.0", state="failed")
        old, new = "2026-11-20T23:14:48Z", "2026-11-27T12:00:00Z"
        listed = [{"name": f"{a}.so", "id": 1, "created_at": old}, {"name": f"{a}.json", "id": 2, "created_at": old},
                  {"name": f"{b}.failed.json", "id": 3, "created_at": old}, {"name": "index.json", "id": 4,
                                                                             "created_at": old}]
        first = store.index(BUILD, listed, {f"{a}.json": done, f"{b}.failed.json": failed}.get)
        now = store.calendar.timegm((2026, 11, 27, 13, 0, 0, 0, 0, 0))
        self.assertEqual(sorted(x["id"] for x in store.prunable(first, listed, now)), [2, 3])
        # A fresh answer stays: a phone that asked may still be reading it.
        fresh = [dict(x, created_at=new) for x in listed]
        self.assertEqual(store.prunable(first, fresh, now), [])
        # The answers gone, the rows stay: the library is there, and a failure for good is for good.
        left = [x for x in listed if x["id"] not in (2, 3)]
        second = store.index(BUILD, left, lambda name: self.fail(f"read {name}"), first)
        self.assertEqual([m["id"] for m in second["mods"]], ["veinminer"])
        self.assertEqual([m["id"] for m in second["failed"] if not m["job"].startswith("unplayable-")], ["wrench"])
        # The library gone too (clean.py), its mod goes.
        third = store.index(BUILD, [x for x in left if x["id"] != 1], lambda name: None, second)
        self.assertEqual(third["mods"], [])

    def test_an_answer_that_lies_about_its_job_is_left_out(self):
        a, done = self.status("veinminer", "0.3.0")
        done["source"] = "f" * 64
        made = store.index(BUILD, [{"name": f"{a}.so", "id": 1}, {"name": f"{a}.json", "id": 2}], {f"{a}.json": done}.get)
        self.assertEqual(made["mods"], [])


class Plan(unittest.TestCase):
    catalog = {
        "projects": [
            {"id": "veinminer", "kind": "native-mod", "versions": [
                {"version": "0.3.0", "game": "26.3", "file": {"url": "https://x/v.hmod", "size": 9, "sha256": "a" * 64}},
                {"version": "0.4.0", "game": "26.4", "file": {"url": "https://x/v4.hmod", "size": 9, "sha256": "c" * 64}},
            ]},
            {"id": "pack", "kind": "resourcepack", "versions": [{"file": {"url": "https://x", "size": 1, "sha256": "d" * 64}}]},
            {"id": "gone", "kind": "native-mod", "versions": [{"file": {"url": "https://x", "size": 1, "sha256": "b" * 64}}]},
            {"id": "badfile", "kind": "native-mod", "versions": [{"file": {"url": "https://x", "size": 1, "sha256": "e" * 64}}]},
        ],
        "revoked": [{"id": "gone", "reason": "taken down"}, {"id": "badfile", "sha256": "e" * 64}],
    }

    def test_only_the_newest_version_is_built_and_the_one_before_when_it_failed_for_good(self):
        # 0.9.2's store held 144 older versions among 370 libraries, which clean.py pruned and the next catalog built
        # again; it filled up (2026-12-10).
        catalog = {"projects": [{"id": "tweaks", "kind": "native-mod", "versions": [
            {"version": "0.2.0", "file": {"url": "https://x/2.hmod", "size": 9, "sha256": "2" * 64}},
            {"version": "0.1.5", "file": {"url": "https://x/15.hmod", "size": 9, "sha256": "1" * 64}},
            {"version": "0.1.0", "file": {"url": "https://x/10.hmod", "size": 9, "sha256": "0" * 64}},
        ]}]}
        job = lambda digit: store.job_of(digit * 64, "arm64-v8a")
        versions = lambda have: [p["version"] for p in store.plan(catalog, BUILD, ["arm64-v8a"], have)]
        self.assertEqual(versions(None), ["0.2.0"])
        self.assertEqual(versions({"mods": [{"job": job("2")}], "failed": []}), [])
        failed = {"job": job("2"), "settled": True, "error": "error[E0034]"}
        self.assertEqual(versions({"mods": [], "failed": [failed]}), ["0.1.5"])
        self.assertEqual(versions({"mods": [{"job": job("1")}], "failed": [failed]}), [])
    def test_the_catalogs_native_mods_for_this_game_not_revoked_nor_built(self):
        planned = store.plan(self.catalog, BUILD, ["arm64-v8a"], None, "26.3")
        self.assertEqual([(p["id"], p["version"], p["job"]) for p in planned],
                         [("veinminer", "0.3.0", store.job_of("a" * 64, "arm64-v8a"))])
        have = {"mods": [{"job": store.job_of("a" * 64, "arm64-v8a")}], "failed": []}
        self.assertEqual(store.plan(self.catalog, BUILD, ["arm64-v8a"], have, "26.3"), [])
        # A failure that may pass is planned again; one for good is not.
        maybe = {"mods": [], "failed": [{"job": store.job_of("a" * 64, "arm64-v8a"), "settled": False}]}
        self.assertEqual(len(store.plan(self.catalog, BUILD, ["arm64-v8a"], maybe, "26.3")), 1)
        for error, again in (("This mod has [native.mixin]: it needs the whole-game Compile.", 1),
                             ("error[E0432]: unresolved import `server_side::game_tests`", 1),
                             ("error[E0432]: unresolved import `server_side::other`", 0),
                             ("This mod uses the crate serde_json: it needs the whole-game Compile.", 1),
                             ("This mod uses the crate rand: it needs the whole-game Compile.", 1),
                             ("This mod uses the crate rand, which the game doesn't have: it needs the whole-game Compile.", 0)):
            good = {"mods": [], "failed": [{"job": store.job_of("a" * 64, "arm64-v8a"), "settled": True, "error": error}]}
            self.assertEqual(len(store.plan(self.catalog, BUILD, ["arm64-v8a"], good, "26.3")), again, error)
        self.assertEqual(len(store.plan(self.catalog, BUILD, ["arm64-v8a", "x86_64"], None, "26.3")), 2)
        # Another mod of the registry: only its newest version, for mod_lib.py to say whether it is a wasm mod.
        file = lambda letter: {"url": "https://x/z.hmod", "size": 9, "sha256": letter * 64}
        other = {"projects": [{"id": "zoom", "kind": "mod", "versions": [
            {"version": "3.0.3", "game": "26.3", "file": file("7")}, {"version": "3.0.2", "game": "26.3", "file": file("8")}]}]}
        self.assertEqual([(p["id"], p["version"]) for p in store.plan(other, BUILD, ["arm64-v8a"], None, "26.3")],
                         [("zoom", "3.0.3")])


class Register(unittest.TestCase):
    apk = "https://github.com/starling-client/starling/releases/download/nightly-1/starling-preview-arm64-v8a.apk"

    def test_a_build_comes_first_with_its_profile_and_apk(self):
        older = {"schema": 1, "builds": [{"build": "1" * 40, "date": "2026-11-19", "abis": {}}]}
        made = store.register(older, BUILD, "nightly-1", "quick", "arm64-v8a", self.apk, "2026-11-20")
        self.assertEqual([b["build"] for b in made["builds"]], [BUILD, "1" * 40])
        row = made["builds"][0]
        self.assertEqual((row["nightly"], row["profile"]), ("nightly-1", "quick"))
        self.assertEqual(row["abis"]["arm64-v8a"], {"target": "aarch64-linux-android", "apk": self.apk})
        again = store.register(made, BUILD, None, "quick", "x86_64", None, "2026-11-20")
        self.assertEqual(len(again["builds"]), 2)
        self.assertEqual(sorted(again["builds"][0]["abis"]), ["arm64-v8a", "x86_64"])
        self.assertEqual(again["builds"][0]["nightly"], "nightly-1", "kept")

    def test_what_is_not_a_build_or_an_apk_off_github_is_refused(self):
        with self.assertRaises(ValueError):
            store.register(None, "main", None, "quick", "arm64-v8a")
        with self.assertRaises(ValueError):
            store.register(None, BUILD, None, "release", "arm64-v8a")
        with self.assertRaises(ValueError):
            store.register(None, BUILD, None, "quick", "arm64-v8a", "https://example.com/x.apk")


class Uploads(unittest.TestCase):
    def test_an_upload_github_refuses_is_tried_again_and_other_commands_are_not(self):
        import subprocess
        from unittest import mock
        answers = [subprocess.CompletedProcess([], 1), subprocess.CompletedProcess([], 0)]
        with mock.patch.object(store.subprocess, "run", side_effect=answers) as run, \
                mock.patch.object(store.time, "sleep") as sleep:
            self.assertEqual(store.run_gh("release", "upload", "t", "a.so", "--clobber"), 0)
        self.assertEqual((run.call_count, sleep.call_count), (2, 1))
        bad = subprocess.CompletedProcess([], 1)
        with mock.patch.object(store.subprocess, "run", return_value=bad) as run, mock.patch.object(store.time, "sleep"):
            self.assertEqual(store.run_gh("release", "delete-asset", "t", "a", "-y", check=False), 1)
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
