# Karabiner Config

## Overview

Karabiner-Elements keyboard customization with Goku EDN config and a custom Swift daemon for fast action execution.

**Core idea:** Caps Lock is the master key. Hold Caps → tap a key to enter a mode or trigger an action. Modes can be one-shot (fire and exit) or hold-based (persist while key held).

## Files & Locations

| What | Where |
|------|-------|
| EDN config (source of truth) | `~/karabiner-config/karabiner.edn` |
| Symlink Goku watches | `~/.config/karabiner.edn` → above |
| Compiled JSON (never edit) | `~/.config/karabiner/karabiner.json` |
| Daemon source | `~/Library/Scripts/karabiner-scripts/daemon.swift` |
| Daemon app bundle | `~/Library/Scripts/karabiner-scripts/KarabinerScripts.app` |
| Actions config | `~/Library/Scripts/karabiner-scripts/actions.json` |
| LaunchAgent | `~/Library/LaunchAgents/com.user.karabiner-scripts.plist` |
| Daemon log | `/tmp/karabiner-scripts.log` |
| FIFO (IPC pipe) | `/tmp/karabiner-scripts.fifo` |
| AppleScript files | `~/karabiner-config/scripts/*.applescript` |
| HUD source | `~/Library/Scripts/karabiner-hud/hud.swift` |
| HUD app bundle | `~/Library/Scripts/karabiner-hud/KarabinerHUD.app` |
| HUD modes config | `~/Library/Scripts/karabiner-hud/modes.json` |
| HUD LaunchAgent | `~/Library/LaunchAgents/com.user.karabiner-hud.plist` |
| HUD log | `/tmp/karabiner-hud.log` |
| HUD FIFO | `/tmp/karabiner-hud.fifo` |

## The Daemon: KarabinerScripts

A persistent Swift daemon that executes actions triggered by Karabiner via a named pipe (FIFO). It stays running, so there's zero startup overhead per keypress.

### Why it exists

AppleScript via `osascript` is slow (~300-500ms) because every keypress spawns a new process, compiles the script, and connects to System Events. The daemon pre-compiles scripts and keeps connections warm.

### Three action types

1. **`menu`** — Uses Accessibility API (AX) to click menu items directly. ~20-30ms. No AppleScript involved.
2. **`applescript`** — Pre-compiled NSAppleScript executed in-process. ~130ms warm.
3. **`shell`** — Runs a shell command (for URL schemes, CLI tools, scripts). Fire-and-forget.

### actions.json format

```json
{
  "arc-next-space":   {"app": "Arc", "menu": ["Spaces", "Next Space"]},
  "arc-prev-space":   {"app": "Arc", "menu": ["Spaces", "Previous Space"]},
  "inline-script":    {"applescript": "tell application \"Finder\" to activate"},
  "file-script":      {"applescript_file": "my-script.applescript"},
  "some-command":     {"shell": "open 'cleanshot://capture-area'"},
  "legacy-compat":    "open 'some://url'"
}
```

- `menu`: Fast path (~20ms). Walks the app's menu bar via AX API. Needs the exact menu item names.
- `applescript`: Inline string. Pre-compiled at daemon startup. First execution ~2s (cold), subsequent ~130ms.
- `applescript_file`: Loads from `~/karabiner-config/scripts/<filename>`. Same speed as inline, but you write real multi-line AppleScript in a proper file. Relative paths resolve to the scripts dir; absolute paths work too.
- `shell`: Spawns `/bin/sh -c "command"`. Good for URL schemes and CLI tools.
- Plain string: Treated as shell command (backwards compat).

### How Karabiner triggers actions

The EDN template `:kb` writes an action name to the FIFO:
```clojure
:kb "echo '%s' > /tmp/karabiner-scripts.fifo &"
```
The `&` prevents blocking if the daemon is down.

### Managing the daemon

