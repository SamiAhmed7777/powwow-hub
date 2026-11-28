#!/usr/bin/env bash
# install.sh — install Powwow Hub on a plain Linux server.
#
# Nothing special is needed: systemd, the usual Linux tools (coreutils, shadow-utils for
# useradd, and curl for the health check). No deployment tool, no DNS API, no fleet anything.
# The script creates the unprivileged user, lays the app down under a release
# directory, writes the systemd unit from deploy/powwow-hub.service.template, starts the
# service, and prints the one-time setup key and the URL to open.
#
# Usage:
#   deploy/install.sh                 install, using deploy/config.env for the defaults
#   deploy/install.sh --dry-run       print the plan and change nothing. The guards come
#                                    first: a dry run against a prefix or a unit that
#                                    already exists refuses, exactly like a real run
#   deploy/install.sh --port 9000     override one value for this run
#   deploy/install.sh --domain my-powwow.example --data-dir /srv/powwow-data
#
# The environment wins over deploy/config.env, and the flags win over both. A value that is
# missing from all three stops the run before anything is written.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
CONFIG="$SCRIPT_DIR/config.env"
TEMPLATE="$SCRIPT_DIR/powwow-hub.service.template"

DRY_RUN=0
die() { echo "FATAL: $*" >&2; exit 1; }
say() { echo "+ $*"; }

usage() {
  # the header comment, up to the first line that is not one
  awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "${BASH_SOURCE[0]}"
  exit 0
}

# The flags are collected first and applied last, so they win over everything.
OVERRIDE_PORT=""; OVERRIDE_DOMAIN=""; OVERRIDE_DATA_DIR=""; OVERRIDE_INSTALL_DIR=""; OVERRIDE_UNIT_PATH=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --port) OVERRIDE_PORT="${2:?--port needs a value}"; shift 2 ;;
    --domain) OVERRIDE_DOMAIN="${2:?--domain needs a value}"; shift 2 ;;
    --data-dir) OVERRIDE_DATA_DIR="${2:?--data-dir needs a value}"; shift 2 ;;
    --prefix) OVERRIDE_INSTALL_DIR="${2:?--prefix needs a value}"; shift 2 ;;
    --unit-dir) OVERRIDE_UNIT_PATH="${2:?--unit-dir needs a value}"; shift 2 ;;
    --help|-h) usage ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
done

# The defaults live in config.env. The order is: a flag, then the environment, then the file.
# Sourcing the file would let it overwrite the environment, so its values are read in a
# subshell and only applied where the environment did not already have an answer.
[ -f "$CONFIG" ] || die "missing $CONFIG"
ENV_BEFORE="$(env | grep '^POWWOW_' || true)"
while IFS='=' read -r name value; do
  case "$name" in POWWOW_*) ;; *) continue ;; esac
  if ! printf '%s\n' "$ENV_BEFORE" | grep -q "^$name="; then
    printf -v "$name" '%s' "$value"
  fi
done < <(set -a; . "$CONFIG"; set +a; env | grep '^POWWOW_' || true)

[ -n "$OVERRIDE_PORT" ] && POWWOW_PORT="$OVERRIDE_PORT"
[ -n "$OVERRIDE_DOMAIN" ] && POWWOW_DOMAIN="$OVERRIDE_DOMAIN"
[ -n "$OVERRIDE_DATA_DIR" ] && POWWOW_DATA_DIR="$OVERRIDE_DATA_DIR"
[ -n "$OVERRIDE_INSTALL_DIR" ] && POWWOW_INSTALL_DIR="$OVERRIDE_INSTALL_DIR"
[ -n "$OVERRIDE_UNIT_PATH" ] && POWWOW_UNIT_PATH="$OVERRIDE_UNIT_PATH"
true

for name in POWWOW_DOMAIN POWWOW_APP_NAME POWWOW_BIND POWWOW_PORT POWWOW_INSTALL_DIR \
            POWWOW_DATA_DIR POWWOW_SERVICE_USER POWWOW_SERVICE_GROUP POWWOW_SERVICE_NAME \
            POWWOW_UNIT_PATH POWWOW_ENV_FILE POWWOW_PROXY; do
  eval "value=\${$name:-}"
  [ -n "$value" ] || die "$name is not set (check $CONFIG)"
done

# --- the guards: an installation that already exists is never overwritten ---
UNIT_PATH="$POWWOW_UNIT_PATH/${POWWOW_SERVICE_NAME}.service"
if [ -e "$UNIT_PATH" ] || [ -d "$POWWOW_INSTALL_DIR" ]; then
  die "an installation already exists here (unit: $UNIT_PATH, prefix: $POWWOW_INSTALL_DIR).
    This script installs a NEW instance; it never touches a running one. Use your own
    deployment tooling for an existing installation."
fi
if [ "$DRY_RUN" -eq 0 ] && [ "$(id -u)" -ne 0 ]; then
  die "this install needs root (it writes to $POWWOW_INSTALL_DIR, $UNIT_PATH and the data directory).
    Re-run with sudo, or use --dry-run to see the plan."
fi

RELEASE="$POWWOW_INSTALL_DIR/releases/$(date -u +%s)"
UNIT_RENDERED="$(mktemp)"

