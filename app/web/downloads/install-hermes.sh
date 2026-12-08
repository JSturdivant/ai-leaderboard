#!/bin/sh
# League of Models Chooser: one-line installer for ONE Hermes Agent profile.
#
#   curl -fsSL __MODELFIT_BASE_URL__/install/hermes | sh -s -- --key mf_live_...
#   curl -fsSL __MODELFIT_BASE_URL__/install/hermes | sh -s -- --code mfi_...   (from a chat: a one-time code)
#   curl -fsSL __MODELFIT_BASE_URL__/install/hermes | sh -s -- --key-file FILE  (a key file uploaded to a chat)
#
# Which profile: --profile NAME, else the profile Hermes is running in (HERMES_HOME, e.g. when your agent runs
# this from a gateway chat), else the sticky one (`hermes profile use`), else the default profile (~/.hermes).
# Only that profile gets the plugin, its key and the enable; your other profiles are not touched.
#
# Options:
#   --key KEY            League of Models API key (or set MODELFIT_API_KEY; else you are asked)
#   --code CODE          a one-time install code from the app (Connect Hermes -> From a chat); it becomes a new key
#   --key-file FILE      read the key from a key file downloaded from the app (.txt or .csv), so it never appears
#                        in a command line or a chat message
#   --profile NAME       install into this Hermes profile (`default` is ~/.hermes); it must exist, unless --create
#   --create             with --profile: create the profile directory if missing
#   --hermes-home DIR    install into DIR exactly (overrides the profile logic)
#   --mode NAME          default Chooser mode for this profile (MODELFIT_CHOOSER_DEFAULT_MODE)
#   --base-url URL       League of Models server (default: the server this script came from)
#   --no-auto-update     do not let the plugin update itself (default: it checks once a day)
#   --disable            turn the plugin off in this profile; files and key stay (undo with --enable)
#   --enable             turn an installed plugin back on in this profile
#   --uninstall          disable it and remove its files from this profile
#   --purge              with --uninstall: also remove the MODELFIT_* lines (the key) from the profile's .env
#
# Safe to run again: it replaces the plugin atomically and never duplicates .env lines.
set -eu

BASE_URL="__MODELFIT_BASE_URL__"
PLUGIN="modelfit-chooser"
KEY="${MODELFIT_API_KEY:-}"
CODE=""
KEY_FILE=""
PROFILE=""
CREATE=0
HOME_DIR=""
MODE=""
AUTO=1
ACTION=install
PURGE=0

say() { printf '%s\n' "$*"; }
die() { printf 'install-hermes: error: %s\n' "$*" >&2; exit 1; }
set_action() { [ "$ACTION" = install ] || [ "$ACTION" = "$1" ] || die "choose one of --disable, --enable, --uninstall"; ACTION="$1"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --key) [ $# -ge 2 ] || die "--key needs a value"; KEY="$2"; shift 2 ;;
    --key=*) KEY="${1#--key=}"; shift ;;
    --key-file) [ $# -ge 2 ] || die "--key-file needs a file"; KEY_FILE="$2"; shift 2 ;;
    --key-file=*) KEY_FILE="${1#--key-file=}"; shift ;;
    --code) [ $# -ge 2 ] || die "--code needs a value"; CODE="$2"; shift 2 ;;
    --code=*) CODE="${1#--code=}"; shift ;;
    --profile|-p) [ $# -ge 2 ] || die "--profile needs a name"; PROFILE="$2"; shift 2 ;;
    --profile=*) PROFILE="${1#--profile=}"; shift ;;
    --create) CREATE=1; shift ;;
    --hermes-home) [ $# -ge 2 ] || die "--hermes-home needs a directory"; HOME_DIR="$2"; shift 2 ;;
    --hermes-home=*) HOME_DIR="${1#--hermes-home=}"; shift ;;
    --mode) [ $# -ge 2 ] || die "--mode needs a name"; MODE="$2"; shift 2 ;;
    --mode=*) MODE="${1#--mode=}"; shift ;;
    --base-url) [ $# -ge 2 ] || die "--base-url needs a URL"; BASE_URL="$2"; shift 2 ;;
    --base-url=*) BASE_URL="${1#--base-url=}"; shift ;;
    --no-auto-update) AUTO=0; shift ;;
    --disable) set_action disable; shift ;;
    --enable) set_action enable; shift ;;
    --uninstall) set_action uninstall; shift ;;
    --purge) PURGE=1; shift ;;
    -h|--help) sed -n '2,32p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//' || true; exit 0 ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
