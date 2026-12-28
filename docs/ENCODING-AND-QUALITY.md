# Encoding and Quality

This document describes how Video Dehydrator 2 decides which files are candidates, how it chooses an encoder, how it checks quality, and how it replaces and restores originals.

## 1. Budget and verdict model (scan)

The scanner estimates how large a file "should" be for its picture size.

- **Scale.** `scale = (width × height) / (1920 × 1080)`.
- **Anchors.** Each file is matched to the nearest anchor by pixel count: `2160` (3840×2160), `1080` (1920×1080), `720` (1280×720), `480` (720×480).
- **Budget picks.** Each anchor has a pick that multiplies the budget: `half` (0.5), `recommended` (1.0), `plus` (1.5), `double` (2.0). Configured as `budget.picks`, for example `2160=recommended;1080=recommended;720=recommended;480=recommended`.
- **Reference values for 1080p** (module constants used by the scan): target 3000 kbps, budget 2.0 GiB/h for codecs that are not already efficient, and 3.0 GiB/h for already-efficient codecs (HEVC/H.265, AV1). The minimum target is 200 kbps.
- **GiB/h** is `size_bytes / duration` expressed in GiB per hour.

> Note: `[budget] target_kbps`, `budget_gibph`, and `budget_hevc_gibph` are stored and used for the budget table shown in the UI (`/api/budget`), but the scan verdicts currently use the constants above. Changing the picks does change verdicts.

### Verdicts

| Verdict | Meaning |
| --- | --- |
| `bloated` | Over the budget for this picture size, and the picture bitrate is above the target. |
| `shrink` | Under the budget line, but the picture is still above the target rate, so a new file should be smaller. |
| `lean` | Under the budget for this picture size. |
| `within` | Over the budget, but the picture is already within the target bitrate; the extra size is audio or other tracks. Also used for files already processed by this tool (see below). |
| `dv` | Dolby Vision; left alone by the scan verdict. |
| `nodur` | Duration (or size per hour) could not be read. |
| `nopicture` | Picture size could not be read. |
| `novideo` | No video picture (for example audio-only files). |

Only `bloated` and `shrink` are candidates for encoding and for auto-queue.

### `algo_version` stamping

`encode.algo_version` (default 1) identifies the encoding algorithm generation.

- Output files carry metadata `VD_ALGO=v<algo_version>`, `VD_PRESET`, and `VD_QUALITY`.
- When a swap completes, an `analysis_stamps` row with verdict `encoded` is recorded for the new file. When `auto` pre-analysis finds no acceptable preset, or a full encode passes every structural, decode, and VMAF check but saves less than `min_save_pct` (including an output that is not smaller), the job ends as `skipped_optimal` (shown as **Skipped** in History) and a stamp with verdict `optimal` is recorded.
- On scan, a file whose `VD_ALGO` tag is at least the current `algo_version` is marked `within` ("Already processed") and stamped.
- Auto-queue skips unchanged files stamped `encoded` or `optimal` at the current or a newer `algo_version`.
- Raising `algo_version` makes previously stamped files eligible again.

## 2. Presets and Stage 2 `auto` pre-analysis

Supported presets: `auto`, `vt_h265_10bit`, `vt_h264`, `nvenc_h265_10bit`, `nvenc_h264`, `x265_10bit`, `x264`. The dashboard lists only the presets detected on the current host.

| Preset | Encoder | Notes |
| --- | --- | --- |
| `vt_h265_10bit` | `hevc_videotoolbox`, `main10`, `p010le`, `hvc1` tag | Quality `-q:v` from `vt_h265_q` (default 65). |
| `vt_h264` | `h264_videotoolbox` | Quality `-q:v` from `vt_h264_q` (default 65). |
| `nvenc_h265_10bit` | `hevc_nvenc`, `main10`, `p010le`, `hvc1` tag | VBR constant quality `-cq` from `nvenc_hevc_cq` (default 24), `-b:v 0`, preset `p6`, `qres` multipass, spatial and temporal AQ. |
| `nvenc_h264` | `h264_nvenc`, `yuv420p` | VBR constant quality `-cq` from `nvenc_h264_cq` (default 22), `-b:v 0`, preset `p6`, spatial and temporal AQ. |
| `x265_10bit` | `libx265`, `yuv420p10le` | CRF `x265_crf` (default 19), speed `x265_preset` (default `slow`), optional tune `grain` or `animation`. |
| `x264` | `libx264`, `yuv420p` | CRF `x264_crf` (default 22), speed `x264_preset` (default `medium`), optional tune `film`, `animation`, `grain`, `fastdecode`. |

All encodes keep source timestamps (`-fps_mode passthrough` with a 90 kHz encoder time base), copy color metadata, chapters, attachments, and container metadata.

### `auto` ladder

