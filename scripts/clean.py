#!/usr/bin/env python3
"""Keeps the releases the Compile service uses small: sealed mods older than six hours (a run that never
came, or one whose answer could not be put up: a build waits and runs well under that), and builds
older than RESULT_DAYS or beyond the newest RESULTS_KEPT (a release holds 1000 assets at most). Asking
for the same mods again builds them again."""
import calendar
import json
import os
import sys
import pathlib
import re
import subprocess
import time

# A build's library releases (store.py SHARDS), pruned with its mods-<build>.
LIB_TAG = re.compile(r"mods-[0-9a-f]{40}-lib[0-9]")
RESULT_DAYS = 14
RESULTS_KEPT = 900
LEGACY_KEPT = 600
REQUEST_DAYS = 0.25
# Deletions in one run (clean.yml runs hourly). The workflows' token has 1000 API calls an hour for the whole
# repository, the players' Compiles (mod.yml) included: on 2026-12-05 a clean with 12 days to catch up spent them
# all and a Compile failed. Whatever is left goes in the next run.
DELETIONS = 200
left = DELETIONS


class Spent(Exception):
    """This run's DELETIONS are done."""


def gh_json(*args):
    return json.loads(subprocess.run(["gh", "api", *args], check=True, capture_output=True).stdout)


def assets(tag):
    """Release `tag`'s assets: the release carries all of them (up to 1000), one API call."""
    return gh_json(f"repos/{os.environ['GH_REPO']}/releases/tags/{tag}")["assets"]


def stale(listed, days, kept, now):
    """The assets to delete: older than `days`, or beyond the `kept` newest."""
    newest = sorted(listed, key=lambda a: a["created_at"], reverse=True)
    old = now - days * 86400
    return [
        a
        for i, a in enumerate(newest)
        if i >= kept or calendar.timegm(time.strptime(a["created_at"], "%Y-%m-%dT%H:%M:%SZ")) < old
    ]


# A build's mods release (mods-<build>) past this many assets is pruned (a release holds 1000 at most: a full one
# took no new library, so Compile failed for every mod not built yet, 2026-11-23).
MODS_PRUNE_AT = 800


def mods_prunable(listed, index):
    """The assets of a mods-<build> release that can go, oldest kind first: an answer that may pass another time
    (a failure not settled, built again when asked), a failure a library has replaced, and a library of a mod
    whose newer version (by when it was built) is there for the same ABI. A phone with the older version asks
    for it again and it is built again."""
    by_name = {a["name"]: a for a in listed}
    gone = []
    for row in index.get("failed", []):
        job = row.get("job", "")
        if not row.get("settled") or f"{job}.json" in by_name:
            gone.append(f"{job}.failed.json")
    newest = {}
    for row in index.get("mods", []):
        key = (row.get("id"), row.get("job", "").partition(".")[2])
        # When it was built: its answer's time, or its library's once the answer was pruned (store.prunable).
        made = (by_name.get(f"{row.get('job')}.json") or by_name.get(f"{row.get('job')}.so") or {}).get("created_at", "")
        newest.setdefault(key, []).append((made, row["job"]))
    for rows in newest.values():
        for _, job in sorted(rows, reverse=True)[1:]:
            gone += [f"{job}.so", f"{job}.json"]
    return [by_name[name] for name in gone if name in by_name]


def answers_prunable(listed, index, now, hours=None):
    """The answer files of a mods-<build> release its index holds, older than ANSWER_HOURS: a library's
    `<job>.json` (its index row stays while `<job>.so` is there) and a failure for good's `<job>.failed.json` (the
    index keeps those always, store.index). A phone reads the index first and waits for an answer only for a job it
    lacked, a few minutes after asking. Kept, the answers were most of a store: the 0.9.2 one held 369 of them and
    260 failures beside 370 libraries, and every catalog after it failed to publish (2026-12-10)."""
    by_name = {a["name"]: a for a in listed}
    old = now - (ANSWER_HOURS if hours is None else hours) * 3600

    def aged(name):
        a = by_name.get(name)
        return a and calendar.timegm(time.strptime(a["created_at"], "%Y-%m-%dT%H:%M:%SZ")) < old

    gone = [f"{row.get('job')}.json" for row in index.get("mods", [])
            if f"{row.get('job')}.so" in by_name and aged(f"{row.get('job')}.json")]
    gone += [f"{row.get('job')}.failed.json" for row in index.get("failed", [])
             if row.get("settled") and aged(f"{row.get('job')}.failed.json")]
    # A failure whose answer names no mod is in no index (store.about_of): once a phone has read it, it goes too. A
    # set's failures were so, and 343 of them filled the 0.9.2 store for good: every Compile of it that built then
    # failed to publish (2026-12-26). A job whose failure is gone is built again when asked.
    held = {row.get("job") for row in index.get("failed", [])}
    gone += [name for name in by_name if name.endswith(".failed.json")
             and name[: -len(".failed.json")] not in held and aged(name)]
    return [by_name[name] for name in gone]


# How long an answer the index holds stays beside it: past a phone's wait for a build it asked for.
ANSWER_HOURS = 6


