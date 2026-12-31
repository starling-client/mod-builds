#!/usr/bin/env python3
"""Compile v2's store: one library per mod, built against a game build (a Nightly), kept in this
repository's releases, where the game reads it straight from GitHub (the Compile service, worker/, is
asked only for a mod the store doesn't have).

    store/builds.json           every game build the store serves, newest first: its Nightly, the Cargo
                                profile of its APK, and its ABIs (each with the Nightly's APK it was
                                checked against)
    mods-<build>/index.json     that build's mods: id, version and the .hmod's SHA-256, to the
                                library's asset and SHA-256, and the mods that failed there
    mods-<build>/<job>.so       one mod's library (job: the .hmod's SHA-256, 32 digits, and the ABI)
    mods-<build>/<job>.json     its answer, which the index is made from; <job>.failed.json if none

    python3 scripts/store.py register              # BUILD, ABI, PROFILE, NIGHTLY, APK: builds.json gets BUILD
    python3 scripts/store.py env                   # BUILD: its PROFILE into GITHUB_ENV
    python3 scripts/store.py plan OUT              # BUILD, ABIS: the catalog's native mods BUILD lacks
    python3 scripts/store.py fetch PLAN DIR        # each planned .hmod, checked against the catalog
    python3 scripts/store.py publish RESULT        # BUILD (+ JOB, ASK, BUILT for one asked mod)
    python3 scripts/store.py index                 # BUILD: mods-<BUILD>/index.json from its answers

Only `publish`, `index` and `register` write, from jobs that run nothing of the mods: the library is
checked and uploaded, and each answer is read as JSON and written again with the fields the game
reads, so nothing a mod made can say more than that.
"""
import calendar
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import registry_v2

SCHEMA = 1
STORE = "store"
BUILDS = "builds.json"
INDEX = "index.json"
# The same index, put up just before INDEX. An upload takes the old file away first: one cut short on 2026-12-30 left
# 0.9.4's store with no index, and the one made next from nothing would have lost 1700 libraries' rows.
PREVIOUS = "index.previous.json"
CATALOG = "https://horizon-rust.github.io/horizon-mods/index.json"
# Sunrise's own catalog, which a game built on Sunrise lists beside Horizon's.
# Each ABI the store builds for, and the Rust target its SDK slices are named after.
TARGETS = {
    "arm64-v8a": "aarch64-linux-android",
    "armeabi-v7a": "armv7-linux-androideabi",
    "x86_64": "x86_64-linux-android",
    "x86": "i686-linux-android",
}
BUILD = re.compile(r"[0-9a-f]{40}")
JOB = re.compile(r"[0-9a-f]{32}\.(%s)" % "|".join(re.escape(abi) for abi in TARGETS))
SHA256 = re.compile(r"[0-9a-f]{64}")
# What a mod's id and version may be in the index (horizon-mod.toml's rules are stricter).
ID = re.compile(r"[a-z0-9_][a-z0-9_.-]{0,63}")
VERSION = re.compile(r"[0-9A-Za-z.+-]{1,64}")
# A library's name on the phone: one plain file name, as native-mods.json takes it.
LIBRARY = re.compile(r"lib[a-z0-9_]{1,64}\.so")
# What a build's .hmod may be at most (the service's MAX_BODY).
LARGEST_MOD = 32 << 20
DID_NOT_FINISH = "The build on GitHub did not finish. Try again."
# The Cargo profiles an APK is built with: `fast` for players' Nightlies (android.yml, as releases), `quick` for
# tests. A mod is built with its APK's.
PROFILES = ("fast", "quick")


def mods_tag(build):
    return f"mods-{build}"


# The releases a build registered from 2026-12-10 on keeps its libraries in, beside mods-<build> (which keeps its index
# and its answers): a release holds 1000 assets, and the 0.9.1 and 0.9.2 stores, libraries and answers in one release,
# filled up again and again (2026-12-10). A job's release is by its first hex digit; the game reads it from the
# index's row or the job's answer (`release`), the Worker from builds.json (`shards`).
SHARDS = 4
LIB_TAG = re.compile(r"mods-[0-9a-f]{40}-lib[0-9]")


def lib_tag(build, job, shards):
    """The release job `job`'s library goes to: mods-<build>-lib<n>, or mods-<build> for a build of no shards."""
    return f"{mods_tag(build)}-lib{int(job[0], 16) * shards // 16}" if shards else mods_tag(build)


