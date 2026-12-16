#!/bin/sh
# Makes the system Firefox load the Firefox Claude add-on at every start (needs sudo). Safe to re-run.
# Run it again if a Firefox package update ever removes the two files, or if this repo moves.
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
ADDON_DIR="$(cd "$HERE/../firefox-extension" && pwd)"
FIREFOX_DIR="${FIREFOX_DIR:-/usr/lib/firefox}"
case "$ADDON_DIR" in
  *[\"\\\|\&]*) echo "The add-on path has a character the config file can't hold: $ADDON_DIR" >&2; exit 1 ;;
esac
sudo install -m 644 "$HERE/autoconfig.js" "$FIREFOX_DIR/defaults/pref/autoconfig.js"
sed "s|@ADDON_DIR@|$ADDON_DIR|" "$HERE/firefox-claude.cfg" | sudo tee "$FIREFOX_DIR/firefox-claude.cfg" >/dev/null
sudo chmod 644 "$FIREFOX_DIR/firefox-claude.cfg"
echo "Installed (add-on folder: $ADDON_DIR). Restart Firefox; the add-on then loads by itself."