When the job preset is `auto` (the default), the job first runs Stage 2 pre-analysis:

1. Extract sample clips by stream copy: three 10-second clips at 20%, 50%, and 80% of the duration for files of 60 seconds or longer; one shorter clip for short files.
2. Estimate the video and non-video portions of the file from the sample sizes.
3. Try candidates in order, scoring each on the samples with VMAF:
   1. Hardware HEVC 10-bit: VideoToolbox `q=55` on macOS, or NVENC `cq=26` on other hosts with a working NVIDIA encoder. Skipped when no hardware encoder is available.
   2. A higher-quality hardware retry (VideoToolbox `q=65` or NVENC `cq=22`) — only if step 1 failed the VMAF floor.
   3. CPU `x265_10bit`, `crf=21`, `medium`.
   4. CPU `x264`, `crf=21`, `medium`.
4. A trial passes if sample VMAF mean ≥ `vmaf_min_mean`, P5 ≥ `vmaf_min_p5`, and predicted savings ≥ `min_save_pct`. The first passing trial wins and its preset and quality are used for the full encode.
5. If no trial passes, the job ends as `skipped_optimal` with a message naming the best trial, and the file is stamped `optimal`.

## 3. Worker pool

- `max_workers` (1–4, default 2): job slots. Slots overlap analysis, checks, and VMAF.
- `max_hw_encodes` (1–4, default 1): simultaneous hardware encodes (VideoToolbox, NVENC). The legacy `max_vt_encodes` key is still accepted.
- `max_cpu_encodes` (1–4, default 1): simultaneous x265/x264 encodes.
- A job waiting for an encoder slot shows stage `waiting_hw` or `waiting_cpu`.
- Pool sizes are read when the daemon starts; changing them requires restarting the daemon.
- `stall_timeout_sec` (default 600): an encode that makes no progress for this long is stopped.

## 4. Post-encode checks

After encoding, the output must pass:

- **Structural checks:** duration within tolerance (max of 2 s or 0.2% of duration), resolution unchanged, expected audio and subtitle track counts, chapter count, color metadata unchanged, and savings of at least `min_save_pct` (default 15%).
- **Full decode check:** the output is decoded end to end and must produce no decode errors.
- **VMAF:** `vmaf_samples` windows (default 6) of `vmaf_sample_sec` seconds (default 10), spread between 10% and 90% of the duration, scored with `libvmaf`. The engine aligns the source and output in time before scoring. It records mean, P5, minimum, and the worst timestamp.

A quality or structural failure marks the job `failed_check`. For `failed_check`, a 10-second side-by-side preview around the worst frame is kept for inspection, and the large staged encode is deleted.

If the output passes every structural and decode check and the VMAF fail floors, and the only miss is savings below `min_save_pct` (or the output is not smaller), the job is not treated as a failure. It ends as `skipped_optimal`, shown as **Skipped** in History, the file is stamped `optimal` in `analysis_stamps`, and the staged encode is deleted. Like a Stage 2 `optimal` result, this means the algorithm decided the file is not worth replacing.

## 5. 3-band VMAF swap policy

`classify_vmaf_band()` sorts a finished encode into one of three bands.

| Band | Condition (defaults) | Result |
| --- | --- | --- |
| **Auto-Fail** | mean < `vmaf_min_mean` (93.0) **or** P5 < `vmaf_min_p5` (89.0) | Job becomes `failed_check`. |
| **Auto-Approve** | `auto_approve_enabled` is on, mean ≥ `vmaf_auto_mean` (96.0) **and** P5 ≥ `vmaf_auto_p5` (93.0) | Swapped automatically. |
| **Manual Review** | Everything in between, or auto-approve disabled, or VMAF scores unavailable | Job becomes `awaiting_review`. |

**What P5 means.** P5 is the 5th percentile of the per-frame VMAF scores: 5% of frames scored below it and 95% scored at or above it. It catches short bad stretches that a mean score would hide.

Rules and safeguards:

- Auto-approve thresholds are kept at or above the fail floor when configuration is loaded, and the Settings save rejects an Auto-Approve threshold below the corresponding fail floor.
- With `auto_approve_enabled = false`, every encode that passes the fail floor waits for manual review.
- **Read-only fallback.** Before auto-swapping, the destination folder (and `.vd-originals/` if present) is probed for writability. If it is read-only, for example over NFS, the job stays in `awaiting_review` with the note "Auto-approve skipped (folder read-only over NFS) — awaiting manual swap", so the staged encode is not lost. Permission or I/O errors during the swap likewise fall back to `awaiting_review`.

## 6. Review: comparison frames and preview clips