def lib_tags(build, shards):
    return [f"{mods_tag(build)}-lib{n}" for n in range(shards)]


def job_of(source, abi):
    """The job of a .hmod whose SHA-256 is `source`, for `abi`: the Worker's `modJobOf`."""
    return f"{source[:32]}.{abi}"


def repo():
    return os.environ["GH_REPO"]


def download_url(tag, name):
    return f"https://github.com/{repo()}/releases/download/{tag}/{name}"


def fetch(url, limit=LARGEST_MOD):
    """The bytes at `url`, or None on a 404."""
    request = urllib.request.Request(url, headers={"User-Agent": "starling-mod-builds"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read(limit + 1)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    if len(body) > limit:
        raise ValueError(f"{url}: more than {limit} bytes")
    return body


def fetch_json(url):
    """The JSON at `url`, or None on a 404."""
    body = fetch(url, 64 << 20)
    return None if body is None else json.loads(body)


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


# ---- the answer of one build ----------------------------------------------------------------------


def answer(result, job, built):
    """What a build's `result` folder says, as the store keeps it: ("done", status, library) or
    ("failed", failure, None). `result/<job>.status.json` is what scripts/mod_lib.py wrote, beside the
    library it names; only the fields below are kept, each checked."""
    status = None
    try:
        status = json.loads((result / f"{job}.status.json").read_text())
    except (OSError, ValueError):
        pass
    if not isinstance(status, dict):
        status = None
    about = about_of(status or {}, job)
    if built and status and status.get("state") == "done" and about:
        library = result / f"{job}.so"
        name = status.get("library")
        size, want = status.get("size"), status.get("sha256")
        identity = status.get("identity")
        if (
            isinstance(name, str)
            and LIBRARY.fullmatch(name)
            and isinstance(identity, str)
            and len(identity) <= 400
            and identity.split(" ")[:1] == [about.get("build")]
            and library.is_file()
            and library.stat().st_size == size
            and sha256_of(library) == want
        ):
            done = {"state": "done", **about, "library": name, "sha256": want, "size": size, "identity": identity}
            return "done", done, library
        return "failed", failure(about or {}, "The build came out different from what it said.", False), None
    if built and status and status.get("state") == "failed":
        error = str(status.get("error") or "The build failed.")[:600]
        return "failed", failure(about or {}, error, bool(status.get("settled"))), None
    return "failed", failure(about or {}, DID_NOT_FINISH, False), None


def about_of(status, job):
    """The mod the answer is of: id, version, the .hmod's SHA-256 and the ABI, when they are plain
    and agree with `job`; else {} (and the index leaves it out)."""
    abi = job.split(".", 1)[1] if JOB.fullmatch(job) else None
    build = status.get("build")
    mod, version, source = status.get("id"), status.get("version"), status.get("source")
    if not (
        abi
        and isinstance(build, str) and BUILD.fullmatch(build)
        and isinstance(mod, str) and ID.fullmatch(mod)
        and isinstance(version, str) and VERSION.fullmatch(version)
        and isinstance(source, str) and SHA256.fullmatch(source)
        and job_of(source, abi) == job
    ):
        return {}
    about = {"id": mod, "version": version, "source": source, "abi": abi, "build": build}
    # A set job's library (the mods with mixins a game has on, built together: mod_lib.py MIXINS) says the mods it
    # holds; the game's Compile reads them to know which of its mods the library plays.
    held = status.get("mods")
    if mod == "mixins" and isinstance(held, list) and len(held) >= 2 and len(set(held)) == len(held) \
            and all(isinstance(m, str) and ID.fullmatch(m) for m in held):
        about["mods"] = held
    return about


def failure(about, error, settled):
    return {"state": "failed", **about, "error": error, "settled": settled, "at": int(time.time())}


def ensure_release(gh, tag, title):
    """Release `tag`, made as a prerelease when it isn't there."""
    if gh("release", "view", tag, "--json", "tagName", check=False, quiet=True) != 0:
        gh("release", "create", tag, "--prerelease", "--title", title, "--notes", "", check=False)


def make_room(tag, needed):
    """Room in mods-<build> release `tag` for `needed` more assets: its oldest answers the index holds past
    ROOM_MINUTES (a phone waits on its own job a few minutes), then the older versions clean.py prunes near the
    limit. A catalog puts hundreds of answers up in one run, which filled the 0.9.1 store before the hourly clean
    came (2026-12-10)."""
    import clean
    listed = clean.assets(tag)
    over = len(listed) + needed - (clean.RELEASE_HOLDS - 10)
    if over <= 0:
        return
    index = index_now(tag, listed) or {}
    gone, names = [], set()
    for a in clean.answers_prunable(listed, index, time.time(), ROOM_MINUTES / 60) + clean.mods_prunable(listed, index):
        if a["name"] not in names:
            names.add(a["name"])
            gone.append(a)
    gone = gone[:over]
    clean.left = len(gone)
    for a in gone:
        clean.delete(a)
    print(f"{tag}: {len(listed)} assets, {len(gone)} deleted to make room for {needed}", flush=True)


# How old an answer the index holds may be to go when a publish needs the room.
ROOM_MINUTES = 30


def publish(result, build, gh, out, ask=None, built=True, room=None, shards=0, into_index=None):
    """Puts the answer of every job in `result` up in mods-<build>, the library before its answer, and
    lets the sealed request go (one asked mod: `ask`, from the Compile service). The jobs are the
    `*.status.json` in `result`, and for an asked mod JOB even when its build left nothing.

    A catalog's jobs (`into_index`, called with their index rows) have no phone waiting on an answer: their
    libraries go up, and their answers and failures for good go straight into the index, no file each. Hundreds of
    answer files from one catalog filled the 0.9.1 store before any could be pruned (2026-12-10)."""
    if not BUILD.fullmatch(build) or (ask is not None and not re.fullmatch(r"[0-9a-f]{32}", ask)):
        sys.exit(f"Not a request: {build} {ask}")
    jobs = sorted({p.name[: -len(".status.json")] for p in result.glob("*.status.json")} if result.is_dir() else set())
    asked = os.environ.get("JOB")
    if asked:
        if not JOB.fullmatch(asked):
            sys.exit(f"Not a job: {asked}")
        jobs = [asked]
    jobs = [job for job in jobs if JOB.fullmatch(job)]
    tag = mods_tag(build)
    ensure_release(gh, tag, f"Mods for {build[:12]}")
    if room and jobs:
        files = 0 if shards else 1
        room(tag, files * len(jobs) if into_index else (files + 1) * len(jobs))
    out.mkdir(parents=True, exist_ok=True)
    told = []
    rows = []
    for job in jobs:
        state, status, library = answer(result, job, built)
        if state == "done":
            so = out / f"{job}.so"
            os.replace(library, so)
            home = lib_tag(build, job, shards)
            if home != tag:
                ensure_release(gh, home, f"Mod libraries for {build[:12]}")
                status = {**status, "release": home}
            gh("release", "upload", home, str(so), "--clobber")
            if into_index:
                rows.append(entry(status, job, 0))
                # The answer of the library before: the index step after this one read it over the new row, and
                # every phone's download of it "came out damaged" (Shoulder Surfing, 2026-12-31).
                gh("release", "delete-asset", tag, f"{job}.json", "-y", check=False)
            else:
                (out / f"{job}.json").write_text(json.dumps(status))
                gh("release", "upload", tag, str(out / f"{job}.json"), "--clobber")
            gh("release", "delete-asset", tag, f"{job}.failed.json", "-y", check=False)
        elif into_index and status.get("settled"):
            rows.append(entry(status, job, 0))
        else:
            (out / f"{job}.failed.json").write_text(json.dumps(status))
            gh("release", "upload", tag, str(out / f"{job}.failed.json"), "--clobber")
        told.append({k: v for k, v in status.items() if k in ("id", "version", "state", "error")})
    if into_index and any(rows):
        into_index([row for row in rows if row])
    if ask:
        gh("release", "delete-asset", "requests", f"{ask}.bin", "-y", check=False)
    print(json.dumps(told))


def with_rows(previous, build, rows):
    """Index `previous` with `rows` in, each job's row replacing the one before (a library done replaces its failure).
    store.index carries them on while the library is there (done) or always (a failure for good)."""
    jobs = {row["job"] for row in rows}
    made = {"schema": SCHEMA, "build": build, "mods": [], "failed": [], **(previous or {})}
    made["mods"] = [r for r in made["mods"] if r.get("job") not in jobs] + [r for r in rows if r["state"] == "done"]
    made["failed"] = [r for r in made["failed"] if r.get("job") not in jobs] + [r for r in rows if r["state"] == "failed"]
    return made


def rows_into_index(build, gh, out):
    """`into_index` for a catalog's publish: mods-<build>/index.json with the rows in, put up again."""
    def put(rows):
        tag = mods_tag(build)
        made = with_rows(index_now(tag), build, rows)
        out.mkdir(parents=True, exist_ok=True)
        put_index(tag, made, out, gh)
        print(f"{tag}: {len(rows)} rows put in the index", flush=True)
    return put


# ---- the index of one build -----------------------------------------------------------------------


def index(build, listed, read, previous=None):
    """mods-<build>/index.json from the release's assets `listed` ({name, id}), reading an answer
    (`read(name)`, its JSON) only when the index before (`previous`) doesn't hold it as it is: the
    index job runs after every build, one at a time. A library gone (clean.py) takes its mod out."""
    names = {a["name"]: a for a in listed}
    kept = {}
    for row in (previous or {}).get("mods", []) + (previous or {}).get("failed", []):
        if isinstance(row, dict) and isinstance(row.get("job"), str):
            kept[(row["job"], row.get("state"))] = row
    mods, failed = [], []
    for name, asset in sorted(names.items()):
        done = name.endswith(".json") and not name.endswith(".failed.json") and name != INDEX
        job = name[: -len(".failed.json")] if name.endswith(".failed.json") else name[: -len(".json")]
        if not (done or name.endswith(".failed.json")) or not JOB.fullmatch(job):
            continue
        # An answer the build replaced since (built again) is read again: its asset is another.
        row = kept.get((job, "done" if done else "failed"))
        if not row or row.get("asset") != asset["id"]:
            status = read(name)
            row = entry(status, job, asset["id"]) if isinstance(status, dict) else None
        if not row or row.get("build", build) != build:
            continue
        # A job once done is never built again (the Worker answers it at once), so its answer
        # stands over any failure before it that publish couldn't delete.
        if done:
            if f"{job}.so" in names:
                mods.append(row)
        # Its library there, the job is done, though its answer was pruned (`prunable`).
        elif f"{job}.json" not in names and f"{job}.so" not in names:
            failed.append(row)
    # Rows whose answers were pruned (`prunable`): a done one while its library is there, a failure for good always.
    seen = {row["job"] for row in mods + failed}
    for (job, state), row in sorted(kept.items()):
        if job in seen or job.startswith("unplayable-") or row.get("build", build) != build:
            continue
        if state == "done" and f"{job}.json" not in names and f"{job}.so" in names:
            mods.append(row)
            seen.add(job)
        elif state == "failed" and row.get("settled") and f"{job}.failed.json" not in names \
                and f"{job}.json" not in names and f"{job}.so" not in names:
            failed.append(row)
            seen.add(job)
    mods = [as_uploaded(row, names.get(f"{row['job']}.so") or {}) for row in mods]
    mods.sort(key=lambda row: row["job"])
    built = {row["id"] for row in mods}
    for mod, why in sorted(unplayable().items()):
        if mod not in built:
            failed.append({"state": "failed", "job": f"unplayable-{mod}", "id": mod, "error": why,
                           "settled": True})
    return {"schema": SCHEMA, "build": build, "mods": mods, "failed": failed}


def as_uploaded(row, library):
    """`row` with the SHA-256 and size GitHub gives of its library: one built again since is the same mod for the
    same game (its job says both), and the phone refuses it by the numbers of the one before."""
    sha = str(library.get("digest") or "").removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", sha) or sha == row.get("sha256"):
        return row
    return {**row, "sha256": sha, "size": library["size"]}


def unplayable():
    """scripts/unplayable.json: catalog mods no build plays (Horizon's WebAssembly mods), by id."""
    rows = json.loads((pathlib.Path(__file__).parent / "unplayable.json").read_text(encoding="utf-8"))
    return {k: v for k, v in rows.items() if ID.fullmatch(k)}


def entry(status, job, asset):
    """One row of the index from an answer, with the fields the game reads, or None."""
    about = about_of(status, job)
    if not about:
        return None
    if status.get("state") == "done":
        name, sha, size, identity = (status.get(k) for k in ("library", "sha256", "size", "identity"))
        if not (
            isinstance(name, str) and LIBRARY.fullmatch(name)
            and isinstance(sha, str) and SHA256.fullmatch(sha)
            and isinstance(size, int) and size > 0
            and isinstance(identity, str)
        ):
            return None
        home = status.get("release")
        return {"state": "done", "job": job, **about, "file": f"{job}.so", "library": name, "sha256": sha,
                "size": size, "identity": identity, "asset": asset,
                **({"release": home} if isinstance(home, str) and LIB_TAG.fullmatch(home) else {})}
    if status.get("state") == "failed":
        return {"state": "failed", "job": job, **about, "error": str(status.get("error", ""))[:600],
                "settled": bool(status.get("settled")), "asset": asset}
    return None


def index_now(tag, listed=None):
    """mods-<build>/index.json as it is now, or None: read by its asset through the API, which an upload replaces,
    never by the download link, whose cache served the copy from before. The catalog's index step read the index
    its publish had just put up that way, made it again without the catalog's rows (which have no answer files) and
    put that up: 0.9.2's store lost 180 libraries' rows and its phones built again what it had (2026-12-11)."""
    listed = release_assets(tag) if listed is None else listed
    asset = next((a for a in listed if a["name"] == INDEX), None)
    if asset is None:
        return previous_index(tag, listed)
    for wait in (2, 4, 8, None):
        try:
            # None: another run has deleted it and not put its own up yet.
            if asset is not None:
                return json.loads(subprocess.run(
                    ["gh", "api", "-H", "Accept: application/octet-stream",
                     f"repos/{repo()}/releases/assets/{asset['id']}"],
                    check=True, capture_output=True,
                ).stdout)
        except subprocess.CalledProcessError:
            if wait is None:
                raise
        if wait is None:
            break
        # Another run's index replaced the one listed: its asset is a new one (a publish failed over it, 2026-12-14).
        time.sleep(wait)
        asset = next((a for a in release_assets(tag) if a["name"] == INDEX), None)
    # Never None here: an index made from nothing loses the rows that have no answer files.
    kept = previous_index(tag, release_assets(tag))
    if kept is not None:
        return kept
    sys.exit(f"{tag}: its index was there and is gone")


def previous_index(tag, listed):
    """mods-<build>/index.previous.json, for when INDEX's upload was cut short; None when neither was ever there.
    Libraries with no answer beside them say there was an index: nothing goes on without it."""
    asset = next((a for a in listed if a["name"] == PREVIOUS), None)
    if asset is not None:
        return json.loads(subprocess.run(
            ["gh", "api", "-H", "Accept: application/octet-stream", f"repos/{repo()}/releases/assets/{asset['id']}"],
            check=True, capture_output=True,
        ).stdout)
    names = {a["name"] for a in listed}
    if any(n.endswith(".so") and f"{n[:-3]}.json" not in names for n in names):
        sys.exit(f"{tag}: it has libraries whose answers are pruned, and no index")
    return None


def put_index(tag, made, out, gh):
    """`made` up as mods-<build>/index.json, with a copy up first: one of the two is always whole."""
    for name in (PREVIOUS, INDEX):
        (out / name).write_text(json.dumps(made, indent=1))
        gh("release", "upload", tag, str(out / name), "--clobber")


def release_assets(tag):
    pages = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo()}/releases/tags/{tag}"],
        check=True, capture_output=True,
    ).stdout
    release = json.loads(pages)[0]
    pages = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo()}/releases/{release['id']}/assets?per_page=100"],
        check=True, capture_output=True,
    ).stdout
    return [{"name": a["name"], "id": a["id"], "created_at": a.get("created_at", "")}
            # "starter": an upload cut short. It has the name and no file.
            for page in json.loads(pages) for a in page if a.get("state", "uploaded") == "uploaded"]


