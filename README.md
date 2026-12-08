# opdash — a local dashboard for your openpilot drives

Runs on a computer on the same network as your comma device. It pulls drives over SSH,
stitches each route's one‑minute segments into a single video, and gives you a
PlotJuggler‑style plotter synced to the video, map and an event timeline.

![Drive view: road, wide and driver cameras synced with plots and the event timeline](docs/drive-view.png)

## Screenshots

| | |
|---|---|
| ![Drives list](docs/drives.png) **Drives**: every drive with time, distance, engaged %, disengagements and a GPS trace. | ![Steering and lateral plots](docs/drive-steering.png) **Plots**: any log or CAN signal, synced to the video and map. |
| ![Radar view](docs/radar.png) **Radar**: radar tracks and detections over openpilot's lane lines and lead, for decoding radar messages. | ![Device and settings](docs/device.png) **Device**: devices on your network, comma account downloads, sync and video settings, per-car DBCs. |
| ![Drives on the device](docs/device-drives.png) **On the device**: what's on the comma and what's already here. | ![Drives on comma's servers](docs/cloud.png) **On comma's servers**: uploaded drives you can download when the device isn't home. |

<p align="center"><img src="docs/radar-highway.png" width="520" alt="Radar view on the highway"></p>
<p align="center"><b>Radar on the highway</b>: all 8 radar tracks, the SCC lead and openpilot's lead lined up in the lane, guardrail detections on the left.</p>

*Screenshots have location, faces, plates and device IDs blurred.*

```
pip install -r requirements.txt
python -m opdash --open            # http://localhost:8737
```

You also need **ffmpeg** (on PATH) and the **OpenSSH client** (`ssh`, built into macOS,
Linux and Windows 10+).

## Windows quick start

Double-click **start-opdash.bat**. Settings live in `opdash-data` next to this folder.
Install once first: `pip install -r requirements.txt`, and put ffmpeg on PATH
(`winget install Gyan.FFmpeg`).

## Where drives are saved

Pick the folder on the **Device** tab → **Storage folder** (Browse… opens a folder picker).
Ticking "Move drives already saved" moves everything over. Layout:

```
<storage>\<device ID>\<route>\<segment>\rlog.zst, qlog.zst, qcamera.ts, fcamera.hevc ...
<storage>\<device ID>\<route>\video\   stitched videos (one per camera)
<storage>\<device ID>\<route>\clips\   exported clips
<storage>\<device ID>\<route>\.opdash\ parsed logs + stats (safe to delete; rebuilt on demand)
<storage>\deleted.json                  drives you deleted, so syncing skips them
```

**Import drives** (Device tab) brings in drives already on this computer: `route\000_rlog.zst`,
`route--0\rlog.zst`, or another opdash folder. Drives with no known device go under `unknown`
and are moved to their device ID automatically once parsed (the ID is in the logs) or synced.

## First run

1. On the device: **Settings → Network → Advanced** → turn on **Enable SSH** and add your
   GitHub username under **SSH Keys** (the device fetches your public keys from GitHub).
   The device's IP is on the same screen.
2. Check it works from a terminal: `ssh comma@<ip>`. If that connects, opdash will too —
   it uses your own `ssh`, keys, agent and `~/.ssh/config`.
3. In opdash → **Device**, enter the IP (or a Host alias from `~/.ssh/config`), Save, then
   press **Sync**.

Sync pulls qlog + rlog + qcamera by default (small). Pull full‑res road / wide / driver
video per drive from the **Device** table (**Pull… → Road camera (full)**). Turn on
**Auto‑sync** to grab new drives whenever the device is on your Wi‑Fi (it skips while
driving).

**Deleting drives**: **Delete local copy** on a drive (or **Select → Delete** on the drives
page) removes it from this computer and adds it to `<storage>\deleted.json`, so neither sync
downloads it again. Restore it under **Device → Deleted drives**, or pull it by name from the
device or comma tables.

## What it does

**Drives** — every drive with date, duration, distance, engaged %, disengagement count,
car, and a mini GPS trace (green = engaged).

**Drive view**
- **All cameras in sync**: road, wide, driver and low‑res, each stitched into one video
  per drive. Toggle each camera on/off with the chips above the player (or keys 1–4);
  click a tile to make it big, ⛶ (or T) gives the cameras more room. The first shown
  camera is the clock; the others follow it and pause with a notice where they have no
  footage (missing segments).
- **openpilot overlay** (tick it above the cameras): openpilot's lane lines, road edges,
  planned path and lead drawn on the road and wide cameras, like the device screen. It uses
  openpilot's own camera and calibration math and pairs each video frame with the model
  output computed from it.
- **Cabin audio**: if "Record and upload microphone audio" is on in openpilot, the
  microphone track recorded with the low-res road camera is kept when stitching. Turn it
  on with 🔇/🔊 next to the speed selector (or M); it plays in step with whichever camera
  you're watching.
- HEVC is remuxed without re‑encoding (fast). Tick **H.264** to transcode for browsers
  that can't play HEVC (Firefox, some Linux Chrome builds).
- **Timeline** under the video: engaged spans, disengagements (red), alerts (amber),
  lane changes (blue). Click to seek, hover for details.
- **Plots** (uPlot): every numeric/bool/enum field of every message, named like
  PlotJuggler (`/carState/vEgo`). Search, click or drag into a plot, stack plots, drag to
  zoom (all plots zoom together), double‑click to reset, click to seek the video. Engaged
  time is shaded, disengagements are dashed red lines, enums show their names.
- **Layouts**: Overview, Lateral, Torque tuning, Longitudinal, Lead/radar, Driver
  monitoring, Device health. Signals that don't exist on your version/fork are skipped.
- Hovering a plot shows the exact recorded value at the cursor's time, at any zoom.
- **Derived signals** (ƒ): e.g. `a - b`, `abs(a) * 2.237`, `da` (derivative of a).
- **Units**: m/s speed fields shown in mph, km/h or m/s.
- **Map** (Leaflet/OSM) colored by engagement, car marker follows the video.
- **Events** list: engage, disengage with cause (brake / gas / steering / cruise off) and
  the alert shown just before, alerts, lane changes.
- **Clip export** (I / O keys or buttons) of the main camera, or all shown cameras side by side in one MP4, and **CSV export** of plotted signals over the
  zoomed range at 20 Hz.

Keys: `space` play/pause · `←/→` ±5 s (shift ±30 s) · `,` `.` one frame · `i` / `o` clip in/out · `1`–`4` toggle cameras · `t` theater.

## Vehicle data from raw CAN

openpilot records every CAN frame in the logs. opdash decodes them with a **DBC** (CAN
database) from [commaai/opendbc](https://github.com/commaai/opendbc), copied from your device
so it matches the opendbc version you run (downloaded from GitHub's `opendbc/dbc/` if the
device is offline), which names far more than openpilot uses:
engine RPM, coolant temp, battery voltage, tire pressures, gear, doors/belts, pedal, etc.

- **Device tab → CAN database**: *Auto-detect* scores every DBC against the addresses the
  car actually sends and picks the best match; or choose one yourself.
- Put your own `.dbc` files in `opdash-data\dbc\custom\`; they're merged on top
  (e.g. a radar DBC you're reverse engineering).
- In a drive: **Vehicle** tab lists every decoded signal with its value at the playhead
  (click to plot; tick *unknown msgs* to see bytes of messages the DBC doesn't know).
  **Layouts → Vehicle health** plots RPM, coolant, battery, tires, gear, pedal when present.
- Signals are named `/can/<bus>/<MESSAGE>/<SIGNAL>`; stored only where values change, so
  slow signals cost almost nothing. Applies to drives parsed after the change: Info tab →
  Clear cache, then parse again. qlog has CAN at a reduced rate; rlog has every frame.

## How it works

| Piece | Where |
|---|---|
| Device paths | segments in `/data/media/0/realdata/<route>--<n>/` (`qlog`/`rlog` `.zst` or `.bz2`, `qcamera.ts`, `f/e/dcamera.hevc`); params in `/data/params/d/` |
| Transfer | `tar` streamed over `ssh` — no rsync needed on either side; files still being written (`.lock`) are skipped |
| Log schema | copied from the device's own checkout (`/data/openpilot/**/*.capnp`), so forks and new versions parse correctly |
| Parsing | pycapnp → flattened per‑message columns → `<route>\.opdash\<qlog|rlog>\data.bin + index.json` (memory‑mapped) |
| Video | raw HEVC piped into ffmpeg at 20 fps → MP4 (`hvc1` tag); qcamera via the concat demuxer; a JSON sidecar maps segments to video offsets |

Settings live in `--data-dir` (default `~/.opdash`); drives live in the storage folder. `--host 0.0.0.0` lets you open it
from a phone or tablet on your network (no auth — only do this on a trusted LAN).

## If logs don't parse

- `pip install pycapnp` must succeed (wheels exist for most platforms).
- The schema is fetched from the device on first sync. If the device is offline, copy the
  `cereal` folder (with its `include/`) from an openpilot checkout matching your version
  into `~/.opdash/schema/cereal/`.
- rlog parsing is much heavier than qlog (every message at full rate); start with qlog.

## Notes

- comma is building a similar all‑in‑one web tool ("ycpe", draft PR #39183) that merges
  connect, PlotJuggler, JotPluggler and cabana; the current plotter on master is
  JotPluggler. opdash is independent and runs fully local.
- uPlot and Leaflet are downloaded once into `~/.opdash/vendor` so the UI works offline
  afterwards. Map tiles still need internet.

## Ideas for later

A cabana‑style bit view for reverse engineering unknown CAN messages, lateral tracking
error and torque‑curve scatter plots, per‑drive notes/tags, and remote sync through the
comma prime SSH proxy (works today if you set a Host alias with a ProxyCommand in
`~/.ssh/config`).

## System check

On every start opdash checks that what it needs is installed and prints the result in its
window: Python 3.10+, the Python libraries in `requirements.txt`, and the programs **ffmpeg**
/ **ffprobe** (video) and **ssh** (syncing from the comma). A missing required library stops it
with the `pip install` command to run; a missing program only disables the features that need
it, and the app shows a banner with the fix. Run just the check with:

```
python -m opdash --check
```

## Your data stays out of git

`opdash-data` (drives, parsed logs, videos, and `config.json` with your comma account token)
lives outside this folder and is listed in `.gitignore`. Don't commit it.
