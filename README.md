# gsr-clip

A small, self-owned clip + session recorder built on **`gpu-screen-recorder`** (GSR).
One GSR process provides a ShadowPlay-style rolling replay buffer **and** full game
sessions, with auto-start for Steam games, highlight bookmarks, and a trim helper.

See [`PLAN.md`](PLAN.md) for the full design.

## Features

- **Always-on replay buffer** — press a hotkey to save the last N seconds.
- **Auto-started sessions** — when a Steam game gains focus, a full session starts
  automatically and records *all* future footage; it stops when the game exits
  (not when you alt-tab away).
- **Runaway-session guard** — stops a session at a configurable size ceiling and
  suppresses auto-restart until that game exits.
- **Highlight bookmarks** — tap during a session to drop timestamps into a JSON
  sidecar next to the video.
- **Single encoder** — refuses to start if another GSR (e.g. Vice) is running.
- **Trim** — `gsr-clip trim` cuts highlights out with ffmpeg (`-c copy`).
- **Desktop GUI** — `gsr-clip-gui` (PySide6): status, service controls, one-click
  trimmer, and a settings editor for `config.toml`.

## Requirements

- `gpu-screen-recorder`
- `kdotool` (AUR) — required for active-window detection on KDE Wayland
- `ffmpeg` (trim), `libnotify`/`notify-send` (notifications)
- Python 3.11+, membership in the `input` group (for evdev hotkeys)

## Install

### Option A — Arch package (recommended)

Builds a real pacman package, so `gpu-screen-recorder`, `ffmpeg`, `kdotool`,
etc. are tracked as proper dependencies (no more "orphan" surprises):

```bash
cd ~/Projects/gsr-clip
makepkg -si            # builds from committed HEAD, installs with pacman
# GUI is optional; install it explicitly (NOT --asdeps, or it becomes an orphan):
sudo pacman -S pyside6 libnotify
systemctl --user daemon-reload
systemctl --user enable --now gsr-clip.service
gsr-clip status
```

Console scripts land at `/usr/bin/{gsr-clip,gsr-clipd,gsr-clip-gui}`, the
service at `/usr/lib/systemd/user/gsr-clip.service`, and the launcher/icon
system-wide. Copy the example config once:
`mkdir -p ~/.config/gsr-clip && cp /usr/share/doc/gsr-clip/config.example.toml ~/.config/gsr-clip/config.toml`.

> Builds use the committed git state, so `git commit` your changes before
> rebuilding.

### Option B — venv (development)

```bash
cd ~/Projects/gsr-clip
./packaging/install.sh        # GSR_CLIP_GUI=0 to skip the GUI deps
systemctl --user enable --now gsr-clip.service
gsr-clip status
```

### Migrating from the venv install to the package

The venv install drops user-level overrides that shadow the packaged files.
Remove them so the package's copies take effect:

```bash
systemctl --user disable --now gsr-clip.service
rm -f ~/.config/systemd/user/gsr-clip.service        # use the packaged unit
rm -f ~/.local/share/applications/gsr-clip.desktop   # use the packaged launcher
rm -f ~/.local/share/icons/hicolor/scalable/apps/gsr-clip.svg
rm -rf ~/Projects/gsr-clip/.venv                     # optional
systemctl --user daemon-reload
systemctl --user enable --now gsr-clip.service
```

## Usage

| Action | Default |
|---|---|
| Save a clip (no session) | tap **F9** / guide+LT |
| Drop a highlight (in session) | tap **F9** / guide+LT |
| Manual session start/stop | **double-tap F9** |

The guide+LT combo is read directly from the pad via evdev. On KDE **Wayland**
this requires **Steam Input to be disabled** for the controller — otherwise
Steam grabs the device and the daemon never sees the buttons.

```bash
gsr-clip status                       # daemon + session state
gsr-clip clip                         # save replay buffer now (always-on mode)
gsr-clip session                      # manual session toggle
gsr-clip viewer                       # open the local highlight viewer/trimmer
gsr-clip trim Game_2026-..._.mp4 --highlight 1
gsr-clip trim Game_2026-..._.mp4 --from 140 --to 160
gsr-clip prune --dry-run              # show disk usage vs the size cap
gsr-clip prune                        # delete oldest recordings to fit the cap
```

### Desktop app

`gsr-clip-gui` opens a small control window (installed when you build with the
`gui` extra, and added to your app launcher as **gsr-clip**):