# An answer the index holds goes after this long: a phone that asked for the job has read it by then (it waits on the
# answer file itself, and the Worker lets a request go after six hours, clean.py).
ANSWER_HOURS = 6


def prunable(made, listed, now=None):
    """The assets of `listed` that are answers `made` (the index just uploaded) holds and that are older than
    ANSWER_HOURS: a done job's `<job>.json` while its library is there, a failure for good's `<job>.failed.json`."""
    now = time.time() if now is None else now
    done = {row["job"] for row in made.get("mods", [])}
    settled = {row["job"] for row in made.get("failed", []) if row.get("settled")}
    out = []
    for asset in listed:
        name = asset["name"]
        job = name[: -len(".failed.json")] if name.endswith(".failed.json") else name[: -len(".json")]
        # A failure before the job was done is old news too.
        held = (name.endswith(".failed.json") and (job in settled or job in done)) or (
            name.endswith(".json") and not name.endswith(".failed.json") and job in done)
        if not held or name == INDEX:
            continue
        try:
            made_at = calendar.timegm(time.strptime(asset.get("created_at", ""), "%Y-%m-%dT%H:%M:%SZ"))
        except ValueError:
            continue
        if now - made_at > ANSWER_HOURS * 3600:
            out.append(asset)
    return out


def shard_assets(build, shards):
    """The assets of build `build`'s library releases that are there."""
    listed = []
    for tag in lib_tags(build, shards):
        try:
            listed += release_assets(tag)
        except subprocess.CalledProcessError:
            pass
    return listed


