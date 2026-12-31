"""Exercise real source managers in an isolated CI container, without Discord."""
import json
import os
import subprocess
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

soundy = os.environ["SOURCE"] == "soundy"
failures = []


def get(path):
    req = Request("http://127.0.0.1:2333/v4/" + path, headers={"Authorization": "ci-only"})
    with urlopen(req, timeout=30) as response:
        return json.load(response)


def check(name, passed):
    print("PASS" if passed else "FAIL", name)
    if not passed:
        failures.append(name)


for _ in range(60):
    try:
        info = get("info")
        break
    except OSError:
        time.sleep(2)
else:
    raise SystemExit("Lavalink unavailable")

plugins = {p["name"]: p["version"] for p in info["plugins"]}
print(info["version"]["semver"], plugins, info["sourceManagers"])
check("node", info["version"]["semver"] == os.environ["VERSION"])
check("YouTube plugin", plugins.get("youtube-plugin") == "2.0.0-rc.1")
if soundy:
    check("Soundy plugin", plugins.get("soundy") == "2.0.0")
    check("one SoundCloud manager", info["sourceManagers"].count("soundcloud") == 1)

subprocess.run(["docker", "exec", "probe", "touch", "/tmp/run-frames"], check=True)
queries = [
    ("youtube", "ytsearch:Apollo 11", "search"),
    ("youtube", "https://www.youtube.com/watch?v=jNQXAC9IVRw", "track"),
]
if soundy:
    queries += [
        ("soundcloud", "scsearch:Apollo 11", "search"),
        ("soundcloud", "https://soundcloud.com/nasa/apollo-11-thats-one-small-step-for-a-man", "track"),
        ("soundcloud", "https://soundcloud.com/nasa/apollo-11-we-have-a-lift-off", "track"),
    ]
for source, query, kind in queries:
    label = source + " " + query
    try:
        result = get("loadtracks?" + urlencode({"identifier": query}))
        data = result["data"]
        if result["loadType"] != kind:
            check(label + " got " + result["loadType"], False)
            continue
        tracks = data if kind == "search" else [data]
        check(label + " count=" + str(len(tracks)), bool(tracks) and all(
            t["encoded"] and t["info"]["sourceName"] == source and
            (kind == "search" or t["info"]["uri"] == query) for t in tracks
        ))
    except Exception as exc:
        check(label + " " + type(exc).__name__, False)

for _ in range(75):
    output = subprocess.run(["docker", "exec", "probe", "cat", "/tmp/frames-result"],
                            capture_output=True, text=True)
    if output.returncode == 0:
        print(output.stdout)
        for source in (["soundcloud", "youtube"] if soundy else ["youtube"]):
            check(source + " decoded", source + " ok" in output.stdout.splitlines())
        break
    time.sleep(2)
else:
    check("frame counter timed out", False)

if failures:
    raise SystemExit("Failed: " + ", ".join(failures))