def unindexed_prunable(listed, read):
    """The assets of a mods-<build> release with no index that can go: its failures that may pass another time, read
    from their answers, and when every failure is for good and the release is full, its oldest failure, so the index
    has a place. The index is written by the catalog at its end, and the 0.9.2 store filled before it (2026-12-10):
    with no index nothing was pruned and every new Compile of 0.9.2 failed to publish."""
    failed = sorted((a for a in listed if a["name"].endswith(".failed.json")), key=lambda a: a.get("created_at", ""))
    gone = [a for a in failed if not (read(a["name"]) or {}).get("settled")]
    if not gone and len(listed) >= RELEASE_HOLDS and failed:
        gone = failed[:1]
    return gone


# The assets a GitHub release holds at most.
RELEASE_HOLDS = 1000


def release_tags():
    """Every release's tag, from `gh release list` (GraphQL, the tags alone). The REST list of releases carries every
    asset of each one, up to 1000 apiece, and from 2026-11-23 on it answered 502: nothing was pruned, and the 0.9.0
    store filled up (2026-12-05)."""
    return subprocess.run(["gh", "release", "list", "-R", os.environ["GH_REPO"], "-L", "1000", "--json", "tagName",
                           "-q", ".[].tagName"], check=True, capture_output=True, text=True).stdout.split()


def delete(asset):
    global left
    if left <= 0:
        raise Spent()
    left -= 1
    try:
        subprocess.run(["gh", "api", "-X", "DELETE", f"repos/{os.environ['GH_REPO']}/releases/assets/{asset['id']}"],
                       check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as error:
        # Gone already: two publishes make room at once in a store that is nearly full, and the second one failed
        # over the first one's deletion, its library never put up (2026-12-14).
        if "HTTP 404" not in (error.stderr or ""):
            print(error.stderr, file=sys.stderr)
            raise


def prune_mods(tag, now=None, shards=()):
    """mods-<build> release `tag`: the answers its index holds (answers_prunable), and when near the limit more
    (mods_prunable), its index written again; and written again too when it lists a library that is gone (a clean
    stopped before the index, as the job's timeout did). A build's library releases (`shards`, mods-<build>-lib<n>)
    are pruned with it: its index holds their libraries."""
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    import store
    own = assets(tag)
    held = [assets(shard) for shard in shards]
    listed = own + [a for part in held for a in part]
    names = {a["name"] for a in listed}
    index = (store.fetch_json(store.download_url(tag, store.INDEX)) or {}) if store.INDEX in names else {}
    missing = [row for row in index.get("mods", []) if isinstance(row, dict) and row.get("file") not in names]
    unindexed = bool(own) and store.INDEX not in names
    # Near the limit: the fullest of the releases.
    fullest = max([len(own), *(len(part) for part in held)])
    if unindexed:
        gone = [] if fullest < MODS_PRUNE_AT else \
            unindexed_prunable(listed, lambda name: store.fetch_json(store.download_url(tag, name)))
    else:
        gone = answers_prunable(listed, index, time.time() if now is None else now)
        if fullest - len(gone) >= MODS_PRUNE_AT:
            names = {a["name"] for a in gone}
            gone += [a for a in mods_prunable(listed, index) if a["name"] not in names]
    deleted = 0
    try:
        for asset in gone:
            delete(asset)
            deleted += 1
    finally:
        if gone or missing:
            print(f"{tag}: {len(listed)} assets, {deleted} deleted, {len(missing)} gone from the index", flush=True)
        # Even when a deletion failed: the index no longer lists a library that is gone.
        # A release with no index gets one once it has a place: the next run prunes it as any other.
        if deleted or missing or (unindexed and len(own) - deleted < RELEASE_HOLDS):
            store.write_index(tag.removeprefix("mods-"), store.run_gh, pathlib.Path("answer"))


def prune_release(tag, days, kept, now):
    gone = stale(assets(tag), days, kept, now)
    deleted = 0
    try:
        for asset in gone:
            delete(asset)
            deleted += 1
    finally:
        print(f"{tag}: {deleted} of {len(gone)} deleted", flush=True)


def main():
    global left
    left = DELETIONS
    now = time.time()
    # Each release on its own: one GitHub fails on (a 502) leaves the others to be cleaned, and the job fails after.
    broken = []

    def attempt(name, do):
        try:
            return do()
        except (subprocess.CalledProcessError, OSError, ValueError) as e:
            broken.append(name)
            said = getattr(e, "stderr", None)
            said = said.decode(errors="replace") if isinstance(said, bytes) else (said or "")
            print(f"{name}: {e} {said.strip()}", flush=True)

    try:
        tags = attempt("releases", release_tags) or []
        for tag in tags:
            if tag.startswith("mods-") and not LIB_TAG.fullmatch(tag):
                shards = sorted(t for t in tags if t.startswith(f"{tag}-lib"))
                attempt(tag, lambda tag=tag, shards=shards: prune_mods(tag, shards=shards))
        shards = [(f"results-{c}", RESULT_DAYS, RESULTS_KEPT) for c in "0123456789abcdef"]
        # "results" is the release before the shards: a release holds 1000 assets at most, and one
        # filled in the first evening, so builds go to results-<first hex digit of the job> now.
        for tag, days, kept in [("requests", REQUEST_DAYS, 10**9), ("results", RESULT_DAYS, LEGACY_KEPT), *shards]:
            attempt(tag, lambda tag=tag, days=days, kept=kept: prune_release(tag, days, kept, now))
    except Spent:
        print(f"{DELETIONS} deletions done: the rest in the next run", flush=True)
    if broken:
        sys.exit(f"Not cleaned: {', '.join(broken)}")


if __name__ == "__main__":
    main()