done
[ "$PURGE" = 0 ] || [ "$ACTION" = uninstall ] || die "--purge goes with --uninstall"
# a key file from the app (.txt or .csv): the first mf_live_ key in it
if [ -n "$KEY_FILE" ]; then
  [ -f "$KEY_FILE" ] && [ -r "$KEY_FILE" ] || die "cannot read the key file: $KEY_FILE"
  [ -z "$CODE" ] || die "pass --key-file or --code, not both"
  KEY="$(grep -Eo 'mf_live_[A-Za-z0-9_-]{16,}' "$KEY_FILE" | head -n 1 || true)"
  [ -n "$KEY" ] || die "no League of Models API key (mf_live_...) found in $KEY_FILE"
  say "Read the API key ${KEY%"${KEY#????????????}"}... from $KEY_FILE. Delete the file (and the chat upload) once this is done."
fi
[ -z "$CODE" ] || printf '%s' "$CODE" | grep -Eq '^[A-Za-z0-9_-]{8,100}$' || die "that does not look like an install code"

# ── where: one profile, resolved the way Hermes resolves it ──────────────────────────
# The Hermes root: ~/.hermes, or HERMES_HOME when it is a custom root (Docker: /opt/data), or the root above a
# profile directory (<root>/profiles/<name>).
NATIVE="${HOME}/.hermes"
ENV_HOME="${HERMES_HOME:-}"
ENV_HOME="${ENV_HOME%/}"
IN_PROFILE=0
if [ -z "$ENV_HOME" ]; then ROOT="$NATIVE"
elif [ "$(basename "$(dirname "$ENV_HOME")")" = profiles ]; then ROOT="$(dirname "$(dirname "$ENV_HOME")")"; IN_PROFILE=1
else case "$ENV_HOME" in "$NATIVE"|"$NATIVE"/*) ROOT="$NATIVE" ;; *) ROOT="$ENV_HOME" ;; esac
fi

valid_profile() { printf '%s' "$1" | grep -Eq '^[a-z0-9][a-z0-9_-]{0,63}$'; }
PNAME=""        # the profile name, for `hermes -p` (empty with --hermes-home)
WHY=""
if [ -n "$HOME_DIR" ]; then
  HERMES_HOME="${HOME_DIR%/}"; WHY="--hermes-home"
else
  if [ -n "$PROFILE" ]; then
    PNAME="$(printf '%s' "$PROFILE" | tr 'A-Z' 'a-z')"; WHY="--profile"
  elif [ "$IN_PROFILE" = 1 ]; then
    PNAME="$(basename "$ENV_HOME")"; WHY="the profile Hermes is running in (HERMES_HOME)"
  else
    ACTIVE=""
    [ ! -f "$ROOT/active_profile" ] || ACTIVE="$(tr -d ' \t\r\n' < "$ROOT/active_profile" 2>/dev/null || true)"
    if [ -n "$ACTIVE" ] && [ "$ACTIVE" != default ]; then PNAME="$ACTIVE"; WHY="the active profile (hermes profile use $ACTIVE)"
    else PNAME=default; WHY="the default profile"; fi
  fi
  if [ "$PNAME" = default ]; then HERMES_HOME="$ROOT"
  else
    valid_profile "$PNAME" || die "invalid profile name: $PNAME (lowercase letters, digits, - and _)"
    HERMES_HOME="$ROOT/profiles/$PNAME"
  fi
fi
if [ "$PNAME" != "" ] && [ "$PNAME" != default ] && [ ! -d "$HERMES_HOME" ]; then
  if [ "$CREATE" = 1 ] && [ "$ACTION" = install ]; then mkdir -p "$HERMES_HOME"
  else die "profile '$PNAME' not found at $HERMES_HOME (create it with: hermes profile create $PNAME, or add --create)"; fi
fi
if [ ! -d "$HERMES_HOME" ]; then
  [ "$ACTION" = install ] || die "$HERMES_HOME does not exist"
  mkdir -p "$HERMES_HOME"
fi
PLUGINS_DIR="$HERMES_HOME/plugins"
DEST="$PLUGINS_DIR/$PLUGIN"
ENV_FILE="$HERMES_HOME/.env"
CONFIG="$HERMES_HOME/config.yaml"
LABEL="${PNAME:-$HERMES_HOME}"
say "Hermes profile: ${PNAME:-(custom home)} at $HERMES_HOME  [$WHY]"

hermes_cmd() {
  # run `hermes ...` against exactly this profile (never the sticky one)
  if [ -n "$PNAME" ]; then HERMES_HOME="$HERMES_HOME" hermes -p "$PNAME" "$@"; else HERMES_HOME="$HERMES_HOME" hermes "$@"; fi
}

# ── config.yaml fallback (only when `hermes plugins enable/disable` is unavailable) ──
# An `enabled:` key with no items is null to Hermes, which it may refill with every installed plugin; write [] instead.
empty_enabled_to_list() {
  awk 'p { p = 0; if ($0 ~ /^    *- /) { print h } else { print "  enabled: []" } }
       /^  enabled: *$/ { h = $0; p = 1; next } { print } END { if (p) print "  enabled: []" }' "$1"
}

yaml_enable() {
  if [ ! -f "$CONFIG" ]; then
    printf 'plugins:\n  enabled:\n    - %s\n' "$PLUGIN" > "$CONFIG"; say "  created $CONFIG with plugins.enabled"; return 0
  fi
  if grep -q "$PLUGIN" "$CONFIG"; then say "  $CONFIG already mentions $PLUGIN: check it is under plugins.enabled (not plugins.disabled)"; return 0; fi
  if ! grep -q '^plugins:' "$CONFIG"; then
    printf '\nplugins:\n  enabled:\n    - %s\n' "$PLUGIN" >> "$CONFIG"; say "  added plugins.enabled to $CONFIG"; return 0
  fi
  if grep -q '^  enabled: *$' "$CONFIG"; then
    empty_enabled_to_list "$CONFIG" > "$CONFIG.tmp.$$" && cat "$CONFIG.tmp.$$" > "$CONFIG"; rm -f "$CONFIG.tmp.$$"
  fi
  if grep -q '^  enabled: *\[.*\] *$' "$CONFIG"; then
    cp "$CONFIG" "$CONFIG.bak"
    sed -e 's/^  enabled: *\[ *\] *$/  enabled: ['"$PLUGIN"']/' \
        -e '/'"$PLUGIN"'/!s/^\(  enabled: *\[.*[^ ]\) *\] *$/\1, '"$PLUGIN"']/' "$CONFIG.bak" > "$CONFIG"
    say "  added $PLUGIN to plugins.enabled in $CONFIG (backup: $CONFIG.bak)"; return 0
  fi
  say "  $CONFIG already has a plugins block I cannot edit safely. Add this under plugins.enabled yourself:"
  say "      plugins:"
  say "        enabled:"
  say "          - $PLUGIN"
}

yaml_disable() {
  [ -f "$CONFIG" ] || return 0
  grep -q "$PLUGIN" "$CONFIG" || return 0
  cp "$CONFIG" "$CONFIG.bak"
  sed -e '/^ *- *'"$PLUGIN"' *$/d' -e 's/\(\[.*\)'"$PLUGIN"' *, */\1/' -e 's/, *'"$PLUGIN"' *\]/]/' \
      -e 's/\[ *'"$PLUGIN"' *\]/[]/' "$CONFIG.bak" | empty_enabled_to_list - > "$CONFIG"
  if grep -q "$PLUGIN" "$CONFIG"; then say "  could not remove $PLUGIN from $CONFIG automatically: remove it from plugins.enabled"; else say "  removed $PLUGIN from $CONFIG (backup: $CONFIG.bak)"; fi
}