def write_index(build, gh, out):
    tag = mods_tag(build)
    listed = release_assets(tag) + shard_assets(build, int((build_row(build) or {}).get("shards") or 0))
    previous = index_now(tag, listed)
    answers = {}

    def read(name):
        answers[name] = fetch_json(download_url(tag, name))
        return answers[name]

    made = index(build, listed, read, previous)
    out.mkdir(parents=True, exist_ok=True)
    put_index(tag, made, out, gh)
    # An answer that tells of the library before goes: the service puts it back from the index when a phone asks.
    old = {row["job"]: row for row in (previous or {}).get("mods", [])}
    there = {a["name"] for a in listed}
    for row in made["mods"]:
        name = f"{row['job']}.json"
        told = answers.get(name) or old.get(row["job"]) or {}
        if name in there and told.get("sha256", row["sha256"]) != row["sha256"]:
            gh("release", "delete-asset", tag, name, "-y", check=False)
            print(f"{row['job']}: its answer told of the library before, gone")
    print(f"{tag}: {len(made['mods'])} mods, {len(made['failed'])} failed")
    # Only once the index that holds them is up: GitHub keeps 1000 assets per release.
    gone = prunable(made, listed)
    for asset in gone:
        gh("api", "-X", "DELETE", f"repos/{repo()}/releases/assets/{asset['id']}", check=False, quiet=True)
    if gone:
        print(f"{tag}: {len(gone)} answers the index holds pruned, {len(listed) - len(gone)} assets left")


