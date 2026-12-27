# Configuration Reference

All settings live in `config.toml` in the project root. Start from [`config.toml.example`](../config.toml.example). The Settings tab in the web UI reads and writes the same file; saving keeps the previous version as `config.toml.bak`.

`vd-encode --daemon` reloads `config.toml` when the file changes. Worker-pool sizes are the exception and need a daemon restart. Budget changes apply on the next scan.

Defaults below are the code defaults from `lib/vd/config.py` unless noted. "UI" names are the labels in Settings.

## `[paths]`

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `db` | string | `<project>/vd.db` | SQLite database. Keep it on local disk, not NFS. |
| `ffmpeg` | string | auto-detected | Path to ffmpeg (must include `libvmaf`). If unset or not executable, `<repo>/tools/ffmpeg`, then `PATH`, then `/opt/homebrew/bin/ffmpeg` are tried. |
| `ffprobe` | string | auto-detected | Path to ffprobe, found the same way as `ffmpeg`. |
| `handbrake` | string | `""` | Legacy; HandBrake is not used by the current ffmpeg-based engine. |

## `[web]`

| Key | Type | Default | Description |
| --- | --- | --- | --- |
| `host` | string | `0.0.0.0` | Bind address for `vd-web`. Use `0.0.0.0` to reach it from other machines on your LAN. The UI has no authentication, so only expose it on a trusted network. |
| `port` | integer | `8090` | TCP port. |

`--host` and `--port` override these.

## `[scan]`

| Key | Type | Default | UI | Description |
| --- | --- | --- | --- | --- |
| `roots` | list of strings | `[]` | Media roots | Folders the scanner walks. Each must exist on this host; NFS mounts are fine. |
| `ignore_dirs` | list of strings | `[]` | Ignore folders | Folders the scanner prunes. A bare name matches any folder with that name; an entry containing `/` is relative to a root or absolute. Hidden folders are always skipped. |
| `limit` | integer | `0` | — | Stop after N `bloated`/`shrink` files per root. 0 = no limit. |
| `interval_hours` | number | `0` | Scan interval (hours) | Stored only. It does not change the scheduled scan, which is set by `StartCalendarInterval` in the scan LaunchDaemon or `OnCalendar` in `vd-scan.timer`. |
| `probe_timeout_sec` | number | `30` | — | Kill an `ffprobe` call after this many seconds (NFS hang protection). |
| `dir_timeout_sec` | number | `60` | — | Kill a directory listing after this many seconds. |
| `purge_deleted_days` | integer | `30` | Purge deleted after (days) | Days to keep database rows for files that disappeared before the scanner removes them. 0 = never purge automatically. Never deletes media. |

## `[budget]`

| Key | Type | Default | UI | Description |
| --- | --- | --- | --- | --- |
| `picks` | string | all `recommended` | Budget picks | Per-anchor pick: `half` (0.5x), `recommended` (1.0x), `plus` (1.5x), `double` (2.0x). Format `2160=recommended;1080=recommended;720=recommended;480=recommended`. |
| `target_kbps` | integer | `3000` | Target kbps (1080p) | Reference bitrate for 1080p used by the displayed budget table. |
| `budget_gibph` | float | `2.0` | Budget GiB/h (1080p) | Size budget for 1080p, codecs not already efficient, used by the displayed budget table. |
| `budget_hevc_gibph` | float | `3.0` | Budget HEVC/AV1 GiB/h (1080p) | Size budget for 1080p, already-efficient codecs, used by the displayed budget table. |

The scan verdict ladder currently uses built-in reference values (3000 kbps, 2.0 GiB/h, 3.0 GiB/h) together with `picks`. See [ENCODING-AND-QUALITY.md](ENCODING-AND-QUALITY.md).

## `[encode]`

### Preset and quality