# ── disable / enable / uninstall ─────────────────────────────────────────────────
do_disable() {
  if command -v hermes >/dev/null 2>&1 && hermes_cmd plugins disable "$PLUGIN" >/dev/null 2>&1; then
    say "  disabled via: hermes plugins disable $PLUGIN"
  else
    yaml_disable
  fi
}
do_enable() {
  if command -v hermes >/dev/null 2>&1 && hermes_cmd plugins enable "$PLUGIN" >/dev/null 2>&1; then
    say "  enabled via: hermes plugins enable $PLUGIN"
  else
    command -v hermes >/dev/null 2>&1 || say "  hermes is not on PATH: enabling in $CONFIG instead"
    yaml_enable
  fi
}
RESTART="Restart Hermes for it to take effect (in a gateway chat: /restart)."

case "$ACTION" in
  disable)
    say "Disabling $PLUGIN in profile $LABEL"
    [ -d "$DEST" ] || say "  (it is not installed in this profile)"
    do_disable
    say "Done. The files and key stay; turn it back on with --enable. $RESTART"
    exit 0 ;;
  enable)
    say "Enabling $PLUGIN in profile $LABEL"
    [ -d "$DEST" ] || die "$PLUGIN is not installed in this profile: run the install line (without --enable)"
    do_enable
    say "Done. $RESTART"
    exit 0 ;;
  uninstall)
    say "Uninstalling $PLUGIN from profile $LABEL"
    do_disable
    if [ -d "$DEST" ]; then rm -rf "$DEST"; say "  removed $DEST"; else say "  $DEST was not installed"; fi
    if [ "$PURGE" = 1 ] && [ -f "$ENV_FILE" ]; then
      if grep -q '^\(export \)\{0,1\}MODELFIT_' "$ENV_FILE"; then
        grep -v '^\(export \)\{0,1\}MODELFIT_' "$ENV_FILE" > "$ENV_FILE.tmp.$$" || true
        cat "$ENV_FILE.tmp.$$" > "$ENV_FILE"; rm -f "$ENV_FILE.tmp.$$"
        say "  removed the MODELFIT_* lines from $ENV_FILE (revoke the key in the app too: Settings -> API keys)"
      fi
    else
      say "  (MODELFIT_* lines stay in $ENV_FILE; add --purge to remove them)"
    fi
    say "Done. $RESTART"
    exit 0 ;;
