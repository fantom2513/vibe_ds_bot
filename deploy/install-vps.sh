#!/bin/bash
# Run as root from a trusted release directory, never from the runner workspace.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
[[ $EUID -eq 0 ]]
for tool in sudo visudo python3 docker systemctl; do command -v "$tool" >/dev/null; done
docker compose version
/usr/bin/python3 -I -c 'from cryptography.fernet import Fernet'
id github-runner
if id -nG github-runner | grep -qwE 'docker|sudo'; then
    echo 'Review excessive runner privileges before installing.' >&2
    exit 1
fi
test -f /home/github-runner/actions-runner/.runner
visudo -cf deploy/vibe.sudoers
for path in /opt/vibe /etc/sudoers.d/vibe-deploy /etc/systemd/system/vibe-runner.service; do
    if [[ -e "$path" || -L "$path" ]]; then echo "Refusing to overwrite $path" >&2; exit 1; fi
done
mkdir -m 0711 /opt/vibe
install -d -m 0700 /opt/vibe/scripts
install -m 0600 scripts/{__init__,music_vps,vps_verify,vps_config,vps_rollout}.py /opt/vibe/scripts/
install -m 0600 compose.vps.yaml /opt/vibe/
install -m 0755 deploy/vibe-deploy /opt/vibe/deploy-run
install -D -m 0644 deploy/lavalink/application.yml /opt/vibe/deploy/lavalink/application.yml
install -d -m 0755 -o 10001 -g 10001 /opt/vibe/sounds
install -m 0644 deploy/vibe-runner.service /etc/systemd/system/vibe-runner.service
install -m 0440 deploy/vibe.sudoers /etc/sudoers.d/vibe-deploy
systemctl daemon-reload
sudo -l -U github-runner
echo 'Installed. Provision /opt/vibe/deploy.key and GitHub VIBE_CONFIG_KEY before enabling the runner.'
