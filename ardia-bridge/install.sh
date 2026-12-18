#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
label=dev.arthurlin.ArdiaBridge
job="gui/$(id -u)"
dest="$HOME/Library/Scripts/ArdiaBridge.app"
plist="$HOME/Library/LaunchAgents/$label.plist"
log="$HOME/Library/Logs/ArdiaBridge.log"
app=build/ArdiaBridge.app
mkdir -p "$app/Contents/MacOS" "$HOME/Library/LaunchAgents" "$HOME/Library/Scripts" "$HOME/Library/Logs"
cp Info.plist "$app/Contents/"
swiftc -O -import-objc-header Notifications.h main.swift -o "$app/Contents/MacOS/ArdiaBridge"
# Pin this Mac's dedicated login-keychain identity. Never fall back to ad hoc:
# Accessibility must recognize the same requirement after every rebuild.
signer=BF9A14357FE185F04F2F9C9B49B186B1D8125DE0
requirement="identifier \"$label\" and certificate leaf = H\"$signer\""
codesign --force --sign "$signer" --timestamp=none -r="designated => $requirement" "$app"
codesign --verify --strict -R="$requirement" "$app"
"$app/Contents/MacOS/ArdiaBridge" --test-rows
if launchctl print "$job/$label" >/dev/null 2>&1; then launchctl bootout "$job/$label"; fi
ditto "$app" "$dest"
codesign --verify --strict -R="$requirement" "$dest"
plutil -create xml1 "$plist"
plutil -insert Label -string "$label" "$plist"
plutil -insert Program -string "$dest/Contents/MacOS/ArdiaBridge" "$plist"
plutil -insert RunAtLoad -bool true "$plist"
plutil -insert KeepAlive -bool true "$plist"
plutil -insert StandardOutPath -string "$log" "$plist"
plutil -insert StandardErrorPath -string "$log" "$plist"
launchctl bootstrap "$job" "$plist"