esac

# ── inputs ───────────────────────────────────────────────────────────────────────
case "$BASE_URL" in
  *__MODELFIT_BASE*|"") die "no server URL: pass --base-url https://your-server" ;;
esac
BASE_URL="${BASE_URL%/}"

env_get() { [ -f "$ENV_FILE" ] && sed -n 's/^\(export \)\{0,1\}'"$1"'=//p' "$ENV_FILE" | tail -n 1 | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/" || true; }

[ -z "$CODE" ] || [ -z "$KEY" ] || [ -n "${MODELFIT_API_KEY:-}" ] || die "pass --key or --code, not both"
[ -z "$CODE" ] || KEY=""
if [ -z "$KEY" ] && [ -z "$CODE" ]; then KEY="$(env_get MODELFIT_API_KEY || true)"; fi
if [ -z "$KEY" ] && [ -z "$CODE" ]; then
  if (: </dev/tty) 2>/dev/null; then
    printf 'League of Models API key (mf_live_...): ' >/dev/tty
    read -r KEY </dev/tty || true
  fi
fi
[ -n "$KEY" ] || [ -n "$CODE" ] || die "no API key. Pass --key mf_live_... (create one in the League of Models app), --code from the app, or set MODELFIT_API_KEY"
[ -z "$KEY" ] || case "$KEY" in mf_*|local) ;; *) say "warning: the key does not start with mf_; continuing anyway" ;; esac

if command -v curl >/dev/null 2>&1; then
  fetch() { curl -fsSL --retry 2 --connect-timeout 10 -o "$2" "$1"; }
  # like fetch, but never fails: prints the HTTP status and keeps the response body, so a 404 that carries a JSON
  # {"error": "..."} can be reported instead of a bare "could not fetch".
  fetch_status() { curl -sS --retry 2 --connect-timeout 10 -o "$2" -w '%{http_code}' "$1" 2>/dev/null || true; }
  post_json() { curl -sS --connect-timeout 10 -X POST -H 'Content-Type: application/json' --data "$2" -o "$3" -w '%{http_code}' "$1"; }