```bash
# Check log
tail -f /tmp/karabiner-scripts.log

# Reload actions.json without restart (after editing actions)
kill -HUP $(pgrep -f KarabinerScripts)

# Restart daemon
launchctl kickstart -k gui/$(id -u)/com.user.karabiner-scripts

# Stop
launchctl bootout gui/$(id -u)/com.user.karabiner-scripts

# Start
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.user.karabiner-scripts.plist
```

### Permissions (IMPORTANT)

The daemon needs TWO macOS permissions (System Settings → Privacy & Security):

1. **Accessibility** — for AX menu clicks. Add `KarabinerScripts.app` to the Accessibility list.
2. **Automation** — for AppleScript (NSAppleScript → System Events). A popup appears on first AppleScript execution; click Allow.

**DO NOT recompile the daemon unless absolutely necessary.** Recompiling + re-signing invalidates both permissions and the user must re-add the app to Accessibility manually. To add new actions, just edit `actions.json` and send SIGHUP.

If you must recompile:
```bash
cd ~/Library/Scripts/karabiner-scripts
swiftc -O -o KarabinerScripts.app/Contents/MacOS/KarabinerScripts daemon.swift
codesign --force --sign - KarabinerScripts.app
# Then user must re-add to Accessibility in System Settings
# Then restart daemon — first AppleScript call will re-trigger Automation popup
```

### How we got here (the permission saga)

