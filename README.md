# Video Dehydrator 2

**Video Dehydrator 2** is a headless video-library optimizer for macOS on Apple Silicon and for Linux. It scans media folders (typically on a NAS mounted over NFS), finds files that are larger than they need to be, re-encodes them with ffmpeg (Apple VideoToolbox or NVIDIA NVENC hardware, or CPU x265/x264), checks the result with structural checks and **VMAF**, and only then replaces the original. Every replacement is **non-destructive**: the original is moved into a hidden `.vd-originals/` folder next to the file, so any swap can be undone.

A small local web UI (`vd-web`) shows candidates, folders, the encode queue, review comparisons, history, and settings. Three independent processes share one SQLite database:

| Process | Role |
| --- | --- |
| `vd-scan` | Walks the media roots, probes files with `ffprobe`, and records a verdict for each file in the `files` / `decisions` tables. Read-only with respect to media. |
| `vd-encode --daemon` | Always-on sustain daemon. Keeps the encode queue topped up (rolling auto-queue), encodes jobs, runs quality checks, and performs approved swaps. |
| `vd-web` | Web UI and JSON API. Displays state and records your intent (queue, approve, reject, settings, pause/resume). It does not run encodes. |

## Credits and origin

Video Dehydrator 2 was inspired by the original Windows **Video Dehydrator** app created by Jason Miller's brother: [Original Video Dehydrator](https://github.com/philipvern-dot/video-dehydrator).

The original app introduced the core idea and much of the decision logic that this project carries forward: walking a library, comparing each file's size per hour against a resolution-scaled budget, classifying files as bloated or shrinkable, and shrinking them while keeping the originals recoverable. Several parts of this codebase are direct descendants of that design (for example the budget anchors, the bloat decision ladder, and the list of scanned video extensions, which are noted in the source as coming from the original `Engine.ps1`).

Video Dehydrator 2 is a separate reimplementation: headless background services, a browser UI, VMAF-based quality gating, and a rolling auto-queue.

## Architecture at a glance

```mermaid
flowchart LR
    NAS[(Media roots<br/>local disk or NFS)]
    subgraph Host["macOS or Linux host"]
        SCAN["vd-scan<br/>(scheduled discovery)"]
        DB[("vd.db<br/>SQLite, WAL")]
        ENC["vd-encode --daemon<br/>(sustain daemon)"]
        WEB["vd-web<br/>(UI + JSON API)"]
        CFG["config.toml"]
        FLAGS["work/worker-paused<br/>work/job-cancel/cancel-&lt;id&gt;"]
        STAGE["staging dir<br/>(local SSD)"]
    end
    BROWSER([Browser])

    NAS -- "read-only walk + ffprobe" --> SCAN
    SCAN -- "files, decisions, scan_status" --> DB
    DB -- "eligible files" --> ENC
    ENC -- "jobs, encode_status, events" --> DB
    ENC -- "staged encodes" --> STAGE
    ENC -- "swap: original to .vd-originals/" --> NAS
    BROWSER <--> WEB
    WEB -- "reads state" --> DB
    WEB -- "queue / approve / settings" --> DB
    WEB -- "writes" --> CFG
    WEB -- "writes flags" --> FLAGS
    FLAGS -- "polled ~1 s" --> ENC
    CFG -- "hot-reload on change" --> ENC
    WEB -. "Scan Now starts a scan" .-> SCAN
```

Control flows through shared state, not through one process supervising another:

- `vd-scan` only updates the database. It never queues or encodes.
- `vd-encode --daemon` owns queue depth and the whole encode lifecycle. It reads `files`, tops `jobs` up to the configured watermark, and claims jobs by priority.
- `vd-web` is request-driven. It reads the database, writes queue and review decisions, saves `config.toml`, and writes small flag files that the daemon polls. It never spawns or kills `vd-encode`.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for details.

## Features

- **Budget-based candidate discovery.** Each file's size per hour is compared with a budget scaled by picture size and a per-resolution budget pick. Verdicts include `bloated`, `shrink`, `lean`, `within`, `dv`, and others.
- **Smart `auto` preset.** Short-sample pre-analysis tries a small ladder of encoders and quality settings and picks the first that meets the VMAF floor and the minimum savings. If none does, the file is marked `skipped_optimal`.
- **3-band VMAF swap policy.** High-quality encodes can be swapped automatically, borderline ones wait for manual review, and poor ones fail the check.
- **Visual review.** Four frame-exact before/after PNG pairs (worst, p25, p50, p75) and on-demand 10-second side-by-side preview clips.
- **Safe swap and undo.** Originals go to `.vd-originals/`; Undo Swap restores them. Folder writability is probed before any swap.
- **Audio and subtitle policies.** Heavy Audio badges, optional language filtering, optional compression of heavy audio to AAC, and a per-job track decision modal.
- **Rolling auto-queue** with safety gates: potential savings %, pending-review limit, workspace free space, writable folders, HDR/Dolby Vision hold, settle time, and prior-attempt history.