| Key | Type | Default | UI | Description |
| --- | --- | --- | --- | --- |
| `default_preset` | string | `vt_h265_10bit` on macOS with VideoToolbox, otherwise `auto` (example config uses `auto`) | Default preset | One of `auto`, `vt_h265_10bit`, `vt_h264`, `nvenc_h265_10bit`, `nvenc_h264`, `x265_10bit`, `x264`. Invalid values fall back to the host default. |
| `algo_version` | integer ≥ 1 | `1` | (badge) | Algorithm generation used for stamps and output metadata. |
| `vt_h265_q` | integer | `65` | VT H.265 quality (-q:v) | VideoToolbox HEVC quality, 1–100 in the UI. Higher keeps more detail and usually makes a larger file. |
| `vt_h264_q` | integer | `65` | VT H.264 quality (-q:v) | VideoToolbox H.264 quality. |
| `nvenc_hevc_cq` | integer | `24` | NVENC H.265 CQ (-cq) | NVENC HEVC constant quality, 1–51. Lower is higher quality and a larger file. |
| `nvenc_h264_cq` | integer | `22` | NVENC H.264 CQ (-cq) | NVENC H.264 constant quality, 1–51. |
| `x265_crf` | integer | `19` | x265 CRF | Lower is higher quality and a larger file. |
| `x265_preset` | string | `slow` | x265 preset | Speed versus compression. |
| `x265_tune` | string | `""` | x265 tune | `""`, `grain`, or `animation`. |
| `x264_crf` | integer | `22` | x264 CRF | Lower is higher quality and a larger file. |
| `x264_preset` | string | `medium` | x264 preset | Speed versus compression. |
| `x264_tune` | string | `""` | x264 tune | `""`, `film`, `animation`, `grain`, or `fastdecode`. |

### VMAF and swap policy

| Key | Type | Default | Range | UI | Description |
| --- | --- | --- | --- | --- | --- |
| `auto_approve_enabled` | bool | `true` | | Auto-approve high-VMAF encodes | Swap Auto-Approve band encodes automatically. If absent, derived from the legacy `review_before_swap` (true meant always manual review). |
| `review_before_swap` | bool | `true` | | — | Legacy; only used to derive `auto_approve_enabled` for older configs. |
| `vmaf_auto_mean` | float | `96.0` | 70–100 | Auto-Approve VMAF Mean ≥ | Auto-Approve requires mean at least this and P5 at least `vmaf_auto_p5`. |
| `vmaf_auto_p5` | float | `93.0` | 60–100 | Auto-Approve VMAF P5 ≥ | P5 is the 5th percentile of per-frame VMAF: 5% of frames scored below it, 95% at or above it. |
| `vmaf_min_mean` | float | `93.0` | 50–99.5 | Fail VMAF Mean < | Below this mean, the encode fails the quality check. |
| `vmaf_min_p5` | float | `89.0` | 40–99.5 | Fail VMAF P5 < | Below this P5, the encode fails the quality check. |
| `min_save_pct` | float | `15.0` | | Min savings (%) | Minimum size reduction required for an encode to pass, even if VMAF is high. Also used by `auto` pre-analysis. |
| `vmaf_samples` | integer | `6` | | VMAF samples | Number of sample windows across the video. |
| `vmaf_sample_sec` | integer | `10` | | VMAF sample sec | Length of each sample window. |

On load, auto-approve thresholds below the corresponding fail floor are raised to the floor.

### Staging and worker pool

| Key | Type | Default | UI | Description |
| --- | --- | --- | --- | --- |
| `staging_dir` | string | `<project>/work` | Staging directory | Where encodes are written before review or swap. Keep it on local disk. |
| `staging_cap_gb` | integer | `500` | Staging cap (GB) | Maximum space staged encodes may use. New jobs wait when the cap is reached. |
| `min_free_gb` | integer | `50` | Min free SSD (GB) | Stop starting new encodes if free space on the staging disk falls below this. |
| `stall_timeout_sec` | integer | `600` | Stall timeout (sec) | Stop an encode that makes no progress for this long. |
| `max_workers` | integer | `2` | Max concurrent jobs (pipelined) | Job slots, 1–4. Restart the daemon after changing. |
| `max_hw_encodes` | integer | `1` | Max hardware encodes | Simultaneous hardware encodes (VideoToolbox, NVENC), 1–4. Restart the daemon after changing. |
| `max_vt_encodes` | integer | `1` | — | Legacy alias of `max_hw_encodes`; ignored when `max_hw_encodes` is set. |
| `max_cpu_encodes` | integer | `1` | Max CPU encodes (x265/x264) | Simultaneous software encodes, 1–4. Restart the daemon after changing. |
| `auto_start_worker` | bool | `true` | — | Obsolete since `vd-encode` became an always-on daemon. Still accepted by the settings API. |

