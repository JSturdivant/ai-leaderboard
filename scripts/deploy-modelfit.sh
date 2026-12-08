#!/bin/sh
# Deploy the League of Models server (app/) AND the Hermes plugin source to the EC2 host, in one pass.
#
#   scripts/deploy-modelfit.sh --key ~/.ssh/helio-dev-key.pem [--host ec2-user@3.210.251.208] [--ref origin/main]
#
# Why both trees: `git archive <ref>:app` ships only the app subtree, so the plugin source
# (integrations/hermes/modelfit-chooser) never reaches the box on its own and /v1/choose/client,
# /downloads/modelfit-chooser.tar.gz and the one-line installer all answer 404. This script deploys the
# app, then the plugin, then points MODELFIT_PLUGIN_DIR at it, restarts and verifies.
#
# State (`/var/lib/modelfit`) is never touched. The previous trees are kept as *.prev for a rollback.
set -eu

HOST="ec2-user@3.210.251.208"
KEY=""
REF="origin/main"
APP="/var/www/modelfit"
PLUGROOT="/var/www/modelfit-plugin"
PLUGIN="modelfit-chooser"
BASE_URL="https://modelfit.3-210-251-208.sslip.io"

say() { printf '%s\n' "$*"; }
die() { printf 'deploy-modelfit: error: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --host) [ $# -ge 2 ] || die "--host needs a value"; HOST="$2"; shift 2 ;;
    --key) [ $# -ge 2 ] || die "--key needs a file"; KEY="$2"; shift 2 ;;
    --ref) [ $# -ge 2 ] || die "--ref needs a ref"; REF="$2"; shift 2 ;;
    --base-url) [ $# -ge 2 ] || die "--base-url needs a URL"; BASE_URL="$2"; shift 2 ;;
    -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option $1" ;;
  esac
done
[ -n "$KEY" ] || die "pass --key FILE (the ssh key for $HOST)"
[ -f "$KEY" ] || die "key file not found: $KEY"

SSH="ssh -o ConnectTimeout=15 -o BatchMode=yes -o StrictHostKeyChecking=accept-new -i $KEY $HOST"
SCP="scp -q -o ConnectTimeout=15 -o BatchMode=yes -o StrictHostKeyChecking=accept-new -i $KEY"

cd "$(git rev-parse --show-toplevel)" || die "run this inside the ai-leaderboard clone"
git fetch -q origin || die "git fetch failed"
SHA="$(git rev-parse --short "$REF")" || die "no such ref: $REF"
say "Deploying $REF ($SHA) to $HOST"

TMP="${TMPDIR:-/tmp}/modelfit-deploy.$$"
mkdir -p "$TMP"
STAGE_APP="$TMP/app-$SHA.tar.gz"
STAGE_PLUGIN="$TMP/$PLUGIN-$SHA.tar.gz"
cleanup() { rm -rf "$TMP"; }
trap cleanup EXIT INT TERM

git archive --format=tar "$REF":app | gzip -1 > "$STAGE_APP" || die "could not archive $REF:app"
git archive --format=tar "$REF":integrations/hermes/"$PLUGIN" | gzip -1 > "$STAGE_PLUGIN" \
  || die "could not archive $REF:integrations/hermes/$PLUGIN"
say "  app:    $(wc -c < "$STAGE_APP" | tr -d ' ') bytes"
say "  plugin: $(wc -c < "$STAGE_PLUGIN" | tr -d ' ') bytes"

$SCP "$STAGE_APP" "$STAGE_PLUGIN" "$HOST:/tmp/" || die "scp failed"

rsh() { $SSH "$1" || die "remote step failed: $2"; }

# ── 1. stage the app ────────────────────────────────────────────────────────────
say "Staging the app tree"
rsh "rm -rf /tmp/mfstage && mkdir -p /tmp/mfstage && tar -xzf /tmp/$(basename "$STAGE_APP") -C /tmp/mfstage && \
     test -f /tmp/mfstage/server.py && sudo chown -R root:root /tmp/mfstage" "stage app"

# ── 2. swap it in (previous trees are kept) ─────────────────────────────────────
say "Swapping $APP"
rsh "set -e; \
     if [ -d $APP.prev2 ]; then sudo rm -rf $APP.prev3; sudo mv $APP.prev2 $APP.prev3; fi; \
     if [ -d $APP.prev ]; then sudo mv $APP.prev $APP.prev2; fi; \
     sudo mv $APP $APP.prev; \
     sudo mv /tmp/mfstage $APP; \
     sudo chown -R root:root $APP" "swap app"

# ── 3. the plugin source (the piece a plain app deploy drops) ───────────────────
say "Installing the plugin source to $PLUGROOT/$PLUGIN"
rsh "set -e; \
     sudo mkdir -p $PLUGROOT; \
     sudo rm -rf $PLUGROOT/$PLUGIN.new; sudo mkdir -p $PLUGROOT/$PLUGIN.new; \
     sudo tar -xzf /tmp/$(basename "$STAGE_PLUGIN") -C $PLUGROOT/$PLUGIN.new; \
     test -f $PLUGROOT/$PLUGIN.new/__init__.py && test -f $PLUGROOT/$PLUGIN.new/plugin.yaml; \
     sudo rm -rf $PLUGROOT/$PLUGIN.prev; \
     if [ -d $PLUGROOT/$PLUGIN ]; then sudo mv $PLUGROOT/$PLUGIN $PLUGROOT/$PLUGIN.prev; fi; \
     sudo mv $PLUGROOT/$PLUGIN.new $PLUGROOT/$PLUGIN; \
     sudo chown -R root:root $PLUGROOT; \
     if ! sudo grep -q '^MODELFIT_PLUGIN_DIR=' /etc/modelfit.env 2>/dev/null; then \
       echo 'MODELFIT_PLUGIN_DIR=$PLUGROOT/$PLUGIN' | sudo tee -a /etc/modelfit.env >/dev/null; \
     fi" "install plugin"

# ── 4. restart + verify ────────────────────────────────────────────────────────
say "Restarting modelfit.service"
rsh "sudo systemctl restart modelfit.service" "restart"
sleep 5
[ "$($SSH 'systemctl is-active modelfit.service' || true)" = "active" ] || die "modelfit.service is not active"

say "Waiting for /healthz"
i=0
while [ "$i" -lt 40 ]; do
  if curl -fsS -m 5 "$BASE_URL/healthz" 2>/dev/null | grep -q '"ok": *true'; then break; fi
  i=$((i + 1)); sleep 2
done
[ "$i" -lt 40 ] || die "no healthy /healthz after 80s; roll back with: mv $APP.prev $APP"
say "  /healthz ok"

curl -fsS -m 10 "$BASE_URL/v1/choose/client" > "$TMP/manifest.json" \
  || die "the plugin manifest is still 404: the server cannot see $PLUGROOT/$PLUGIN"
VER="$(tr -d '\n' < "$TMP/manifest.json" | sed -n 's/.*"version" *: *"\([^"]*\)".*/\1/p')"
TARSHA="$(tr -d '\n' < "$TMP/manifest.json" | sed -n 's/.*"tarball"[^}]*"sha256" *: *"\([^"]*\)".*/\1/p')"
GOT="$(curl -fsS -m 30 "$BASE_URL/downloads/$PLUGIN.tar.gz" | { sha256sum 2>/dev/null || shasum -a 256; } | cut -d' ' -f1)"
[ "$GOT" = "$TARSHA" ] || die "the served tarball does not match the manifest (expected $TARSHA, got $GOT)"

say ""
say "Deployed $REF ($SHA): app at $APP, plugin v$VER at $PLUGROOT/$PLUGIN (tarball sha256 verified)"
say "Rollback: mv $APP.prev $APP && sudo systemctl restart modelfit.service"
