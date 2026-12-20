#!/bin/bash
# Install the photo screensaver, or update it after changing something in this folder.
#
#   ./install.sh               install or update
#   ./install.sh --check       list installed files that differ from this folder; changes nothing
#   ./install.sh --files-only  copy the files, but leave services, the lock screen rule and the shell alone
set -euo pipefail
case "${1:-}" in
  "") MODE=install ;; --check) MODE=check ;; --files-only) MODE=files ;;
  *) sed -n '2,6s/^# \{0,1\}//p' "$0"; exit 2 ;;
esac

PLUGIN="josh.photo-screensaver"
cd "$(dirname "$(readlink -f "$0")")"
CONFIG="$HOME/.config"
SETTINGS="$CONFIG/photo-screensaver/config.json"
changed=0

# Copy one file into place, only if it differs. With --check, just say so.
put() { # source destination mode
  cmp -s "$1" "$2" && return 0
  changed=1
  if [[ $MODE == check ]]; then echo "differs: ${2/#$HOME/\~}"; return 0; fi
  install -D -m "$3" "$1" "$2"
  echo "installed: ${2/#$HOME/\~}"
}

put bin/photo-screensaver "$HOME/.local/bin/photo-screensaver" 755
for f in lib/*.py; do put "$f" "$HOME/.local/share/photo-screensaver/${f##*/}" 644; done
for f in plugin/*; do put "$f" "$CONFIG/omarchy/plugins/$PLUGIN/${f##*/}" 644; done
for f in systemd/*; do put "$f" "$CONFIG/systemd/user/${f##*/}" 644; done
put hypr/photo-screensaver.lua "$CONFIG/hypr/photo-screensaver.lua" 644

[[ $MODE == check ]] && { ((changed)) || echo "Everything installed matches this folder."; exit 0; }

# Your own settings are never overwritten
[[ -e $SETTINGS ]] || { install -D -m 600 config.example.json "$SETTINGS"; echo "installed: ${SETTINGS/#$HOME/\~}"; }
[[ $MODE == files ]] && exit 0

missing=()
command -v jq >/dev/null || missing+=(jq)
command -v secret-tool >/dev/null || missing+=(libsecret)
command -v tesseract >/dev/null || missing+=(tesseract)
[[ -e /usr/share/tessdata/eng.traineddata ]] || missing+=(tesseract-data-eng)
[[ -e /usr/lib/libgtk4-layer-shell.so ]] || missing+=(gtk4-layer-shell)
python3 -c 'import gi' 2>/dev/null || missing+=(python-gobject)
if ((${#missing[@]})); then
  echo "Install these first, then run this again: omarchy pkg add ${missing[*]}" >&2
  exit 1
fi

systemctl --user daemon-reload
systemctl --user enable --now photo-screensaver-check.timer

line='require("hypr.photo-screensaver")'
if ! grep -qxF "$line" "$CONFIG/hypr/hyprland.lua"; then
  cp "$CONFIG/hypr/hyprland.lua" "$CONFIG/hypr/hyprland.lua.bak.$(date +%s)"
  printf '\n-- Photo screensaver over the lock screen\n%s\n' "$line" >> "$CONFIG/hypr/hyprland.lua"
fi

# Omarchy's own screensaver timer goes off, so the two don't both start. The lock timer isn't touched.
shell="$CONFIG/omarchy/shell.json"
if [[ $(jq -r '.idle.screensaver' "$shell") != 0 ]]; then
  cp "$shell" "$shell.bak.$(date +%s)"
  new=$(jq '.idle.screensaver = 0' "$shell") && printf '%s\n' "$new" > "$shell"
  changed=1
fi
jq -e --arg id "$PLUGIN" 'any(.plugins[]?; .id == $id)' "$shell" >/dev/null || { omarchy-shell shell rescanPlugins >/dev/null; omarchy plugin enable "$PLUGIN"; changed=1; }
((changed)) && omarchy restart shell

echo "The photo screensaver is installed."
if ! secret-tool lookup service immich-screensaver >/dev/null 2>&1; then
  echo "Next: put your Immich address in ${SETTINGS/#$HOME/\~}, then store an API key. The README says how."
fi