elif command -v wget >/dev/null 2>&1; then
  fetch() { wget -q -O "$2" "$1"; }
  fetch_status() {
    wget -q -S -O "$2" "$1" 2>"$2.hdr" || true
    sed -n 's|.*HTTP/[0-9.]*[[:space:]]\{1,\}\([0-9][0-9][0-9]\).*|\1|p' "$2.hdr" 2>/dev/null | tail -n 1
  }
  post_json() { if wget -q --header='Content-Type: application/json' --post-data="$2" -O "$3" "$1"; then printf 200; else printf 400; fi; }
else
  die "need curl or wget"
fi
# json_field NAME FILE -> the string value of "NAME": "..." in FILE (empty when absent); good enough for one-line bodies.
json_field() { [ -f "$2" ] || return 0; tr -d '\n\r' < "$2" | sed -n 's/.*"'"$1"'" *: *"\([^"]*\)".*/\1/p'; }
command -v tar >/dev/null 2>&1 || die "need tar"
if command -v sha256sum >/dev/null 2>&1; then sha() { sha256sum "$1" | cut -d' ' -f1; }
elif command -v shasum >/dev/null 2>&1; then sha() { shasum -a 256 "$1" | cut -d' ' -f1; }
else die "need sha256sum or shasum to verify the download"; fi

TMP="$(mktemp -d "${TMPDIR:-/tmp}/modelfit-install.XXXXXX")"
STAGE=""
cleanup() { rm -rf "$TMP"; [ -z "$STAGE" ] || rm -rf "$STAGE"; }
trap cleanup EXIT INT TERM

# ── manifest ─────────────────────────────────────────────────────────────────────
say "Installing the League of Models Chooser into profile $LABEL"
STATUS="$(fetch_status "$BASE_URL/v1/choose/client" "$TMP/manifest.json" || true)"
[ -n "$STATUS" ] || STATUS=000
if [ "$STATUS" != 200 ]; then
  ERR="$(json_field error "$TMP/manifest.json" || true)"
  case "$ERR" in
    *"not available"*)
      die "the server at $BASE_URL does not ship the Hermes plugin: $ERR
  That is a problem with the server, not with your key or your profile: re-run once the League of Models
  server has been deployed with its integrations/hermes/$PLUGIN source." ;;
  esac
  die "could not fetch the plugin manifest from $BASE_URL/v1/choose/client (HTTP $STATUS)${ERR:+: $ERR}"
fi
if command -v python3 >/dev/null 2>&1; then
  parsed="$(python3 -I -c '
import json, sys
m = json.load(open(sys.argv[1]))
t = m.get("tarball") or {}
print(m.get("version", ""))
print(t.get("url", ""))
print(t.get("sha256", ""))' "$TMP/manifest.json" 2>/dev/null)" || parsed=""
  VERSION="$(printf '%s\n' "$parsed" | sed -n 1p)"; TAR_URL="$(printf '%s\n' "$parsed" | sed -n 2p)"; TAR_SHA="$(printf '%s\n' "$parsed" | sed -n 3p)"