# ---- the builds the store serves -------------------------------------------------------------------


def register(builds, build, nightly, profile, abi, apk=None, date=None, game=None):
    """builds.json with game build `build` for `abi`, first (newest first by date): its Nightly, the Cargo
    profile its APK is built with (a mod is built with the same), and the Nightly's APK the base was checked
    against. A build already there gets the ABI added, or its row replaced for that ABI."""
    if not BUILD.fullmatch(build) or abi not in TARGETS or profile not in PROFILES:
        raise ValueError(f"not a build to register: {build} {abi} {profile}")
    if apk and not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/releases/download/[\w.+-]+/[\w.+-]+\.apk", apk):
        raise ValueError(f"an APK is a GitHub release's download, not {apk}")
    rows = [b for b in (builds or {}).get("builds", []) if isinstance(b, dict) and BUILD.fullmatch(str(b.get("build")))]
    row = next((b for b in rows if b["build"] == build), None)
    if row is None:
        row = {"build": build, "abis": {}, "shards": SHARDS}
        rows.append(row)
    row.update({k: v for k, v in {"nightly": nightly, "date": date or time.strftime("%Y-%m-%d", time.gmtime()),
                                  "game": game, "profile": profile}.items() if v or k not in row})
    row.setdefault("abis", {})[abi] = {"target": TARGETS[abi], **({"apk": apk} if apk else {})}
    rows.sort(key=lambda b: str(b.get("date") or ""), reverse=True)
    return {"schema": SCHEMA, "builds": rows}