- live daemon status + **Start / Stop / Restart** the service
- **Open Trimmer** — launches the highlight viewer and opens it in your browser
- tabbed editor for every config option (Recording / Sessions / Storage / Trim /
  Input / Notifications); **Save** writes `~/.config/gsr-clip/config.toml` and
  offers to restart the daemon to apply changes
- **Recording → Audio to capture** — checklist auto-populated from
  `gpu-screen-recorder --list-audio-devices` (pick TV output, loopback sinks,
  mic, etc.; no manual pipe strings)
- **Prune now** button on the Storage tab
- **System tray** icon — left-click toggles the window; right-click for Open
  Trimmer / Start / Stop / Restart / Quit. Closing the window quits the GUI
  (the recording daemon keeps running on its own).

Install the GUI deps with `pip install 'gsr-clip[gui]'` (the installer does this
by default; set `GSR_CLIP_GUI=0` to skip).

### Highlight viewer

`gsr-clip viewer` launches a small localhost web app (no extra deps) that lists
your sessions, plays each video with highlight markers on the timeline, and
exports lossless clips (ffmpeg `-c copy`) to `~/Videos/GSRClip/clips/`:

- click a marker to snap the selection to the **10s before** the press (the reaction window)
- drag the **In/Out handles** on the timeline — the video scrubs to that frame live so you can see exactly where to cut
- set In/Out from the playhead with keys `i` / `o`, export with `e`
- leave **Max size (MB)** blank for a lossless export, or enter a target (e.g. `25`, `450`) to re-encode before **Export clip**

### Storage cap

Set `storage.max_size_gb` (GiB) to cap the total size of all recordings
(replays + sessions + exported clips). When exceeded, the **oldest** recordings
and their sidecars are auto-deleted until back under the limit — enforced after
every save/export and at daemon startup. The file being recorded right now (and
anything newer than `keep_recent_seconds`) is never deleted. `0` = unlimited.
Run `gsr-clip prune` to enforce it manually.

`session.max_size_gb` is a separate per-session ceiling (20 GiB by default).
When reached, gsr-clip finalizes the recording and blocks automatic recording
for that game process until it exits, preventing an accidentally idle game from
creating a chain of oversized sessions. Double-tap F9 to deliberately resume.

### Audio (multiple outputs)

By default gsr-clip captures `default_output` (and `default_input` if the mic
checkbox is on). To mix **several sinks** — e.g. game audio on your TV plus
Discord friends on a loopback device — set `recording.audio` to a pipe-separated
list passed straight to gpu-screen-recorder's `-a` flag:

```toml
audio = "default_output|device:alsa_output.usb-Shokz_Loop120_....monitor|default_input"
```

List device names with `gpu-screen-recorder --list-audio-devices`. When `audio`
is set, it overrides the capture-audio/mic checkboxes (those only apply if
`audio` is empty). Restart the daemon after changing it.

### Modes

- `recording.always_on = true` — rolling buffer always running (instant clips, persistent recording icon).
- `recording.always_on = false` — **sessions-only**: GSR runs only during a Steam game, so the recording icon only appears in-game.

### Capture source

`recording.capture_source = "portal"` uses the desktop share picker and its
restore token. To bypass the picker and always record one display, set it to a
connector returned by `gpu-screen-recorder --list-monitors`, for example
`capture_source = "HDMI-A-1"`.

### Notifications

Session start/stop and highlights also play a short **sound** (configurable),
which is audible in fullscreen games where popups are suppressed.

## Layout

```
gsr_clip/
  config.py       config load + defaults
  gsr_process.py  spawn GSR, signals, single-encoder guard
  steam_gate.py   SteamAppId/environ gate (+ PPID fallback)
  focus.py        kdotool active window + game-name resolution
  watcher.py      focus watcher (auto-start) + PID watcher (auto-stop)
  hotkeys.py      evdev keyboard single/double tap
  gamepad.py      guide+LT combo
  highlights.py   sidecar JSON
  trim.py         lossless stream-copy + target-size re-encode (share presets)
  storage.py      size-cap enforcement (oldest-first auto-delete)
  viewer.py       localhost web viewer/trimmer (range-capable video server)
  web/            viewer UI (index.html, app.js, style.css)
  gui.py          PySide6 desktop app (status, controls, settings editor)
  daemon.py       asyncio loop, state machine, IPC socket
  cli.py          gsr-clip start|stop|status|clip|highlight|session|trim|viewer|prune
```