### Audio and subtitles

| Key | Type | Default | Range | UI | Description |
| --- | --- | --- | --- | --- | --- |
| `audio_warn_pct_sd` | integer | `25` | 5–80 | Heavy Audio warn — SD ≤576p (%) | Audio share that triggers the Heavy Audio badge for SD. |
| `audio_warn_pct_720` | integer | `20` | 5–80 | Heavy Audio warn — 720p (%) | Same for 720p. |
| `audio_warn_pct_1080` | integer | `15` | 5–80 | Heavy Audio warn — 1080p (%) | Same for 1080p. |
| `audio_warn_pct_4k` | integer | `10` | 5–80 | Heavy Audio warn — 4K (%) | Same for 4K. |
| `audio_filter_languages` | bool | `false` | | Filter audio languages | Drop audio tracks not in `keep_languages`; the first/default track is always kept. |
| `sub_filter_languages` | bool | `false` | | Filter subtitle languages | Drop subtitle tracks not in `keep_languages`; default and forced subtitles are kept. |
| `keep_languages` | string | `eng,spa,und` | | Keep languages | Comma-separated ISO codes. |
| `audio_compress_heavy` | bool | `false` | | Compress heavy audio to AAC | Re-encode lossless or high-bitrate audio to AAC. |
| `audio_heavy_kbps` | integer | `384` | 192–2000 | Heavy threshold (kbps) | Audio above this bitrate counts as heavy. |
| `audio_aac_stereo_kbps` | integer | `192` | 96–320 | Stereo AAC (kbps) | AAC target for stereo. |
| `audio_aac_surround_kbps` | integer | `384` | 192–640 | 5.1 AAC (kbps) | AAC target for surround. |

### Legacy keys

`codec`, `engine`, `parallel`, and `keep_originals` may appear in older files. The current code does not read them. Originals are always kept in `.vd-originals/` after a swap until you purge them.

## `[auto_queue]`

| Key | Type | Default | Range | UI | Description |
| --- | --- | --- | --- | --- | --- |
| `enabled` | bool | `false` | | Enable rolling auto-queue | Let the daemon keep the queue topped up. |
| `verdicts` | list | `["bloated", "shrink"]` | subset of `bloated`, `shrink` | Eligible verdicts | Which scan verdicts may be auto-queued. |
| `min_pct` | float | `30.0` | 0–99 | Min potential savings (%) | Skip files whose forecast savings are below this percent. |
| `min_gb` | float | `0.0` | 0–10000 | — | Parsed for compatibility but not applied. |
| `max_queued` | integer | `5` | 1–1000 | Queue watermark (max queued) | Top the queue up to at most this many queued jobs. |
| `max_pending_review` | integer | `10` | 0–100000 | Pending review limit | Add nothing while this many jobs (or more) are awaiting review. |
| `min_free_gb` | float | `50.0` | 0–100000 | Min workspace free space (GB) | Require at least this much free space on the staging volume. |
| `settle_minutes` | float | `15.0` | 0–100000 | File settle time (minutes) | Only pick files whose mtime is at least this old. |
| `skip_hdr` | bool | `true` | | Skip HDR / Dolby Vision | Hold Dolby Vision, HDR10, HDR10+, and HLG files for manual queueing. |
| `roots` | list | `[]` | absolute paths | Limit to scan roots | Optional subset of scan roots. |
| `preset` | string | `""` | supported presets | — | Preset for auto-queued jobs; empty uses `encode.default_preset`. |
