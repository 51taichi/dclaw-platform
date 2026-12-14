#!/usr/bin/env bash
set -euo pipefail

SITE=${DCLAW_SITE_CONFIG:-/etc/nginx/sites-enabled/dclaw}
BACKUP_DIR=${DCLAW_SWITCH_BACKUP_DIR:-/opt/dclaw-next/switch-backups}
LOCK=${DCLAW_SWITCH_LOCK:-/run/dclaw-site-switch.lock}

usage() {
  echo "usage: $0 status|old|new" >&2
  exit 2
}

test "$#" -eq 1 || usage
case "$1" in
  status) ;;
  old) target_port=18088 ;;
  new) target_port=19088 ;;
  *) usage ;;
esac

current_port() {
  python3 - "$SITE" <<'PY'
import pathlib
import re
import sys

source = pathlib.Path(sys.argv[1]).read_text()
blocks = re.findall(r"(?ms)^\s*location\s+/\s*\{\s*\n(.*?)^\s*\}", source)
if len(blocks) != 1:
    raise SystemExit("expected exactly one main location block")
ports = re.findall(r"proxy_pass\s+http://127\.0\.0\.1:(18088|19088)\s*;", blocks[0])
if len(ports) != 1:
    raise SystemExit("expected exactly one old/new upstream in main location")
print(ports[0])
PY
}

test -f "$SITE"
active_port=$(current_port)
if test "$1" = status; then
  case "$active_port" in
    18088) echo "active=old port=18088" ;;
    19088) echo "active=new port=19088" ;;
  esac
  exit 0
fi

test "$(id -u)" -eq 0 || { echo "root required" >&2; exit 1; }
exec 9>"$LOCK"
flock -n 9 || { echo "site switch already running" >&2; exit 1; }
active_port=$(current_port)
if test "$active_port" = "$target_port"; then
  echo "already active: port=$target_port"
  exit 0
fi

curl --fail --silent --show-error --max-time 10 "http://127.0.0.1:$target_port/" >/dev/null
curl --fail --silent --show-error --max-time 10 "http://127.0.0.1:$target_port/api/version" >/dev/null
if test "$target_port" = 19088; then
  public_url=$(docker exec dclaw-next-server printenv QWENPAW_PUBLIC_BASE_URL)
  channels=$(docker exec dclaw-next-server printenv QWENPAW_ENABLED_CHANNELS)
  test "$public_url" = https://dclaw.deepmega.cn || {
    echo "new stack public URL is not configured for the formal domain" >&2
    exit 1
  }
  test "$channels" != console || {
    echo "new stack is still restricted to the console channel" >&2
    exit 1
  }
  health=$(curl --silent --show-error --max-time 10 \
    http://127.0.0.1:19088/api/health/ready)
  python3 - "$health" <<'PY'
import json
import sys

health = json.loads(sys.argv[1])
if health.get("status") not in ("ready", "degraded"):
    raise SystemExit("new stack health status is not ready or gateway-degraded")
for kind in ("agents", "plugins"):
    if health[f"{kind}_ready"] != health[f"{kind}_expected"]:
        raise SystemExit(f"new stack {kind} are not ready")
if not health.get("knowledge_worker_ready"):
    raise SystemExit("new stack knowledge worker is not ready")
for kind in ("control_commands_failed", "startup_hooks_failed"):
    if health[kind] != 0:
        raise SystemExit(f"new stack reports {kind}")
if health["status"] == "degraded" and not (
    health["local_gateways_ready"] < health["local_gateways_expected"]
):
    raise SystemExit("new stack degraded for an unrecognized reason")
PY
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
backup=$(mktemp "$BACKUP_DIR/dclaw.$active_port.XXXXXX")
cp -p "$SITE" "$backup"
candidate=$(mktemp "${SITE}.next.XXXXXX")
installed=0
restore() {
  code=$?
  trap - EXIT
  if test "$code" -ne 0 && test "$installed" -eq 1; then
    cp -p "$backup" "$SITE"
    nginx -t && nginx -s reload || true
  fi
  rm -f "$candidate"
  exit "$code"
}
trap restore EXIT

python3 - "$SITE" "$candidate" "$target_port" <<'PY'
import pathlib
import re
import shutil
import sys

site, candidate, target = map(pathlib.Path, sys.argv[1:])
source = site.read_text()
pattern = re.compile(r"(?ms)(^\s*location\s+/\s*\{\s*\n)(.*?)(^\s*\})")
matches = list(pattern.finditer(source))
if len(matches) != 1:
    raise SystemExit("expected exactly one main location block")
block = matches[0].group(2)
changed, count = re.subn(
    r"(proxy_pass\s+http://127\.0\.0\.1:)(18088|19088)(\s*;)",
    lambda match: f"{match.group(1)}{target}{match.group(3)}",
    block,
)
if count != 1:
    raise SystemExit("expected exactly one old/new upstream in main location")
candidate.write_text(source[:matches[0].start(2)] + changed + source[matches[0].end(2):])
shutil.copymode(site, candidate)
PY

mv -f "$candidate" "$SITE"
installed=1
nginx -t
nginx -s reload
curl --fail --silent --show-error --max-time 10 \
  --resolve dclaw.deepmega.cn:443:127.0.0.1 \
  https://dclaw.deepmega.cn/ >/dev/null
echo "active=$1 port=$target_port backup=$backup"