def build_row(build):
    """Build `build`'s row of the store's builds.json, or None."""
    listed = fetch_json(download_url(STORE, BUILDS)) or {}
    return next((b for b in listed.get("builds", []) if isinstance(b, dict) and b.get("build") == build), None)


# ---- what the catalog asks for --------------------------------------------------------------------


# What a failure for good said of a mod the build route has since learned to take (mod_lib.py GAME_CRATES): asked again.
# "uses the crate X:" and "chooses features of" were refusals of any crate but a few (before 2026-11-23): a crate the
# game's Cargo.lock has, and a mod's own, are now built ("uses the crate X, which the game doesn't have" is for good).
# "has [native.mixin…]" was a refusal of every mod with [native.*] rows (before 2026-11-24): a staged base builds them.
# "unresolved import `server_side::game_tests`" was the tool leaving out a module of the game's (before 2026-12-30:
# hotfix/e8f7d1528fd3.../).
# "unresolved import `sunrise_theme`" was the tool leaving out a crate the client only renames (the same hotfix).
NOW_TAKEN = re.compile(r"uses the crate [\w-]+:|chooses features of|makes the game's crates build again|"
                       r"The game's crates built again|has \[native\.|"
                       r"unresolved import `(?:server_side::game_tests|sunrise_theme)`")


