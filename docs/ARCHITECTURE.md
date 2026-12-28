# Architecture

Video Dehydrator 2 runs as three independent processes on one macOS or Linux host. They coordinate through one SQLite database and a few small files. No process supervises the others.

## The three processes

### `vd-scan` — discovery

- Walks each configured media root (`[scan] roots`, or `--roots`) and finds files with known video extensions: `.avi .mpg .mpeg .mp4 .mkv .m4v .wmv .mov .ts .vob .m2ts .webm .flv .divx`.
- Skips hidden files and folders (including `._*` AppleDouble files) and the folders `.vd-originals`, `.git`, `node_modules`, `@eaDir`, `@tmp`, `#recycle`, plus `[scan] ignore_dirs`.
- Probes new or changed files with `ffprobe` (hard timeout `scan.probe_timeout_sec`, default 30 s). Each directory listing runs in a helper subprocess with `scan.dir_timeout_sec` (default 60 s), so an NFS stall is killed and skipped instead of hanging the scan.
- Reuses the cached decision when size and mtime are unchanged.
- Applies the budget decision ladder (`core.bloat_decision`) and writes `files` and `decisions`.
- Records directory writability in `files.dir_writable` / `files.dir_perm_info` by probing each directory once per run.
- Recognizes files already produced by Video Dehydrator through the `VD_ALGO` metadata tag; such files get verdict `within` and an `analysis_stamps` row.
- Buffers database writes and commits them in bursts of 25 files (`COMMIT_EVERY`), using the retry helper, to reduce writer contention.
- Soft-deletes rows for files that disappeared (`files.deleted_at`), but only after a full, unlimited walk of that root with no directory errors or timeouts. Later purges rows older than `scan.purge_deleted_days`.
- Holds `scan.lock` so only one scan runs at a time, and reports live progress in `scan_status`.
- Never queues jobs and never modifies media.

CLI: `--config`, `--db`, `--roots`, `--ffprobe`, `--limit`, `--picks`, `--probe-timeout`, `--dir-timeout`.

### `vd-encode --daemon` — sustain daemon

Started by `launchd` or `systemd` at boot and kept alive. Its supervisor thread ticks about once per second and:

- reloads `config.toml` when it changes (worker-pool sizes excepted);
- watches `work/worker-paused`; while it exists the daemon claims no jobs, asks active jobs to stop cleanly, and reports `paused`;
- watches `work/worker-draining`; while it exists and the worker is not paused, the daemon claims no new jobs and lets active encodes finish (including checks, VMAF, and swap). When no jobs remain active it replaces the drain flag with `work/worker-paused`;
- watches `work/job-cancel/cancel-<id>` and stops only that active job;
- runs the rolling auto-queue top-up about every 15 seconds and right after a job finishes, when `auto_queue.enabled` is true and the daemon is not paused or draining.

Worker slots (`max_workers`, 1–4) each loop: claim the next queued job, run it through `encode.process_job()`, repeat. When nothing is queued the daemon stays up and polls about every 2.5 seconds (`listening`). If the staging cap or minimum free space is hit, it reports `paused_cap` and keeps waiting.

Other modes:

| Mode | Behavior |
| --- | --- |
| `--daemon` | Always-on listener and queue manager described above. |
| `--once` | Process the next queued job and exit. |
| `--job-id N` | Process job `N` and exit. |
| no mode | Pipelined pool that exits when the queue is empty. |

Common flags: `--config`, `--db` (override database, for testing), `--staging-dir` (override staging, for testing).

On startup the daemon reconciles jobs left `running` by a crashed worker. On a fatal error it marks its active jobs `failed` and records `encode_status.state = 'dead'`.

### `vd-web` — UI and API

- Serves a single-page UI (tabs: **Candidates**, **Folders**, **Encoding**, **History**, **Settings**) and a JSON API from Python's `ThreadingHTTPServer`.
- Reads the database for display and writes the user's intent: queue/unqueue, priority, skips, approve/reject/undo, settings, maintenance.
- Writes `config.toml` on save, keeping the previous file as `config.toml.bak`.
- Writes or removes `work/worker-paused` for Stop/Start (Encoding **Start Worker** and header **Start Encode**), writes or removes `work/worker-draining` for Finish & Stop / Keep Running, and creates `work/job-cancel/cancel-<id>` to cancel one active job. Header **Start Encode** uses the same `/api/encode/start` resume path as **Start Worker**.
- Starts `vd-scan` as a detached subprocess for **Scan Now** (refused with 409 if `scan.lock` is held).
- Runs bulk approve in a background thread inside the web process, because approving is a file swap, not an encode.
- Has no watchdog and does not start or stop `vd-encode`. The UI can be restarted or stopped without affecting scanning or encoding.