## Platform Support & Roadmap

- **macOS on Apple Silicon:** encoding uses the hardware `hevc_videotoolbox` / `h264_videotoolbox` encoders by default, with CPU `libx265` / `libx264` as fallback. Services run under `launchd`.
- **Linux (distro-agnostic):** encoding uses NVIDIA NVENC (`hevc_nvenc` 10-bit / `h264_nvenc`) when a working NVIDIA GPU is detected, otherwise CPU `libx265` / `libx264`. Services run under `systemd`.
- **Planned next:** VAAPI and QSV hardware presets, and **Windows** support.
- The core requirements are Python 3.11+ and `ffmpeg`/`ffprobe` with `libvmaf`; systems without VideoToolbox can use the CPU encoders.

## Prerequisites

- macOS on Apple Silicon (VideoToolbox HEVC/H.264 hardware encoding; the code also uses `ioreg` for power telemetry), or a Linux distribution (telemetry comes from `/sys/class/hwmon` and, if present, `nvidia-smi`).
- `python3` 3.11 or newer (configuration is read with the standard-library `tomllib`). The Homebrew path `/opt/homebrew/bin/python3` is assumed by the LaunchDaemon templates.
- `ffmpeg` and `ffprobe` configured in `[paths]`, placed in `<repo>/tools/`, or on `PATH`, built with:
  - `libvmaf` (quality scoring),
  - `hevc_videotoolbox` and `h264_videotoolbox` (macOS) or `hevc_nvenc` and `h264_nvenc` (optional, NVIDIA GPUs),
  - `libx265` and `libx264`,
  - ideally Apple AudioToolbox AAC (`aac_at`); the native `aac` encoder is used as a fallback.
- Optional on macOS: `smctemp` (Homebrew) for CPU/GPU temperatures in the dashboard.

Many Linux distributions ship an `ffmpeg` without `libvmaf`. Put a static build that includes `libvmaf` (for example the `linux64-gpl` archives from [BtbN/FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds/releases)) at `tools/ffmpeg` and `tools/ffprobe`; it is picked up automatically and the system `ffmpeg` is left alone. For NVENC, choose a build whose NVENC API your NVIDIA driver supports.
- Media roots readable by the service user. Swaps additionally need write access to the containing folder (see [docs/OPERATIONS.md](docs/OPERATIONS.md) for NFS notes).

Check your ffmpeg build:

```bash
ffmpeg -hide_banner -filters | grep libvmaf
ffmpeg -hide_banner -encoders | grep -E 'videotoolbox|nvenc|libx265|libx264|aac_at'
```

## Quick Install (macOS / Apple Silicon and Linux)

From a checkout of this repository, run the installer:

```bash
git clone https://github.com/jasonpmiller-droid/video-dehydrator-2.git ~/vd
cd ~/vd
./scripts/install.sh
```

`scripts/install.sh` checks macOS and Apple Silicon, checks for Homebrew, `python3` 3.11+, `ffmpeg`/`ffprobe`, the `libvmaf` filter, and the `hevc_videotoolbox` encoder (and offers `brew install python ffmpeg` if something is missing). It then asks for your media root folder(s), staging directory (default `<repo>/work`), dashboard port (default `8090`), and daily scan time (default `03:00`), and writes `config.toml` from `config.toml.example` with comments preserved. An existing `config.toml` is never replaced unless you agree, and it is backed up to `config.toml.bak` first.

Finally it asks how the background services should run:

