"""Upload the clips to a brand new Immich and see which copies it pairs up."""

import datetime as dt
import json
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

import httpx

URL = "http://127.0.0.1:2283/api"
LIMITS = (0.01, 0.02, 0.03, 0.05, 0.08, 0.1)  # 0.01 is Immich's default


def sql(query: str) -> list[list[str]]:
    cmd = ["docker", "compose", "exec", "-T", "database"]
    cmd += ["psql", "-U", "postgres", "immich", "-At", "-F", ",", "-c", query]
    text = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    return [line.split(",") for line in text.splitlines()]


def ok(r: httpx.Response):  # noqa: ANN201
    assert r.is_success, f"{r.request.method} {r.request.url.path}: {r.status_code} {r.text[:400]}"
    return r.json() if r.content else None


def main() -> None:
    files = sorted(Path(sys.argv[1]).glob("*__*.*"))
    http = httpx.Client(base_url=URL, timeout=120)
    assert ok(http.get("/server/config"))["isInitialized"] is False, "not a new server"
    who = {"email": "main@example.org", "password": "throwaway-1", "name": "Main"}
    ok(http.post("/auth/admin-sign-up", json=who))
    token = ok(http.post("/auth/login", json=who))["accessToken"]
    http.cookies.clear()
    http.headers["authorization"] = f"Bearer {token}"
    version = ok(http.get("/server/version"))

    config = ok(http.get("/system-config"))
    print("Immich", version, "settings:", json.dumps(config["machineLearning"]["clip"]),
          json.dumps(config["machineLearning"]["duplicateDetection"]))  # fmt: skip
    # Only to save time: neither has a part in finding duplicates.
    config["ffmpeg"]["transcode"] = "disabled"
    config["machineLearning"]["facialRecognition"]["enabled"] = False
    r = http.put("/system-config", json=config)
    print("time savers:", r.status_code)

    names: dict[str, tuple[str, str]] = {}
    t0 = dt.datetime(2026, 1, 1, 12, tzinfo=dt.UTC)
    for n, f in enumerate(files):
        when = (t0 + dt.timedelta(hours=n)).isoformat().replace("+00:00", "Z")
        form = {"fileCreatedAt": when, "fileModifiedAt": when}
        if version["major"] < 4:
            form |= {"deviceAssetId": f"live-{n}", "deviceId": "live-test"}
        up = {"assetData": (f.name, f.read_bytes(), "video/mp4")}
        body = ok(http.post("/assets", data=form, files=up))
        assert body["status"] == "created", body
        names[body["id"]] = tuple(f.stem.split("__"))

    # Immich v4 now and then fails to take a video's first frame on a busy
    # machine ("Output stream closed"). Its own "missing" button makes up for it.
    count = 'select count(*) from asset_job_status where "duplicatesDetectedAt" is not null'
    for attempt in range(8):
        last, since = (-1, -1), time.monotonic()
        while time.monotonic() - since < 60:
            now = (int(sql("select count(*) from smart_search")[0][0]), int(sql(count)[0][0]))
            if now == (len(files), len(files)):
                break
            if now != last:
                last, since = now, time.monotonic()
            time.sleep(5)
        print(f"round {attempt}: {now[0]} looked at, {now[1]} checked of {len(files)}")
        if now == (len(files), len(files)):
            break
        body = {"command": "start", "force": False}
        ok(http.put("/jobs/thumbnailGeneration", json=body))
        time.sleep(30)
        ok(http.put("/jobs/smartSearch", json=body))
        time.sleep(60)
        # Videos caught up this way aren't compared until this one is pressed too.
        ok(http.put("/jobs/duplicateDetection", json=body))
    else:
        if now[0] != len(files):
            sys.exit("Immich never finished looking at all the videos")
        print("some were never compared: read the distances, not the list")
    time.sleep(10)

    group: dict[str, str] = {}
    groups = ok(http.get("/duplicates"))
    for g in groups:
        for a in g["assets"]:
            group[a["id"]] = g["duplicateId"]
    mixed = sum(len({names[a["id"]][0] for a in g["assets"]}) > 1 for g in groups)

    dist = defaultdict(dict)
    rows = sql(
        'select a."assetId", b."assetId", a.embedding <=> b.embedding '
        'from smart_search a join smart_search b on a."assetId" < b."assetId"'
    )
    for a, b, d in rows:
        dist[a][b] = dist[b][a] = float(d)

    originals = {c: i for i, (c, v) in names.items() if v == "original"}
    for label, film in (("single shots", False), ("film pieces", True)):
        clips = [c for c in originals if (c.split("-")[0] == "tears") == film]
        print(f"\n{label}: {len(clips)} clips. In Immich's list / closer than each limit")
        for v in sorted({v for _, v in names.values()} - {"original"}):
            ids = [(originals[c], next(i for i, x in names.items() if x == (c, v))) for c in clips]
            found = sum(o in group and group[o] == group.get(i) for o, i in ids)
            d = sorted(dist[o][i] for o, i in ids)
            near = " ".join(f"{x}:{sum(y <= x for y in d)}" for x in LIMITS)
            print(f"  {v:15} listed {found:2}/{len(ids)}  {near}"
                  f"  median {d[len(d) // 2]:.4f} worst {d[-1]:.4f}")  # fmt: skip
    different = [
        (dist[a][b], names[a][0].split("-")[0] == names[b][0].split("-")[0])
        for a in names
        for b in dist[a]
        if a < b and names[a][0] != names[b][0]
    ]
    print(f"\ngroups {len(groups)}, groups mixing different clips {mixed}")
    for x in LIMITS:
        n = sum(d <= x for d, _ in different)
        same_film = sum(d <= x and s for d, s in different)
        print(f"  pairs of different clips closer than {x}: {n} of {len(different)}"
              f" ({same_film} from the same film)")  # fmt: skip


main()