else
  flat="$(tr -d '\n\r' < "$TMP/manifest.json")"
  VERSION="$(printf '%s' "$flat" | sed -n 's/.*"version" *: *"\([^"]*\)".*/\1/p')"
  TAR_URL="$(printf '%s' "$flat" | sed -n 's/.*"tarball" *: *{[^}]*"url" *: *"\([^"]*\)".*/\1/p')"
  TAR_SHA="$(printf '%s' "$flat" | sed -n 's/.*"tarball" *: *{[^}]*"sha256" *: *"\([^"]*\)".*/\1/p')"
fi
[ -n "$TAR_URL" ] && [ -n "$TAR_SHA" ] || die "the manifest has no tarball url/sha256"
case "$TAR_URL" in http://*|https://*) ;; /*) TAR_URL="$BASE_URL$TAR_URL" ;; *) TAR_URL="$BASE_URL/$TAR_URL" ;; esac

# ── download + verify ────────────────────────────────────────────────────────────
fetch "$TAR_URL" "$TMP/plugin.tar.gz" || die "could not download $TAR_URL"
GOT="$(sha "$TMP/plugin.tar.gz")"
WANT="$(printf '%s' "$TAR_SHA" | tr 'A-F' 'a-f')"
[ "$GOT" = "$WANT" ] || die "sha256 mismatch for the download (expected $WANT, got $GOT); nothing was installed"
say "  downloaded v${VERSION:-?} (sha256 verified)"

# ── install code -> API key (only once the download checked out) ──────────────────
if [ -n "$CODE" ]; then
  HOST="$( (uname -n 2>/dev/null || hostname 2>/dev/null || true) | tr -cd 'A-Za-z0-9._-' | cut -c1-40)"
  STATUS="$(post_json "$BASE_URL/v1/choose/install" "{\"code\":\"$CODE\",\"profile\":\"${PNAME:-custom}\",\"host\":\"$HOST\"}" "$TMP/redeem.json" || true)"
  BODY="$(tr -d '\n\r' < "$TMP/redeem.json" 2>/dev/null || true)"
  if [ "$STATUS" != 200 ]; then
    MSG="$(printf '%s' "$BODY" | sed -n 's/.*"error" *: *"\([^"]*\)".*/\1/p')"
    die "could not redeem the install code: ${MSG:-HTTP $STATUS}"
  fi
  KEY="$(printf '%s' "$BODY" | sed -n 's/.*"key" *: *"\([^"]*\)".*/\1/p')"
  [ -n "$KEY" ] || die "the server did not return a key for the install code"
  say "  install code redeemed: created the API key '$(printf '%s' "$BODY" | sed -n 's/.*"name" *: *"\([^"]*\)".*/\1/p')'"
fi

# ── install atomically ───────────────────────────────────────────────────────────
mkdir -p "$PLUGINS_DIR"
STAGE="$(mktemp -d "$PLUGINS_DIR/.modelfit-stage.XXXXXX")"
tar -xzf "$TMP/plugin.tar.gz" -C "$STAGE" || die "could not unpack the download"
ROOT="$STAGE/$PLUGIN"
[ -f "$ROOT/__init__.py" ] && [ -f "$ROOT/plugin.yaml" ] || die "the download does not look like the $PLUGIN plugin"
[ ! -d "$DEST/.cache" ] || mv "$DEST/.cache" "$ROOT/.cache"
OLD=""
if [ -e "$DEST" ]; then OLD="$PLUGINS_DIR/.$PLUGIN.old.$$"; mv "$DEST" "$OLD"; fi
mv "$ROOT" "$DEST"
[ -z "$OLD" ] || rm -rf "$OLD"
say "  installed $DEST"

# ── .env ─────────────────────────────────────────────────────────────────────────
upsert_env() {
  touch "$ENV_FILE"
  grep -v "^\(export \)\{0,1\}$1=" "$ENV_FILE" > "$TMP/env.new" || true
  printf '%s=%s\n' "$1" "$2" >> "$TMP/env.new"
  cat "$TMP/env.new" > "$ENV_FILE"
}
touch "$ENV_FILE"; chmod 600 "$ENV_FILE"
upsert_env MODELFIT_API_KEY "$KEY"
upsert_env MODELFIT_BASE_URL "$BASE_URL"
[ -z "$MODE" ] || upsert_env MODELFIT_CHOOSER_DEFAULT_MODE "$MODE"
upsert_env MODELFIT_CHOOSER_AUTO_UPDATE "$AUTO"
chmod 600 "$ENV_FILE"
say "  wrote MODELFIT_API_KEY, MODELFIT_BASE_URL, MODELFIT_CHOOSER_AUTO_UPDATE=$AUTO${MODE:+, MODELFIT_CHOOSER_DEFAULT_MODE=$MODE} to $ENV_FILE"

# ── enable ───────────────────────────────────────────────────────────────────────
do_enable

say ""
say "Done: installed in profile $LABEL only. Restart Hermes (in a gateway chat: /restart), then try:  /chooser modes   and   /chooser explain"
say "Turn it off later: /chooser disable (or re-run with --disable). Remove it: /chooser uninstall (or --uninstall)."
[ "$AUTO" = 1 ] && say "The plugin checks for updates once a day (re-run with --no-auto-update to turn that off)." || say "Auto-update is off."
exit 0