1. **First attempt**: Karabiner → shell → osascript. Worked but slow (~400ms per action).
2. **Daemon with NSAppleScript**: Fast but couldn't get Automation permission popup to appear. `LSBackgroundOnly` in Info.plist suppressed all UI including consent dialogs.
3. **Changed to `LSUIElement`**, code-signed, reset TCC — popup still didn't appear.
4. **Daemon with osascript subprocess**: "osascript is not allowed assistive access" — different permission (Accessibility), and the daemon process didn't inherit terminal permissions.
5. **Shell script trigger (kbtrigger)**: Worked (Karabiner's shell context has permissions) but slow — spawns bash + jq + osascript.
6. **AX API approach**: Direct Accessibility framework calls for menu clicking. Only needs Accessibility permission (no Automation). 20ms per action. THIS WORKED.
7. **Combined daemon**: AX for menus + NSAppleScript for complex scripts. After getting Accessibility permission stable, the Automation popup finally appeared on the next AppleScript call. Both permissions granted.

**Key lesson**: macOS TCC is per-code-signature. Ad-hoc signing (`codesign --sign -`) generates a new identity each time. Every recompile = new identity = permissions reset. Keep the binary stable.

## EDN Config Structure

### Goku EDN gotcha: double-wrap multiple `to` items

```clojure
;; WRONG — variable set silently dropped
[:c [:cleanshot "capture-area" ["cleanshot-mode" 0]] conditions]

;; CORRECT — two separate to items
[:c [[:cleanshot "capture-area"] ["cleanshot-mode" 0]] conditions]
```

### Manual layer pattern (not Goku :layers)

We use manual variable manipulation instead of Goku's `:layers` auto-generation. This lets Caps Lock reset ALL sub-mode variables on press (universal escape hatch).

When adding a new sub-layer:
1. Add variable reset in Caps Lock master rule: `["new-mode" 0]`
2. Add entry rule in "Caps mode - sub-layer entries"
3. Add action rules in a new section
4. Choose: one-shot (reset mode in each action) or hold-based (`{:afterup ["mode" 0]}` on entry key)

### Hyper Key (Right Command)

Right Command is remapped to Cmd+Ctrl+Opt (hyper). This is a global mapping — all apps see these three modifiers when Right Command is held.

```clojure
[:##right_command :!TOleft_command]
```

Hyper shortcuts are configured **in the target app** (e.g., Raycast extension hotkeys), not as Karabiner shell commands. This gives native-speed hotkey response (~instant) vs deep link URL schemes (~300ms).

To restrict a hyper shortcut to specific apps, use the **app-gating pattern**: swallow the key everywhere except the target app, so the target app's native hotkey listener catches it.

```clojure
;; Block Hyper+A everywhere EXCEPT Ardia and Raycast
;; :!arc = frontmost_application_unless (negated condition)
[:!CTOa :vk_none [:!ardia :!raycast]]
```

When adding a new app-gated hyper shortcut:
1. Configure the hotkey in the target app (e.g., Raycast → Extensions → set Cmd+Ctrl+Opt+KEY)
2. Add a blocking rule in "Hyper gates" section for all other apps
3. Include both the target app AND any app that might be frontmost during interaction (e.g., Raycast floats over Arc)

### Per-app rules

```clojure
;; Define app in :applications
:applications {:arc ["^company\\.thebrowser\\.Browser$"]}

;; Use as condition — rule only fires in that app
[:j [:kb "arc-next-space"] ["caps-mode" 1] :arc]
```

### Emergency fix for stuck variables

```bash
/opt/homebrew/bin/karabiner_cli --set-variables '{"cleanshot-mode": 0, "window-mode": 0, "resize-mode": 0, "caps-mode": 0}'
```

## Modifier Shorthand

```
!  = mandatory   #  = optional
C  = left_command    Q  = right_command
T  = left_control    W  = right_control
O  = left_option     E  = right_option
S  = left_shift      R  = right_shift
F  = fn              P  = caps_lock
!! = hyper (cmd+ctrl+opt+shift)
## = optional any
```

## Current Layers

### CleanShot (Caps + C → one-shot)
URL scheme via `:cleanshot` template. Keys: C=area, A=annotate, V=pin, P=previous, F=fullscreen, W=window, S=scroll, T=OCR, R=record, H=history.

### Window/AeroSpace (Caps + hold W → hold-based)
CLI via `:aero` template. H/J/K/L=focus, Shift+HJKL=move, F=fullscreen, B=balance, 1-9=workspace, Shift+1-9=move-to-workspace. R=resize sub-mode.

### Vim navigation (global, migrated from BTT 2026-07)
Left Option = movement layer: H/J/K/L=arrows, W/B=word fwd/back, A=end of line, I=start of line, G=doc top. Left Option+Shift = same but selecting; ⌥⇧G=doc bottom. Plain key remaps — key repeat and rollover work natively. The old BTT triggers still exist but are disabled (re-enable via `update_trigger` with `BTTEnabled: 1` if ever needed).

### Key repeat delay toggle (Caps + R)
`scripts/toggle-key-repeat.sh` cycles the "delay until repeat" 500→250→180ms. Sets live value via `hidutil` (instant) + persists via `defaults write -g InitialKeyRepeat` (ticks of 15ms). HUD flashes the current speed (modes `repeat-500/250/180` in modes.json).

### Menu bar <-> SketchyBar swap (Caps + M, added 2026-07-22)
Swaps between SketchyBar and the native macOS menu bar via daemon action `menubar-toggle` (`scripts/toggle-menubar.applescript`, ~500ms). Exists because Arthur runs SketchyBar with the native bar auto-hidden, and hover-reveal doesn't work in that setup. One toggle does three things atomically:
1. Flips menu bar auto-hide via System Events (`defaults write NSGlobalDomain _HIHideMenuBar` does NOT apply live — System Events is the only channel that works without logout).
2. Hides/shows both SketchyBar instances (`sketchybar` + `sketchybar_row2`) so only one bar is ever visible.
3. Compensates AeroSpace's `outer.top` gap (40 ↔ 10) via sed + `reload-config` — the gap is measured from the BOTTOM of the menu bar, so without this every tiled window shifts down 30px when the bar appears. sed must target `~/karabiner-config/aerospace.toml` directly (BSD sed -i refuses the `~/.config/aerospace` symlink).

Guards: Karabiner binding uses `repeat: false` (a held key would machine-gun ~500ms toggles), and the script takes a `/tmp/.menubar-toggle.lock` mkdir-lock (skips if busy, stale locks >5s cleared). The script derives everything from the current auto-hide state, so it self-heals if the three pieces ever desync. ⚠️ The `feat/menu-bar-layer` branch plans Caps+M as a sub-layer entry; if that branch merges, move this toggle to a key inside that layer.

### Instant Space switch (Hyper + O/U, migrated from BTT 2026-07)
`spacenav next|prev` switches real macOS Spaces with NO animation — same private mechanism BTT's "Move Left/Right a Space (Without Animation)" uses: a synthetic max-velocity DockSwipe CGEvent (undocumented type 30 / HID subtype 23) that Dock commits in ~1 frame. NOT `CGSManagedDisplaySetCurrentSpace` (that desyncs Dock/Mission Control outside Dock).

- Source: `spacenav/spacenav.swift` (single file), binary: `~/.local/bin/spacenav`
- Rebuild: `swiftc -O -framework ApplicationServices -framework CoreGraphics -o ~/.local/bin/spacenav spacenav/spacenav.swift && codesign --force --sign - ~/.local/bin/spacenav`
- **Runs as a RESIDENT DAEMON** (`spacenav --daemon`, LaunchAgent `com.user.spacenav`, FIFO `/tmp/spacenav.fifo`, log `/tmp/spacenav.log`). Karabiner echoes `next`/`prev` directly into the FIFO → keypress→switch ≈15ms (one-shot spawn path was ~100ms; spacenav cold-start alone is ~70ms). One-shot CLI mode (`spacenav next|prev|dump`) still works for debugging.
- ⚠️ **Rebuilding the binary invalidates the daemon's Accessibility grant** (ad-hoc signature = TCC identity). After rebuild: re-add `~/.local/bin/spacenav` in System Settings → Accessibility, then `launchctl kickstart -k gui/$(id -u)/com.user.spacenav`.
- The `space-next`/`space-prev` actions in actions.json also just echo into the FIFO (kept for compatibility)
- Karabiner binding uses `repeat: false` (fire once per press, uncapped manual spam — matches BTT)
- Clamps at first/last Space (no wrap), includes fullscreen Spaces — matches BTT behavior
- Gesture profile = current yabai (progress ±1, velocity ±9999, began→ended, DockControl only)
- Private API caveats: fields may break on macOS updates (BTT already ships an "augmented DockSwipe" for macOS 27); don't invoke while Mission Control is open
- Old BTT hyper+o/u triggers disabled, not deleted
- `spacenav dump` prints raw CGS space dicts (debugging); space type 0=desktop, 4=fullscreen app

#### AeroSpace coordination + the patched AeroSpace (wallpaper-flash fix)
Returning from a native-fullscreen Space used to flash wallpaper-then-windows. Root cause: the fullscreen window (Arc, ws10) lives in a different AeroSpace workspace than the desktop windows (ws1); on arrival AeroSpace's settling refresh corner-stashed the "background-workspace" desktop windows, then un-stashed. Two-part fix:
1. **spacenav speaks AeroSpace's socket protocol directly** (`AeroClient` in spacenav.swift; `/tmp/bobko.aerospace-<user>.sock`, UInt32 handshake=1, length-prefixed JSON; request's `workspace` field MUST be null — it's env context, not the target). Leaving the desktop it saves the focused window's workspace (`/tmp/.spacenav.desktop-ws`); returning it re-focuses that workspace the instant the space ID changes — restores focus (e.g. back to cmux). Kill switch: `touch /tmp/.spacenav-no-aero`.
2. **Patched AeroSpace `0.21.2-Beta-nostash3`** — the deterministic flash fix. Invariant: the corner-stash only serves workspace emulation WITHIN one native Space, so it's skipped whenever a transition crosses native Spaces: (v2) for 1s after `activeSpaceDidChange` for automatic refreshes; (v3) whenever the focused window is native-fullscreen (covers alt-0 explicit switches, Spotlight/cmd-tab/Dock activations), scoped to the focused monitor. v3 also fixes an upstream bug: `move-node-to-workspace --focus-follows-window` stripped the window's fullscreen classification (likely the original cause of Arc's workspace drift). Patch: `spacenav/aerospace-nostash.patch` (+ BUILD-INFO). Stock backup: `~/Desktop/AeroSpace-stock-0.21.2-Beta.zip`. Cask is `brew pin`ned. On upgrade: unpin → upgrade → apply patch to new tag → build (repo build script, Swift 6.x) → replace app → re-grant Accessibility (new ad-hoc signature = new TCC identity) → re-pin. `aerospace --version` client/server mismatch warning is expected (stock CLI + nostash server).

### Arc (per-app, via daemon)
Only active when Arc is frontmost. Uses `:kb` template → daemon FIFO.

- **Caps + J/K** — Switch spaces. AX menu clicks (~20ms).
- **Caps + S** — Sort unpinned (Today) tabs alphabetically by base domain. Runs `scripts/sort-arc-tabs.py` via daemon shell action.
- **Hyper + A** — Raycast Arc search. App-gated: configured as Raycast extension hotkey (Cmd+Ctrl+Opt+A), blocked by Karabiner when not in Arc/Raycast.

#### How tab sorting works
Arc has no reorder/move API for tabs. The trick: pin all unpinned tabs (moves them out of Today), then unpin them in reverse alphabetical order (each lands at top of Today → A-Z result). Uses batched AppleScript — one `osascript` call per pass, not per tab. ~3s for ~17 tabs.

**AX API won't work here.** Tested and failed — the Accessibility framework can't handle rapid-fire menu clicks (works for ~3 clicks then silently fails). System Events via AppleScript is slower per-click but reliable for batch operations.

## The HUD: KarabinerHUD

A floating overlay that shows the current mode and available keys. Separate from the daemon — zero permissions needed, safe to recompile anytime.

### What it does

- Shows a translucent panel at bottom-center of screen when a mode activates
- Lists available keys for the current mode
- App-aware: shows extra keys based on frontmost app (e.g., Arc-specific keys in Caps mode)
- Opens URLs via `NSWorkspace` without stealing focus (`activates = false`)
- Auto-hides after 8 seconds (safety net for stuck variables)

### FIFO commands

```bash
echo 'show caps' > /tmp/karabiner-hud.fifo       # Show mode HUD
echo 'hide' > /tmp/karabiner-hud.fifo             # Always hide
echo 'hide caps' > /tmp/karabiner-hud.fifo        # Hide only if showing "caps"
echo 'url cleanshot://capture-area' > /tmp/karabiner-hud.fifo  # Open URL without focus steal
```

Conditional hide (`hide <mode>`) prevents sub-modes from being dismissed when Caps Lock is released. Caps afterup sends `hide caps` — ignored if HUD is showing a sub-mode like "window".

### modes.json

External config for HUD content. Edit and `kill -HUP $(pgrep -f KarabinerHUD)` to reload without recompile. Supports per-app extra keys via bundle IDs.

### Managing the HUD

```bash
# Reload modes.json
kill -HUP $(pgrep -f KarabinerHUD)

# Recompile (safe — no permissions to lose)
cd ~/Library/Scripts/karabiner-hud
swiftc -O -o KarabinerHUD.app/Contents/MacOS/KarabinerHUD hud.swift
codesign --force --sign - KarabinerHUD.app
launchctl kickstart -k gui/$(id -u)/com.user.karabiner-hud
```

### Key Karabiner gotcha: only last shell_command executes

Since Karabiner-Elements v13.7.0, if a rule's `to` array has multiple `shell_command` items, only the LAST one runs. Combine commands into a single string:

```clojure
;; WRONG — CleanShot URL silently dropped, only HUD hide runs
[:c [[:cleanshot "capture-area"] ["cleanshot-mode" 0] [:hud "hide"]] conditions]

;; CORRECT — bake hide into the :cleanshot template itself
:cleanshot "open -g 'cleanshot://%s' ; echo 'hide' > /tmp/karabiner-hud.fifo"
```

## App Automation Discovery

```bash
# AppleScript dictionary (commands an app exposes)
sdef /Applications/AppName.app
sdef /Applications/AppName.app | grep '<command '

# URL schemes
plutil -p "/Applications/AppName.app/Contents/Info.plist" | grep -A3 "URLSchemes"

# Menu items (via System Events)
osascript -e 'tell application "System Events" to get name of every menu item of menu "MenuName" of menu bar 1 of process "AppName"'
```

## In-Progress Feature Branch: feat/menu-bar-layer

### What it is
A new **Caps + M** one-shot sub-layer for accessing menu bar extras (status items in the top-right) via keyboard. Same pattern as CleanShot (caps+c): hold caps, tap m, release caps, tap action key.

### What works
- **VPN** (V) — WireGuard toggle via AXPress
- **Docker** (K) — opens Docker menu via AXPress
- **AlDente** (A) — opens charge limit menu via AXPress
- **Wi-Fi toggle** (W) — on/off via `networksetup` CLI

### What doesn't work yet — iStat Menus
6 keys (C=CPU, T=temp, M=memory, N=network, D=disk, B=battery) are wired but non-functional. iStat Menus uses custom NSPopover instead of standard NSMenu, so AXPress fires but the popup never opens. This is a known macOS limitation — only real mouse events trigger iStat's popovers.

### What we tried
1. `perform action "AXPress"` via AppleScript — returns without error but no popup
2. `click menu bar item` via AppleScript — same, `missing value`
3. With/without `ignoring application responses` — same
4. Daemon NSAppleScript vs terminal osascript — same
5. AX C API directly (`kAXExtrasMenuBarAttribute`) — works for ~33% of apps, not iStat

### Two approaches to fix iStat (see td notes for full details)
**Option A (try first): iStat built-in hotkeys**
iStat Menus 7 has a hotkey feature in Settings → Rules tab. Configure a shortcut per menu, then trigger via `keystroke` AppleScript. Official, clean, zero hacks.
Docs: https://bjango.com/help/istatmenus7/hotkeys/

**Option B: Replicate Ice's CGEvent technique**
Ice (open source, github.com/jordanbaird/Ice) clicks menu bar items using targeted CGEvent with private CoreGraphics APIs — sets PID + windowID on the event so it targets a specific window, not just coordinates. Hides cursor, clicks, warps back. Works universally. More complex to implement.
Key source: `Ice/MenuBar/MenuBarItemManager.swift:1170-1253`

### Issue tracking
The branch has `td` initialized. Run `td usage --new-session` then `td status` to see the epic and issues.

### Key finding about menu bar automation
- **menu bar 1** = app menus (File, Edit...) — fully AX-accessible
- **menu bar 2** = status items (NSStatusItem) — AXPress works for standard NSMenu apps, fails for custom popover apps
- **ControlCenter** is the exception — its menu bar 1 IS the status bar
- Third-party apps need `ignoring application responses` in AppleScript or they block for ~1.5s
- Direct system APIs (networksetup, CoreAudio, etc.) are always better than clicking menu bar items when available

## Speed Reference

| Method | Latency | Use case |
|--------|---------|----------|
| App-gated hotkey (Raycast native) | ~instant | App shortcuts via hyper key |
| AX API (daemon `menu`) | ~20ms | Menu clicks, button presses |
| HUD FIFO → NSWorkspace.open | ~20ms | URL schemes without focus steal |
| NSAppleScript (daemon `applescript`) | ~130ms warm | App scripting, complex automation |
| Shell command (daemon `shell`) | ~50ms + cmd | URL schemes, CLI tools |
| `open -g` via shell_command | ~300ms | URL schemes (shell spawn overhead) |
| Deep link URL schemes (Raycast) | ~300ms+ | Avoid — use native hotkeys instead |
| Raw osascript (no daemon) | ~145ms | Fallback |
| Old chain (helper→jq→osascript) | ~400ms | Don't use this |