CLI: `--config`, `--host`, `--port`.

## Why `vd-web` is request-driven

The web UI is a view and a control panel. If the design were scaled out, many UI instances could exist, and none of them should be required for normal sustained operation. Keeping long-running work in `vd-encode --daemon` (and scheduled discovery in `vd-scan`) means:

- restarting the UI never interrupts encodes or queue management;
- there is exactly one owner of queue depth;
- the UI's job is limited to showing state and recording intent.

## Control flow between processes

| Channel | Writer | Reader | Purpose |
| --- | --- | --- | --- |
| `vd.db` tables `files`, `decisions`, `analysis_stamps` | `vd-scan`, and `vd-encode` after swaps | `vd-encode` (auto-queue), `vd-web` | Library inventory and verdicts. |
| `vd.db` table `jobs` | `vd-web` (manual queue, priority, cancel of queued jobs), `vd-encode` (auto-queue, claiming, progress, results) | all | The queue and job lifecycle. |
| `config.toml` | `vd-web` (Settings save) or a human | all | Settings. The daemon hot-reloads it. |
| `work/worker-paused` | `vd-web` Stop creates it, Start removes it; a completed drain also creates it | `vd-encode --daemon` (~1 s) | Persistent pause. Survives daemon restarts. Immediate Stop also cancels a drain. |
| `work/worker-draining` | `vd-web` Finish & Stop creates it; Keep Running, Start, Stop, or completion removes it | `vd-encode --daemon` (~1 s) | Stop claiming new jobs while active encodes finish, then pause. Survives daemon restarts. Pause wins if both flags exist. |
| `work/job-cancel/cancel-<id>` | `vd-web` cancel of an active job | `vd-encode --daemon` (~1 s) | Cancel one job without pausing the daemon. Removed by the daemon when the job ends, or dropped if stale. |
| `encode.lock`, `scan.lock` | the owning process | `vd-web` (to report online/running) | Single-instance locks (`fcntl.flock`). |

## SQLite schema

`db.connect()` sets `PRAGMA journal_mode = WAL`, `PRAGMA busy_timeout = 30000`, and `PRAGMA synchronous = NORMAL`, creates the base schema, and runs additive, idempotent migrations. Connections opened with `init=False` still set the busy timeout and synchronous mode.

### `files`

One row per media path.

| Column | Meaning |
| --- | --- |
| `path` (PK), `root` | Absolute path and the scan root it was found under. |
| `size_bytes`, `duration_sec`, `mtime`, `probed_at` | File facts. |
| `width`, `height`, `video_codec`, `pix_fmt`, `field_order`, `color_transfer`, `video_bitrate` | Video stream facts. |
| `audio_codecs` (JSON list), `sub_count` | Audio/subtitle summary. |
| `is_10bit`, `is_interlaced`, `is_dolby_vision`, `is_hdr10`, `is_hdr10_plus`, `is_hlg`, `already_efficient` | Flags. `already_efficient` is true for HEVC/H.265 and AV1. |
| `deleted_at` | Set when the file disappeared from a clean scan (soft delete). |
| `dir_writable`, `dir_perm_info` | Cached writability of the containing folder and a uid/gid/mode summary. |
| `manual_skip` | Set when the user explicitly skips this file (Skip, or reject-and-skip). Excludes it from Candidates and auto-queue. Manual skips are not counted in the header **Skipped** card. Older per-file `skips` rows are backfilled onto this column. |

### `decisions`

One row per path: `decision` (verdict), `reason`, `scale`, `budget_gibph`, `target_kbps`, `gibph`, `estimate_bytes`, `estimate_rough`, `decided_at`.

### `jobs`

One row per encode attempt; the same row moves through the lifecycle.

