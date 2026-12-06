#!/usr/bin/env bash
# Deploy kidshelf to a Docker host over SSH.
#   scripts/deploy.sh my-docker-host [remote-dir]
# The container uses this computer's time zone (override with KIDSHELF_TZ).
# Copies the code and config.toml (mode 600) with tar/cat over SSH. Copies .state only the first time:
# after that the server's state is the live one and is never overwritten.
set -euo pipefail

host="${1:?usage: scripts/deploy.sh <ssh-host> [remote-dir]}"
dir="${2:-kidshelf}"
here="$(cd "$(dirname "$0")/.." && pwd)"
tz="${KIDSHELF_TZ:-$(readlink /etc/localtime 2>/dev/null | sed 's#.*/zoneinfo/##')}"
tz="${tz:-UTC}"
cd "$here"

[ -f config.toml ] || { echo "config.toml missing" >&2; exit 1; }

echo "== checking $host"
ssh "$host" "docker version >/dev/null && mkdir -p '$dir/.state' && chmod 700 '$dir/.state'"
remote_state=$(ssh "$host" "test -s '$dir/.state/kidshelf.json' && echo yes || echo no")

echo "== copying code"
# Replace everything in the remote dir except config.toml and .state (needs only tar on the host).
COPYFILE_DISABLE=1 tar --no-xattrs -czf - \
  --exclude .venv --exclude .git --exclude downloads --exclude tests \
  --exclude __pycache__ --exclude .pytest_cache --exclude .ruff_cache \
  --exclude ./.state --exclude ./config.toml . |
  ssh "$host" "cd '$dir' && find . -mindepth 1 -maxdepth 1 ! -name .state ! -name config.toml \
    -exec rm -rf {} + && tar -xzf -"

echo "== copying config.toml"
ssh "$host" "umask 077 && cat > '$dir/config.toml'" < config.toml

if [ "$remote_state" = no ] && [ -s .state/kidshelf.json ]; then
  echo "== first deploy: copying local state (which loans are his)"
  ssh "$host" "umask 077 && cat > '$dir/.state/kidshelf.json'" < .state/kidshelf.json
fi

echo "== building and (re)starting"
# Runs as your user on the host, so the state file stays yours. Port 8765, LAN only.
ssh "$host" "cd '$dir' && docker build -q -t kidshelf . && \
  (docker rm -f kidshelf >/dev/null 2>&1 || true) && \
  docker run -d --name kidshelf --restart unless-stopped \
    --user \$(id -u):\$(id -g) -p 8765:8765 -e TZ='$tz' \
    -v \$PWD/config.toml:/app/config.toml:ro -v \$PWD/.state:/app/.state \
    kidshelf >/dev/null && sleep 3 && docker ps --filter name=kidshelf && \
  curl -fsS http://127.0.0.1:8765/healthz && echo"
