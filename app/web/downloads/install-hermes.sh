#!/bin/sh
# League of Models Chooser: one-line installer for a Hermes Agent profile.
#
#   curl -fsSL __MODELFIT_BASE_URL__/install/hermes | sh -s -- --key mf_live_...
#
# Options:
#   --key KEY            League of Models API key (or set MODELFIT_API_KEY; else you are asked)
#   --profile NAME       install into ~/.hermes/profiles/NAME (must exist, unless --create)
#   --create             with --profile: create the profile directory if missing
#   --hermes-home DIR    install into DIR (default: $HERMES_HOME or ~/.hermes)
#   --mode NAME          default Chooser mode for this profile (MODELFIT_CHOOSER_DEFAULT_MODE)
#   --base-url URL       League of Models server (default: the server this script came from)
#   --no-auto-update     do not let the plugin update itself (default: it checks once a day)
#   --uninstall          remove the plugin and disable it (the key stays in .env)
#
# Safe to run again: it replaces the plugin atomically and never duplicates .env lines.
set -eu

BASE_URL="__MODELFIT_BASE_URL__"
PLUGIN="modelfit-chooser"
KEY="${MODELFIT_API_KEY:-}"
PROFILE=""
CREATE=0
HOME_DIR=""
MODE=""
AUTO=1
UNINSTALL=0

say() { printf '%s\n' "$*"; }
die() { printf 'install-hermes: error: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --key) [ $# -ge 2 ] || die "--key needs a value"; KEY="$2"; shift 2 ;;
    --key=*) KEY="${1#--key=}"; shift ;;
    --profile) [ $# -ge 2 ] || die "--profile needs a name"; PROFILE="$2"; shift 2 ;;
    --profile=*) PROFILE="${1#--profile=}"; shift ;;
    --create) CREATE=1; shift ;;
    --hermes-home) [ $# -ge 2 ] || die "--hermes-home needs a directory"; HOME_DIR="$2"; shift 2 ;;
    --hermes-home=*) HOME_DIR="${1#--hermes-home=}"; shift ;;
    --mode) [ $# -ge 2 ] || die "--mode needs a name"; MODE="$2"; shift 2 ;;
    --mode=*) MODE="${1#--mode=}"; shift ;;
    --base-url) [ $# -ge 2 ] || die "--base-url needs a URL"; BASE_URL="$2"; shift 2 ;;
    --base-url=*) BASE_URL="${1#--base-url=}"; shift ;;
    --no-auto-update) AUTO=0; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) sed -n '2,19p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//' || true; exit 0 ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
done

# ── where ────────────────────────────────────────────────────────────────────────
if [ -n "$HOME_DIR" ]; then
  HERMES_HOME="$HOME_DIR"
