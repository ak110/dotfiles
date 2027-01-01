#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
read -r url sha256 < <(
    uv run --no-project --python 3.15 python - "$root/.chezmoi-source/dot_config/mise/mise.lock" <<'PY'
import sys
import tomllib

with open(sys.argv[1], "rb") as stream:
    asset = tomllib.load(stream)["tools"]["glab"][0]["platforms.linux-x64"]
print(asset["url"], asset["checksum"].removeprefix("sha256:"))
PY
)
work=$(mktemp -d "${RUNNER_TEMP:?}/glab.XXXXXXXX")
curl --disable -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 10 --max-time 20 \
    --retry 2 --retry-all-errors --output "$work/glab.tar.gz" "$url"
printf '%s  %s\n' "$sha256" "$work/glab.tar.gz" | sha256sum --check --quiet
tar -xzf "$work/glab.tar.gz" -C "$work" bin/glab
printf '%s\n' "$work/bin" >>"${GITHUB_PATH:?}"
"$work/bin/glab" --version
