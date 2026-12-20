#!/bin/bash
# Toggle JankyBorders (the white focus ring) completely on/off.
# Off = kill the borders-fade process; On = relaunch it with the same args the
# AeroSpace after-startup-command uses. State persists in a file that the
# AeroSpace launch line checks at login, so "off" survives a reboot.

STATE="$HOME/.config/borders-enabled"
FADE="$(cat "$HOME/.config/borders-fade-duration" 2>/dev/null || echo 150)"

if pgrep -x borders-fade >/dev/null; then
  printf '0' > "$STATE"
  pkill -x borders-fade
  mode=border-off
else
  printf '1' > "$STATE"
  nohup /opt/homebrew/bin/borders-fade active_color=0xffffffff inactive_color=0x00000000 \
    width=8.0 hidpi=on fade_duration="$FADE" >/dev/null 2>&1 &
  disown
  mode=border-on
fi

echo "show $mode" > /tmp/karabiner-hud.fifo &