def port_digest(mod):
    """The SHA-256 of Starling's port of `mod` (scripts/ports/<mod>.patch), or None."""
    path = pathlib.Path(__file__).resolve().parent / "ports" / f"{mod}.patch"
    return hashlib.sha256(path.read_bytes()).hexdigest() if ID.fullmatch(str(mod)) and path.is_file() else None


def plan(catalog, build, abis, have, game=None, rebuild=()):
    """The catalog's native mods to build for `build`: every version of each (not revoked, for the
    build's vanilla `game` when it says one) and each ABI, and the newest version of each other mod, for
    mod_lib.py to say whether it is a wasm mod (the game's catalogs leave those out); but those its index
    `have` holds done or
    failed for good (unless for a reason the route now takes, NOW_TAKEN). Each: id, version, the .hmod's url,
    sha256 and size, its job."""
    revoked = {(r.get("id"), r.get("sha256")) for r in catalog.get("revoked", []) if isinstance(r, dict)}
    # `rebuild`: mods built again although the index holds them (a port fixed after they were built).
    built = {row["job"] for row in (have or {}).get("mods", []) if row.get("id") not in rebuild}
    held = set(built)
    held |= {row["job"] for row in (have or {}).get("failed", [])
             if row.get("settled") and not NOW_TAKEN.search(str(row.get("error", "")))
             # A port made or changed since the failure: built again with it.
             and port_digest(row.get("id")) == row.get("port")}
    planned, seen = [], set()
    for project in catalog.get("projects", []):
        if project.get("kind") not in ("native-mod", "mod") or not ID.fullmatch(str(project.get("id", ""))):
            continue
        if (project["id"], None) in revoked:
            continue
        # The newest version that can be built, alone: a store holds 1000 files, and with every version of every
        # mod clean.py pruned the older ones (mods_prunable keeps the newest) and the next catalog built them again
        # (0.9.2's store: 144 of its 370 libraries were older versions, full on 2026-12-10). An older version a
        # phone has is built when it asks.
        for version in project.get("versions", []):
            file = version.get("file") or {}
            source = str(file.get("sha256", ""))
            if not SHA256.fullmatch(source) or (project["id"], source) in revoked:
                continue
            if game and version.get("game") not in (None, game):
                continue
            if not str(file.get("url", "")).startswith("https://"):
                continue
            if not (0 < int(file.get("size", 0)) <= LARGEST_MOD):
                continue
            for abi in abis:
                job = job_of(source, abi)
                if job in held or job in seen:
                    continue
                seen.add(job)
                planned.append({"id": project["id"], "version": str(version.get("version", "")), "url": file["url"],
                                "sha256": source, "size": int(file["size"]), "abi": abi, "job": job})
            # Built or to be built: the older versions wait for a phone. Failed for good: the one before it.
            if project["kind"] != "native-mod" or any(job_of(source, abi) in built or job_of(source, abi) in seen
                                                      for abi in abis):
                break
    return planned


def fetch_planned(planned, into):
    """Each planned .hmod into `into` as <sha256>.hmod, checked against the catalog's SHA-256; one
    that doesn't match is left out (and so not built)."""
    into.mkdir(parents=True, exist_ok=True)
    kept = []
    for row in planned:
        path = into / f"{row['sha256']}.hmod"
        if not path.is_file():
            body = fetch(row["url"])
            if body is None or hashlib.sha256(body).hexdigest() != row["sha256"]:
                print(f"{row['id']} {row['version']}: not the catalog's file, left out")
                continue
            path.write_bytes(body)
        kept.append(row)
    return kept


# ---- the GitHub CLI --------------------------------------------------------------------------------


