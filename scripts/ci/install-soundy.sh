#!/usr/bin/env bash
# Run as root on the existing Vibe 4.2.2 installation, with no active music.
set -euo pipefail
umask 077
cd /opt/vibe
[[ $(id -u) == 0 ]] || { echo 'Run as root'; exit 1; }
exec 9>>deploy.lock
flock -n 9 || { echo 'Deployment in progress. Try again later.'; exit 1; }
export BOT_DIGEST
BOT_DIGEST=$(cat current.digest)
[[ $BOT_DIGEST =~ ^[0-9a-f]{64}$ ]]
compose=compose.vps.yaml
config=deploy/lavalink/application.yml
dc() { docker compose --env-file .env -f "$compose" "$@"; }
dc config --quiet
dc exec -T bot-api python -c 'import os; assert os.environ["LAVALINK_PASSWORD"]'
[[ $(dc ps --status running -q lavalink) ]] || { echo 'Lavalink is not running'; exit 1; }
backup=$(mktemp -d /opt/vibe/soundy-backup.XXXXXXXX)
echo "Backup: $backup"
cp -p "$compose" "$backup/compose.vps.yaml"
cp -p "$config" "$backup/application.yml"
plugins=$(mktemp -d /opt/vibe/deploy/lavalink/soundy.XXXXXXXX)
jar="$plugins/soundy-plugin-2.0.0.jar"
curl -fsSL --retry 2 --max-time 60 --proto '=https' --proto-redir '=https' -o "$jar" \
  https://github.com/lpaiu-cs/soundy-plugin/releases/download/v2.0.0/soundy-plugin-2.0.0.jar
echo "a727e0e805ea039a93332d018362423b8a425de9cd18911bc2fca57c9fac326d  $jar" | sha256sum -c -
chmod 444 "$jar"
# Lavalink downloads the existing YouTube plugin here as uid 322.
chown 322:322 "$plugins"
chmod 755 "$plugins"
python3 - "$backup" "$plugins" <<'PY'
import sys
from pathlib import Path
base, plugins = map(Path, sys.argv[1:])
s = (base / "compose.vps.yaml").read_text()
a, section = s.split("\n  lavalink:\n")
block, b = section.split("\n  bot-api:\n")
if ("    image: ghcr.io/lavalink-devs/lavalink:4.2.2\n" not in block or
        block.count("    volumes:\n") != 1 or "/opt/Lavalink/plugins" in block):
    sys.exit("Unexpected Lavalink image or plugin mount")
block = block.replace("    volumes:\n", f"    volumes:\n      - {plugins}:/opt/Lavalink/plugins\n")
(base / "compose.new").write_text(a + "\n  lavalink:\n" + block + "\n  bot-api:\n" + b)
c = (base / "application.yml").read_text()
if c.count("\n      soundcloud: true\n") != 1 or c.count("\nplugins:\n") != 1 or "soundy:" in c:
    sys.exit("Unexpected source configuration")
c = c.replace("\n      soundcloud: true\n", "\n      soundcloud: false\n")
c = c.replace("\nplugins:\n", "\nplugins:\n  soundy:\n    enabled: true\n")
(base / "application.new").write_text(c)
PY
docker compose --project-directory /opt/vibe --env-file .env -f "$backup/compose.new" config --quiet
cmp "$compose" "$backup/compose.vps.yaml"
cmp "$config" "$backup/application.yml"
restart_node() { dc up -d --no-deps --force-recreate --pull never lavalink; }
rollback() {
  trap - EXIT INT TERM HUP
  echo "Restoring original configuration from $backup" >&2
  restored=1
  cp -p "$backup/compose.vps.yaml" "$compose" || restored=0
  cp -p "$backup/application.yml" "$config" || restored=0
  if (( restored )); then
    restart_node || echo 'Check Lavalink manually' >&2
  else
    echo "Manual recovery required from $backup" >&2
  fi
  exit 1
}
trap rollback EXIT
trap 'exit 1' INT TERM HUP
install -m 600 "$backup/compose.new" "$compose"
install -m 644 "$backup/application.new" "$config"
restart_node
dc exec -T bot-api python - <<'PY'
import json, os, time, urllib.parse, urllib.request
def get(path):
    req = urllib.request.Request("http://lavalink:2333/v4/" + path,
                                 headers={"Authorization": os.environ["LAVALINK_PASSWORD"]})
    with urllib.request.urlopen(req, timeout=15) as response:
        return json.load(response)
for attempt in range(45):
    try:
        info = get("info")
        break
    except OSError:
        time.sleep(2)
else:
    raise SystemExit("Lavalink not ready")
plugins = {p["name"]: p["version"] for p in info["plugins"]}
if plugins.get("soundy") != "2.0.0" or plugins.get("youtube-plugin") != "2.0.0-rc.1":
    raise SystemExit("Missing or unexpected plugin")
if info["sourceManagers"].count("soundcloud") != 1 or "youtube" not in info["sourceManagers"]:
    raise SystemExit("Source manager mismatch")
print("Plugins OK", plugins)
url = "https://soundcloud.com/nasa/apollo-11-thats-one-small-step-for-a-man"
data = get("loadtracks?" + urllib.parse.urlencode({"identifier": url}))
if data.get("loadType") != "track" or data["data"]["info"]["uri"] != url or data["data"]["info"]["sourceName"] != "soundcloud":
    raise SystemExit("SoundCloud metadata lookup failed")
print("SoundCloud direct link OK")
PY
trap - EXIT INT TERM HUP
echo "SOUNDY_READY. Backup: $backup"