# The tools this install needs. Checked before the first write, so a missing one is a clear
# refusal rather than a half-finished install.
REQUIRED_BINARIES="install useradd id systemctl curl sed date mktemp seq cat cp ln rm env grep"
MISSING=""
for bin in $REQUIRED_BINARIES; do
  command -v "$bin" >/dev/null 2>&1 || MISSING="$MISSING $bin"
done

render_unit() {
  sed -e "s|@APP_NAME@|$POWWOW_APP_NAME|g" \
      -e "s|@SERVICE_USER@|$POWWOW_SERVICE_USER|g" \
      -e "s|@SERVICE_GROUP@|$POWWOW_SERVICE_GROUP|g" \
      -e "s|@INSTALL_DIR@|$POWWOW_INSTALL_DIR|g" \
      -e "s|@ENV_FILE@|$POWWOW_ENV_FILE|g" \
      -e "s|@BIND@|$POWWOW_BIND|g" \
      -e "s|@PORT@|$POWWOW_PORT|g" \
      -e "s|@DATA_DIR@|$POWWOW_DATA_DIR|g" \
      "$TEMPLATE" > "$UNIT_RENDERED"
}

cat <<PLAN
== the plan ==
  app name       : $POWWOW_APP_NAME
  domain         : $POWWOW_DOMAIN
  install prefix : $POWWOW_INSTALL_DIR
  release        : $RELEASE
  data directory : $POWWOW_DATA_DIR
  service        : ${POWWOW_SERVICE_NAME}.service ($POWWOW_SERVICE_USER)
  listens on     : $POWWOW_BIND:$POWWOW_PORT
  unit           : $UNIT_PATH
  proxy example  : $POWWOW_PROXY (see the README)
  needs          : systemctl, coreutils, shadow-utils (useradd), curl
  env file       : $POWWOW_ENV_FILE (left in place if it already exists)
PLAN

if [ "$DRY_RUN" -eq 1 ]; then
  if [ -n "$MISSING" ]; then
    echo "MISSING TOOLS: these would stop a real install:$MISSING"
  else
    echo "tools         : all present"
  fi
  render_unit
  echo "== the unit that would be written =="
  cat "$UNIT_RENDERED"
  rm -f "$UNIT_RENDERED"
  echo "== dry run: nothing was changed =="
  exit 0
fi

if [ -n "$MISSING" ]; then
  die "these tools are needed and are not on this machine:$MISSING
    Install them and run this again. Nothing was changed."
fi

# --- the user and the data directory ---
if ! id -u "$POWWOW_SERVICE_USER" >/dev/null 2>&1; then
  say "useradd --system --user-group --home-dir $POWWOW_DATA_DIR --shell /usr/sbin/nologin $POWWOW_SERVICE_USER"
  useradd --system --user-group --home-dir "$POWWOW_DATA_DIR" --shell /usr/sbin/nologin "$POWWOW_SERVICE_USER"
fi
say "install -d -o $POWWOW_SERVICE_USER -g $POWWOW_SERVICE_GROUP -m 0750 $POWWOW_DATA_DIR"
install -d -o "$POWWOW_SERVICE_USER" -g "$POWWOW_SERVICE_GROUP" -m 0750 "$POWWOW_DATA_DIR"

# --- the app tree ---
say "install -d $RELEASE/app"
install -d "$RELEASE/app"
say "cp -a powwow serve.py $RELEASE/app/"
cp -a "$REPO_DIR/powwow" "$RELEASE/app/powwow"
cp -a "$REPO_DIR/serve.py" "$RELEASE/app/serve.py"
say "ln -sfn $RELEASE $POWWOW_INSTALL_DIR/current"
ln -sfn "$RELEASE" "$POWWOW_INSTALL_DIR/current"

# --- the unit ---
render_unit
if grep -q '@[A-Z_]*@' "$UNIT_RENDERED"; then
  die "the rendered unit still holds a placeholder; the template and config.env disagree"
fi
say "install -m 0644 $UNIT_RENDERED $UNIT_PATH"
install -m 0644 "$UNIT_RENDERED" "$UNIT_PATH"
rm -f "$UNIT_RENDERED"
say "systemctl daemon-reload"
systemctl daemon-reload
say "systemctl enable --now ${POWWOW_SERVICE_NAME}.service"
systemctl enable --now "${POWWOW_SERVICE_NAME}.service"

# --- wait for it to answer, then hand over the key ---
READY=0
for _ in $(seq 1 30); do
  if curl -fsS --max-time 2 "http://$POWWOW_BIND:$POWWOW_PORT/api/health" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 1
done
[ "$READY" -eq 1 ] || die "the service did not answer on $POWWOW_BIND:$POWWOW_PORT (systemctl status ${POWWOW_SERVICE_NAME}.service)"

cat <<DONE

== installed ==
  service : ${POWWOW_SERVICE_NAME}.service (active)
  release : $RELEASE
  data    : $POWWOW_DATA_DIR   <- back this up
  health  : http://$POWWOW_BIND:$POWWOW_PORT/api/health

The service listens on the loopback only. Put a reverse proxy in front of it (the README has
Caddy and nginx examples) and point $POWWOW_DOMAIN at this server.

The first visit to the site claims the instance. The one-time setup key is printed by:
  $RELEASE/app/serve.py --data-dir $POWWOW_DATA_DIR --print-setup-key
    (run it as the service user: sudo -u $POWWOW_SERVICE_USER)

It is needed once, by the person setting the event up, and it is not a password for the site.
DONE