# The waits before an upload is tried again: one HTTP 500 lost a whole catalog's publish (2026-12-31 UTC). Uploads are
# made with --clobber, so one that did arrive is only replaced.
UPLOAD_WAITS = (10, 30, 90)


def run_gh(*args, check=True, quiet=False):
    waits = UPLOAD_WAITS if args[:2] == ("release", "upload") and "--clobber" in args else ()
    for wait in waits:
        done = subprocess.run(["gh", *args], check=False, capture_output=quiet)
        if done.returncode == 0:
            return 0
        print(f"upload of {pathlib.Path(args[3]).name} failed, again in {wait} s", flush=True)
        time.sleep(wait)
    done = subprocess.run(["gh", *args], check=check, capture_output=quiet)
    return done.returncode


def abis():
    listed = [a.strip() for a in os.environ.get("ABIS", "arm64-v8a").split(",") if a.strip()]
    unknown = [a for a in listed if a not in TARGETS]
    if unknown:
        sys.exit(f"Not an ABI: {', '.join(unknown)}")
    return listed


def main(argv):
    command = argv[1] if len(argv) > 1 else ""
    build = os.environ.get("BUILD", "")
    if not BUILD.fullmatch(build):
        sys.exit(f"Not a build: {build!r}")
    if command == "publish":
        ask = os.environ.get("ASK") or None
        # The catalog's run asks for no one (no ASK, no JOB).
        catalog = not ask and not os.environ.get("JOB")
        publish(pathlib.Path(argv[2]), build, run_gh, pathlib.Path("answer"), ask,
                os.environ.get("BUILT", "success") == "success", make_room,
                int((build_row(build) or {}).get("shards") or 0),
                rows_into_index(build, run_gh, pathlib.Path("answer")) if catalog else None)
    elif command == "index":
        write_index(build, run_gh, pathlib.Path("answer"))
    elif command == "plan":
        # Horizon's index has been gone since GitHub flagged its organisation (26/11), and Starling
        # takes no new Horizon mods: a catalog that isn't there plans nothing, Sunrise's still does.
        # Sunrise serves only its signed v2 index since 26/11 (registry_v2.py), checked before it is read.
        catalog = fetch_json(CATALOG) or {}
        other = registry_v2.fetch_catalog(lambda url: fetch(url, 64 << 20)) or {}
        catalog = {**catalog, "projects": [*catalog.get("projects", []), *other.get("projects", [])],
                   "revoked": [*catalog.get("revoked", []), *other.get("revoked", [])]}
        known = build_row(build)
        if not known:
            sys.exit(f"{build} is not in the store's {BUILDS}: run store-base.yml for it first")
        try:
            have = index_now(mods_tag(build))
        except (subprocess.CalledProcessError, IndexError):
            have = None  # no mods release yet
        rebuild = set(os.environ.get("REBUILD", "").split())
        planned = plan(catalog, build, [a for a in abis() if a in known["abis"]], have, known.get("game"), rebuild)
        pathlib.Path(argv[2]).write_text(json.dumps(planned, indent=1))
        print(f"{len(planned)} to build for {build[:12]}")
        if out := os.environ.get("GITHUB_OUTPUT"):
            with open(out, "a") as f:
                f.write(f"count={len(planned)}\n")
    elif command == "fetch":
        planned = json.loads(pathlib.Path(argv[2]).read_text())
        kept = fetch_planned(planned, pathlib.Path(argv[3]))
        pathlib.Path(argv[2]).write_text(json.dumps(kept, indent=1))
    elif command == "env":
        # The build's Cargo profile, for the base's cache key and the build itself.
        row = build_row(build)
        if not row:
            sys.exit(f"{build} is not in the store's {BUILDS}: run store-base.yml for it first")
        with open(os.environ["GITHUB_ENV"], "a") as f:
            f.write(f"PROFILE={row.get('profile') or 'fast'}\n")
    elif command == "register":
        made = register(fetch_json(download_url(STORE, BUILDS)), build, os.environ.get("NIGHTLY") or None,
                        os.environ.get("PROFILE", "fast"), os.environ["ABI"], os.environ.get("APK") or None)
        ensure_release(run_gh, STORE, "Compile store")
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / BUILDS
            path.write_text(json.dumps(made, indent=1))
            run_gh("release", "upload", STORE, str(path), "--clobber")
        print(f"{BUILDS}: {len(made['builds'])} builds")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