- Identity and queue: `id`, `path`, `state`, `priority` (default 0), `selected_at`, `started_at`, `finished_at`, `attempts`.
- Request: `preset`, `tune`, `audio_plan_json`, `note`.
- Execution: `encoder`, `cmd` / `command`, `stage`, `progress_pct`, `fps`, `speed`, `eta_sec`, `power_watts`, `staged_path`.
- Results: `bytes_before`, `bytes_after`, `orig_bytes`, `new_bytes`, `save_bytes`, `save_pct`, `out_probe`, `checks_json`.
- Quality: `vmaf_mean`, `vmaf_p5`, `vmaf_min`, `worst_ts`, `worst_before_png`, `worst_after_png`.
- Swap: `orig_backup_path`, `swapped_at`, `reviewed_at`.
- Errors: `error`, `failure_reason` (plus legacy `handbrake_log`).

Indexes: `idx_jobs_state`, `idx_jobs_path`.

Job states used by the code include `queued`, `running` (with stages such as `analyzing`, `waiting_hw`, `waiting_cpu`, `encoding`, `checking`, `checking_decode`, `checking_vmaf`, `extracting_frames`, `swapping`), `awaiting_review`, `completed`, `skipped_optimal` (displayed as **Skipped**), `failed`, `failed_check`, `rejected`, `canceled`, and `reverted`.

### Other tables

| Table | Purpose |
| --- | --- |
| `skips` | Manually skipped folders (`kind` = `dir`) and older per-file skip rows (`kind` = `file`), with `size_bytes`, `target_kbps`, `skipped_at`. Current per-file manual exclusions are stored in `files.manual_skip`. |
| `scan_runs` | One row per scan with counts (`seen`, `hits`, `shrink`, `lean`, `dv`, `nodur`, `within`, `errors`, `ignored`, `limited`). |
| `scan_status` | Single row (`id = 1`) with live scan progress and `last_error`. |
| `encode_status` | Single row (`id = 1`) with daemon/worker state, current job, stage, progress, and message. |
| `events` | Append-only event log (`ts`, `kind`, `path`, `detail`, `scan_run_id`). |
| `analysis_stamps` | Per-path record that a file was encoded or judged optimal for an `algo_version`, with size/mtime, verdict, chosen preset/quality, and predictions. Used to avoid re-processing unchanged files. A current-version `verdict = 'optimal'` stamp (Stage 2 optimal, or a full encode that missed only `min_save_pct`) is what the header **Skipped** card counts, for live files only. |
| `originals_backups` | Registry of `.vd-originals/` backups (`backup_path`, `job_id`, `source_path`, `recorded_at`, `removed_at`, `removed_reason`), created on demand by the encode engine. |
| `reclaimed_ledger` | Persistent per-swap savings log (`job_id`, `path`, `bytes_before`, `bytes_after`, `saved_bytes`, `preset`, `swapped_at`, `reverted_at`), indexed on `swapped_at`. A swap adds a row in the same transaction; Undo Swap sets `reverted_at`. It is backfilled idempotently from `jobs` and `events`, and deleting or purging job history does not touch it. **Reclaimed so far** and **Cumulative Saved** sum `saved_bytes` where `reverted_at IS NULL`. |

## Concurrency and locking

- **WAL** lets readers (the UI) proceed while a writer commits.
- **Retries.** `with_db_retry()` retries `locked`/`busy` errors up to 8 times with jittered exponential backoff (50 ms base, 1.5 s cap). `run_write()` wraps a write plus commit, rolling back before retrying.
- **Burst commits.** `vd-scan` commits every 25 files.
- **`encode.lock`** ensures a single `vd-encode`. A second instance exits with code 2.
- **`scan.lock`** ensures a single `vd-scan`.
- **Claiming.** Inside the daemon, `claim_lock` serializes selection; the claim itself is `UPDATE jobs SET state = 'running' ... WHERE id = ? AND state = 'queued'`, and succeeds only if exactly one row changed.
- **Encoder semaphores.** `hw_sem` (`max_hw_encodes`) and `cpu_sem` (`max_cpu_encodes`) limit simultaneous hardware and software encodes while analysis and checks overlap.

## Priorities

Jobs are claimed with `ORDER BY COALESCE(priority, 0) DESC, id ASC`.

- Manual queue and manual re-queue: `priority = 10`.
- Auto-queue: `priority = 0`.
- The Candidates tab can raise or lower the priority of a queued job (allowed range −1000 to 1000).

## HTTP API (`vd-web`)