- **Frame-exact comparison PNGs.** Four before/after pairs are extracted into the job's staging folder: `worst` (the lowest-VMAF timestamp), `p25`, `p50`, and `p75`. The "after" frame is shifted by the detected sync offset so the same source frame is compared. The UI shows them side by side in the comparison modal.
- **10-second preview clips.** On request, the UI generates a synced 10-second side-by-side MP4 (original on the left, new encode on the right, H.264/AAC) starting at a chosen timestamp, such as the worst frame or one of the percentile slots.
- **Awaiting Review rows.** Mean and P5 pills are colored against the Auto-Approve thresholds: yellow in the manual-review band, green only when they meet Auto-Approve, and red below the fail floor. A yellow reason badge next to the preset names what kept the job out of auto-approve, for example `Review: Mean < 96, P5 < 93`, `Review: read-only folder`, or `Review: auto-approve off`.
- **Approve & Swap in the comparison modal.** The button shows `Swapping…`, then an inline green `Approved & swapped ✓` for about a second, and then the modal closes. If the swap fails, the error is shown inline in the modal instead.

From review you can **Approve** (swap), **Reject** (delete the staged encode; optionally skip the file), or **Re-queue** with another preset.

## 7. Non-destructive swap and undo

### Swap

1. Allowed from `awaiting_review` (also `validating` or `running` internally). The original and the staged encode must exist, and the staged file must be non-empty.
2. Probe writability of the destination folder and of `.vd-originals/` if it exists. If not writable, raise an error and leave everything unchanged.
3. Copy the staged encode to a hidden temp file in the destination folder (`.vd-tmp.<job>.<name>`) and verify its size.
4. Create `<folder>/.vd-originals/` and move the original there. If a backup with that name already exists, the job id is added to the backup name.
5. Atomically rename the temp file into place. The output is always `.mkv`: an original `.mkv` keeps its name; other extensions are replaced by `.mkv`.
6. If anything fails after the original was moved, the original is moved back.
7. Record the job as `completed`, refresh the `files` row, register the backup in `originals_backups`, stamp the new file `encoded`, and log an event.

### Undo Swap

For a `completed` job whose backup still exists: move the swapped file aside, move the backup back to the original path, remove the swapped file, mark the job `reverted`, and update the `files` row.

### Reclaiming space

Backups stay until you delete them. The History tab can delete the backup of one job or purge reclaimable `.vd-originals` backups after a dry-run preview and confirmation. After a backup is deleted, Undo Swap is no longer possible for that file.

## 8. Audio, subtitles, and track decisions

### Heavy Audio badges

A file gets a **Heavy Audio** badge when any of these is true:

- it has a lossless or high-bitrate legacy audio codec: PCM, FLAC, TrueHD, MLP, or DTS;
- it has 3 or more audio tracks;
- the non-video share of the file (estimated from size and video bitrate) is at least the threshold for its resolution tier.

Sliding-scale thresholds (defaults in `config.py`):

| Tier | Height | Default threshold |
| --- | --- | --- |
| SD | ≤ 576 | 25% |
| 720p | ≤ 720 | 20% |
| 1080p | ≤ 1440 | 15% |
| 4K | > 1440 | 10% |

Thresholds are clamped to 5–80.

### Global policies

| Setting | Effect |
| --- | --- |
| `audio_filter_languages` | Drop audio tracks whose language is not in `keep_languages`. The first/default audio track is always kept. |
| `sub_filter_languages` | Drop subtitle tracks whose language is not in `keep_languages`. Default and forced subtitles are kept. |
| `keep_languages` | Comma-separated codes, default `eng,spa,und` (`und` = untagged). |
| `audio_compress_heavy` | Re-encode heavy audio (lossless codecs, or above `audio_heavy_kbps`) to AAC. Other audio is copied. |
| `audio_aac_stereo_kbps`, `audio_aac_surround_kbps` | AAC targets for stereo and surround tracks. |

AAC encoding uses Apple AudioToolbox (`aac_at`) when the ffmpeg build provides it, otherwise the native `aac` encoder.

With all policies off, audio and subtitles are copied unchanged.

### Per-job Track Decision Modal

When queueing or re-queueing a single file, the UI can open a track modal listing each audio and subtitle track (from `/api/probe-tracks`). You can choose per audio track **copy**, **re-encode to AAC** (with a bitrate), or **drop**, and per subtitle track **keep** or **drop**. At least one audio track must be kept. The choice is validated and stored on the job as `audio_plan_json`, and its summary is shown as a badge.

> Implementation note: the stored per-job plan is passed to `auto` pre-analysis (so the savings prediction accounts for it), but the full-file encode currently builds its audio/subtitle mapping from the global policies only. Treat per-job plans as not yet applied to the final output until this is changed.

Auto-queue never picks files with a Heavy Audio badge or with more than one audio track, because those may need a track decision. See [AUTO-QUEUE.md](AUTO-QUEUE.md).