| Choice | What it does |
| --- | --- |
| **Run as current user (Requires login)** | Renders `com.videodehydrator.vd-{web,scan,encode}.plist` (without `UserName`) and offers to install them into `~/Library/LaunchAgents/` and load them with `launchctl bootstrap gui/$(id -u)`. No `sudo`. The services run only while you are logged in. |
| **Run as system service (Requires privileged installation)** | Renders the same plists with `<key>UserName</key>` set to your user into `launchd/generated/system/`, then offers to install them into `/Library/LaunchDaemons/` with `sudo` (`sudo install -m 644 -o root -g wheel ...` and `sudo launchctl bootstrap system ...`), or prints those commands so you can run them yourself. Starts at boot, even with nobody logged in. |
| **Skip service setup (run manually in foreground)** | Prints the foreground commands for `bin/vd-scan`, `bin/vd-web`, and `bin/vd-encode --daemon`. |

Useful options: `--help`, `--dry-run` (renders into `launchd/generated/` without changing `config.toml` or `launchd`), `--mode user|system|manual`, `--roots`, `--staging`, `--port`, `--scan-time`, and `--yes` for non-interactive runs. Rendered plists in `launchd/generated/` are git-ignored.

On Linux the same installer checks `python3` 3.11+, `ffmpeg`/`ffprobe` (preferring `tools/`), `libvmaf`, and the available encoders, and prints `apt`/`dnf`/`pacman` hints if something is missing. Its service choices use `systemd`:

| Choice | What it does |
| --- | --- |
| **Run as current user (Requires login / systemd linger)** | Writes `vd-web.service`, `vd-encode.service`, `vd-scan.service`, and `vd-scan.timer` into `~/.config/systemd/user/` and offers `systemctl --user enable --now vd-web vd-encode vd-scan.timer`. No `sudo`. It also checks whether linger is enabled. |
| **Run as system service (Requires privileged installation)** | Renders the same units with `User=<you>` into `systemd/generated/system/` and offers `sudo install` into `/etc/systemd/system/` plus `sudo systemctl enable --now ...`, or prints those commands. |
| **Skip service setup (run manually in foreground)** | Prints the foreground commands. |

On macOS, if your media lives on a network share or in a protected folder, grant **Full Disk Access** to the services (see [docs/OPERATIONS.md](docs/OPERATIONS.md)).

### Manual install

## Quickstart

1. Put the project in `/Users/<USER>/vd` (the scripts locate their home relative to `bin/`, so another location works if you adjust the templates).

2. Create your configuration:

   ```bash
   cd /Users/<USER>/vd
   cp config.toml.example config.toml
   ```

   Edit `config.toml`: set `[scan] roots`, `[paths] db`, and `[encode] staging_dir`. Keep `vd.db` and the staging directory on local disk, not on NFS.

3. Try a manual scan (read-only on media):

   ```bash
   bin/vd-scan --config config.toml
   ```

4. Start the web UI in the foreground to look around:

   ```bash
   bin/vd-web --config config.toml
   ```

   Open `http://localhost:8090` (or the configured `[web] port`).

5. Install the three LaunchDaemons (macOS) or the systemd units (Linux) so scanning, encoding, and the UI start at boot. See [docs/OPERATIONS.md](docs/OPERATIONS.md).

6. Leave **Enable rolling auto-queue** off until you have used **Preview Auto-Queue** in Settings and are happy with what it would pick.

## Documentation

| Document | Contents |
| --- | --- |
| [AGENTS.md](AGENTS.md) | Orientation for AI coding agents: layout, invariants, safety rules, safe testing. |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | The three-process design, control files, SQLite schema, locking, priorities, HTTP API. |
| [docs/ENCODING-AND-QUALITY.md](docs/ENCODING-AND-QUALITY.md) | Budgets and verdicts, `auto` pre-analysis, encoders, worker pool, VMAF policy, review, swap and undo, audio policies. |
| [docs/AUTO-QUEUE.md](docs/AUTO-QUEUE.md) | Rolling buffer, global gates, per-file filters, preview, priorities. |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | Full `config.toml` reference. |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | LaunchDaemons and systemd units, permissions, backups, logs, maintenance, troubleshooting. |

Example files: [`config.toml.example`](config.toml.example), [`launchd/`](launchd/), and [`systemd/`](systemd/).

## Screenshots

These screenshots use a synthetic demo library of open-source Blender films. No personal media is shown.

### Candidates

![Candidates tab, sorted by potential savings percent](docs/screenshots/candidates.png)

### Encoding and review

![Encoding tab with the active worker, queue, and awaiting-review jobs](docs/screenshots/encoding.png)

### Settings

![Settings tab showing the 3-band VMAF swap policy, rolling auto-queue, and the floating Save settings bar](docs/screenshots/settings.png)

## License

Video Dehydrator 2 is released under the [MIT License](LICENSE).