elif [ -n "$PROFILE" ]; then
  case "$PROFILE" in */*|.*) die "invalid profile name: $PROFILE" ;; esac
  HERMES_HOME="${HOME}/.hermes/profiles/${PROFILE}"
else
  HERMES_HOME="${HERMES_HOME:-${HOME}/.hermes}"
fi
if [ -n "$PROFILE" ] && [ ! -d "$HERMES_HOME" ]; then
  if [ "$CREATE" = 1 ]; then mkdir -p "$HERMES_HOME"; else die "profile '$PROFILE' not found at $HERMES_HOME (create it in Hermes first, or add --create)"; fi
fi
[ -d "$HERMES_HOME" ] || { [ "$UNINSTALL" = 1 ] && die "$HERMES_HOME does not exist"; mkdir -p "$HERMES_HOME"; }
PLUGINS_DIR="$HERMES_HOME/plugins"
DEST="$PLUGINS_DIR/$PLUGIN"
ENV_FILE="$HERMES_HOME/.env"
CONFIG="$HERMES_HOME/config.yaml"

hermes_cmd() {
  # run `hermes ...` against this home (and profile)
  if [ -n "$PROFILE" ]; then HERMES_HOME="$HERMES_HOME" hermes -p "$PROFILE" "$@"; else HERMES_HOME="$HERMES_HOME" hermes "$@"; fi
}

# ── config.yaml fallback (only when `hermes plugins enable/disable` is unavailable) ──
yaml_enable() {
  if [ ! -f "$CONFIG" ]; then
    printf 'plugins:\n  enabled:\n    - %s\n' "$PLUGIN" > "$CONFIG"; say "  created $CONFIG with plugins.enabled"; return 0
  fi
  if grep -q "$PLUGIN" "$CONFIG"; then say "  $CONFIG already mentions $PLUGIN"; return 0; fi
  if ! grep -q '^plugins:' "$CONFIG"; then
    printf '\nplugins:\n  enabled:\n    - %s\n' "$PLUGIN" >> "$CONFIG"; say "  added plugins.enabled to $CONFIG"; return 0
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
      -e 's/\[ *'"$PLUGIN"' *\]/[]/' "$CONFIG.bak" > "$CONFIG"
  if grep -q "$PLUGIN" "$CONFIG"; then say "  could not remove $PLUGIN from $CONFIG automatically: remove it from plugins.enabled"; else say "  removed $PLUGIN from $CONFIG (backup: $CONFIG.bak)"; fi
}

# ── uninstall ────────────────────────────────────────────────────────────────────
if [ "$UNINSTALL" = 1 ]; then
  say "Uninstalling $PLUGIN from $HERMES_HOME"
  if command -v hermes >/dev/null 2>&1 && hermes_cmd plugins disable "$PLUGIN" >/dev/null 2>&1; then
    say "  disabled via hermes"
  else
    yaml_disable
  fi
  if [ -d "$DEST" ]; then rm -rf "$DEST"; say "  removed $DEST"; else say "  $DEST was not installed"; fi
  say "  (MODELFIT_* lines stay in $ENV_FILE; delete them if you want the key gone)"
  say "Done. Restart Hermes."
  exit 0
fi

# ── inputs ───────────────────────────────────────────────────────────────────────
case "$BASE_URL" in
  *__MODELFIT_BASE*|"") die "no server URL: pass --base-url https://your-server" ;;
esac
BASE_URL="${BASE_URL%/}"

env_get() { [ -f "$ENV_FILE" ] && sed -n 's/^\(export \)\{0,1\}'"$1"'=//p' "$ENV_FILE" | tail -n 1 | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/" || true; }

if [ -z "$KEY" ]; then KEY="$(env_get MODELFIT_API_KEY || true)"; fi
if [ -z "$KEY" ]; then
  if (: </dev/tty) 2>/dev/null; then
    printf 'League of Models API key (mf_live_...): ' >/dev/tty
    read -r KEY </dev/tty || true
  fi
fi
[ -n "$KEY" ] || die "no API key. Pass --key mf_live_... (create one in the League of Models app), or set MODELFIT_API_KEY"
case "$KEY" in mf_*) ;; *) say "warning: the key does not start with mf_; continuing anyway" ;; esac

if command -v curl >/dev/null 2>&1; then
  fetch() { curl -fsSL --retry 2 --connect-timeout 10 -o "$2" "$1"; }
elif command -v wget >/dev/null 2>&1; then
  fetch() { wget -q -O "$2" "$1"; }
else
  die "need curl or wget"
fi
command -v tar >/dev/null 2>&1 || die "need tar"
if command -v sha256sum >/dev/null 2>&1; then sha() { sha256sum "$1" | cut -d' ' -f1; }
elif command -v shasum >/dev/null 2>&1; then sha() { shasum -a 256 "$1" | cut -d' ' -f1; }
else die "need sha256sum or shasum to verify the download"; fi

TMP="$(mktemp -d "${TMPDIR:-/tmp}/modelfit-install.XXXXXX")"
STAGE=""
cleanup() { rm -rf "$TMP"; [ -z "$STAGE" ] || rm -rf "$STAGE"; }
trap cleanup EXIT INT TERM

# ── manifest ─────────────────────────────────────────────────────────────────────
say "Installing the League of Models Chooser into $HERMES_HOME"
fetch "$BASE_URL/v1/choose/client" "$TMP/manifest.json" || die "could not fetch $BASE_URL/v1/choose/client"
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
if command -v hermes >/dev/null 2>&1 && hermes_cmd plugins enable "$PLUGIN" >/dev/null 2>&1; then
  say "  enabled via: hermes plugins enable $PLUGIN"
else
  command -v hermes >/dev/null 2>&1 || say "  hermes is not on PATH: enabling in $CONFIG instead"
  yaml_enable
fi

say ""
say "Done. Restart Hermes (or start a new session), then try:  /chooser modes   and   /chooser explain"
[ "$AUTO" = 1 ] && say "The plugin checks for updates once a day (re-run with --no-auto-update to turn that off)." || say "Auto-update is off."
exit 0