All `POST` and `DELETE` requests must include `X-VD-Request: 1`, or they receive HTTP 403. Request bodies are JSON objects (limit 1 MB).

### GET

| Endpoint | Purpose |
| --- | --- |
| `/`, `/index.html` | The UI. |
| `/favicon.svg`, `/favicon.ico` | Favicon. |
| `/api/status` | Scan status, counts, and summary state. |
| `/api/summary` | Library summary. |
| `/api/files` | Candidate/file list (query filters and sorting). |
| `/api/folders?depth=N` | Folder roll-up. |
| `/api/encode/status` | Daemon state, active jobs, staging usage, reclaimable originals. |
| `/api/jobs` | Jobs list. |
| `/api/jobs/<id>` | One job. |
| `/api/probe-tracks?path=...` | Audio/subtitle tracks for the track decision modal. |
| `/api/scan/errors` | Recent scan errors. |
| `/api/jobs/<id>/frame/<worst\|p25\|p50\|p75>/<before\|after>` | Comparison PNG. |
| `/api/jobs/<id>/frame/<before\|after>` | Legacy worst-frame PNG. |
| `/api/jobs/<id>/preview/preview_<ts>.mp4` | Side-by-side preview clip (supports byte ranges). |
| `/api/history` | Scan runs and history. |
| `/api/config` | Current settings. |
| `/api/auto-queue/preview` | Dry-run auto-queue evaluation. |
| `/api/skips` | Skipped files/folders. |
| `/api/decisions` | Decision rows. |
| `/api/events` | Event log. |
| `/api/budget` | Resolved budget table for display. |

### POST

| Endpoint | Purpose |
| --- | --- |
| `/api/scan` | Start a scan now. |
| `/api/skip`, `/api/unskip` | Skip or unskip a file or folder. |
| `/api/queue`, `/api/unqueue` | Manually queue (priority 10) or remove from queue. |
| `/api/priority` | Set priority of a queued job. |
| `/api/config` | Save settings to `config.toml`. |
| `/api/auto-queue/run` | One manual auto-queue pass; respects every gate except the master `enabled` toggle. |
| `/api/purge-deleted` | Purge soft-deleted database rows. |
| `/api/encode/start` | Clear `work/worker-paused` and `work/worker-draining` (resume). |
| `/api/encode/stop` | Create `work/worker-paused` (immediate pause) and clear drain. |
| `/api/encode/drain` | Create `work/worker-draining` (finish current jobs, then pause). If nothing is active, pause immediately. |
| `/api/encode/drain/cancel` | Remove `work/worker-draining` and resume claiming, unless already paused. |
| `/api/jobs/<id>/approve` | Swap an awaiting-review job. |
| `/api/jobs/<id>/reject` | Reject (optionally also skip the file). |
| `/api/jobs/<id>/undo` | Undo a completed swap. |
| `/api/jobs/<id>/cancel` | Cancel a queued job, or request cancel of an active job. |
| `/api/jobs/<id>/requeue` | Re-queue a failed/rejected/canceled/optimal job (priority 10), optionally with preset, tune, and audio plan. |
| `/api/jobs/<id>/preview-clip` | Generate a 10-second side-by-side preview at a timestamp. |
| `/api/jobs/<id>/delete` | Delete a history job row and its staging folder. |
| `/api/jobs/<id>/delete-original` | Delete the `.vd-originals` backup for one completed job. |
| `/api/jobs/bulk-approve` | Approve and swap several awaiting-review jobs. |
| `/api/jobs/clear-queue` | Remove queued jobs. |
| `/api/jobs/purge` | Purge history rows by scope (`failed` or `completed`). |
| `/api/originals/purge` | Dry-run list or permanently delete reclaimable `.vd-originals` backups. |
| `/api/maintenance/reset` | Reset scopes `stuck_jobs`, `errors`, `all_jobs`, `all`. |

### DELETE

| Endpoint | Purpose |
| --- | --- |
| `/api/jobs/<id>` | Delete a job record. |

### Confirmation policy in the UI

The UI uses an in-app confirmation modal (not the browser's `confirm()`) for actions that are hard to reverse or affect many items: **Bulk Approve & Swap**, **Purge .vd-originals** (after a dry-run listing), and the **Maintenance / Reset** buttons. Ordinary single-job actions such as approve, reject, and undo run directly.
