#!/usr/bin/env python3
"""TEST BRANCH: the registry's mods planned for a build no store has, and the answers against a published store.

    BUILD=<commit> ABI=<abi> [ONLY="a b"] python3 scripts/teste.py plan OUT
    python3 scripts/teste.py compare PLAN RESULT
"""
import json
import os
import pathlib
import sys

import registry_v2
import store

# Starling 0.9.3's store.
BEFORE = "e8f7d1528fd3384287110e52b62f770e0bae0df6"


def before():
    return store.fetch_json(store.download_url(store.mods_tag(BEFORE), store.INDEX)) or {}


def plan(out):
    catalog = registry_v2.fetch_catalog(lambda url: store.fetch(url, 64 << 20))
    if not catalog:
        sys.exit("no registry")
    only = set(os.environ.get("ONLY", "").split())
    rows = store.plan(catalog, os.environ["BUILD"], [os.environ["ABI"]], None, None)
    # What 0.9.3 plays today, even where the registry has a newer version by now.
    seen = {row["job"] for row in rows}
    had = {row["job"] for row in before().get("mods", [])}
    for project in catalog["projects"]:
        for version in project.get("versions", []):
            file = version.get("file") or {}
            job = store.job_of(str(file.get("sha256", "")), os.environ["ABI"])
            if job in had and job not in seen:
                seen.add(job)
                rows.append({"id": project["id"], "version": str(version.get("version", "")), "url": file["url"],
                             "sha256": file["sha256"], "size": int(file["size"]), "abi": os.environ["ABI"],
                             "job": job})
                break
    if only:
        rows = [row for row in rows if row["id"] in only]
    pathlib.Path(out).write_text(json.dumps(rows, indent=1))
    print(len(rows), "to build")


def compare(planned, result):
    rows = json.loads(pathlib.Path(planned).read_text())
    old = before()
    had = {row["job"] for row in old.get("mods", [])}
    had_ids = {row["id"] for row in old.get("mods", [])}
    ok, lost, still, unknown = [], [], [], []
    for row in rows:
        path = pathlib.Path(result) / f"{row['job']}.status.json"
        name = f"{row['id']} {row['version']}"
        if not path.is_file():
            unknown.append((name, "no answer"))
            continue
        status = json.loads(path.read_text())
        if status.get("state") == "done":
            ok.append((name, "new" if row["job"] not in had else ""))
        else:
            why = str(status.get("error", "")).replace("\n", " / ")[:300]
            (lost if row["job"] in had else still).append(
                (name, why + (" (0.9.3 has another version)" if row["job"] not in had and row["id"] in had_ids else "")))
    print(f"built {len(ok)}, LOST {len(lost)}, failed on 0.9.3 too or never built {len(still)}, no answer {len(unknown)}")
    for title, listed in (("LOST", lost), ("Failed, not in 0.9.3's store", still), ("No answer", unknown),
                          ("Built", ok)):
        print(f"\n## {title}\n")
        for name, why in sorted(listed):
            print(f"- {name}: {why}" if why else f"- {name}")


if __name__ == "__main__":
    {"plan": lambda: plan(sys.argv[2]), "compare": lambda: compare(sys.argv[2], sys.argv[3])}[sys.argv[1]]()
