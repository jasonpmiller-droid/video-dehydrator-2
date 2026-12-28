# AGENTS.md

Orientation for AI coding agents reviewing or changing **Video Dehydrator 2**. Read this first, then the document in `docs/` that matches your task.

## What this is

A headless macOS / Apple Silicon and Linux video-library optimizer with a local web UI. Python 3 standard library only (plus `ffmpeg`/`ffprobe`). State lives in one SQLite database, `vd.db`. It was inspired by an earlier Windows Video Dehydrator app (see the Credits section of [README.md](README.md)).

## Directory layout

```text
.
├── README.md
├── AGENTS.md
├── config.toml.example        # copy to config.toml (config.toml is not committed)
├── .gitignore
├── bin/
│   ├── vd-scan                # discovery: walk roots, probe, write files/decisions
│   ├── vd-encode              # sustain daemon (--daemon) or single-job modes (--once, --job-id)
│   ├── vd-web                 # web UI + JSON API (HTML/CSS/JS embedded in the script)
│   └── vd-reset               # maintenance CLI, dry-run unless --yes
├── lib/vd/
│   ├── config.py              # config.toml loading, defaults, normalization
│   ├── core.py                # probing, budget model, verdict ladder, heavy-audio assessment, writability probe
│   ├── db.py                  # schema, migrations, WAL/retry helpers, stamps, skips, deleted rows
│   ├── encode.py              # encode engine: pre-analysis, ffmpeg, checks, VMAF, frames, swap, undo, resets
│   ├── autoqueue.py           # rolling auto-queue gates and per-file eligibility
│   ├── platform.py            # tool discovery and cached ffmpeg capability probe
│   ├── thermal.py             # temperature/power telemetry (macOS smctemp, Linux hwmon/nvidia-smi)
│   └── workerctl.py           # pause/drain flag files shared by vd-encode and vd-web
├── launchd/                   # sanitized LaunchDaemon templates (*.plist.example)
├── systemd/                   # sanitized systemd unit templates (*.example)
├── tools/                     # optional local ffmpeg/ffprobe binaries, not committed
├── docs/
│   ├── ARCHITECTURE.md
│   ├── ENCODING-AND-QUALITY.md
│   ├── AUTO-QUEUE.md
│   ├── CONFIGURATION.md
│   └── OPERATIONS.md
├── vd.db                      # runtime, not committed
├── work/                      # staging + control flags, not committed
└── backups/                   # local backups, not committed
```

## Core architectural invariants

1. **Three-process separation.**
   - `vd-scan` only updates the database (`files`, `decisions`, `scan_runs`, `scan_status`, `events`, `analysis_stamps`). It does not queue or encode.
   - `vd-encode --daemon` is the always-on sustain daemon. It owns queue depth (rolling auto-queue top-up) and the encode lifecycle.
   - `vd-web` is a request-driven UI/API. It reads state and records intent. It must not spawn, signal, or kill `vd-encode`. Start/Stop in the UI only clear or create `work/worker-paused`; Finish & Stop creates `work/worker-draining` so the daemon claims no new jobs while active encodes finish, then the daemon (or vd-web if already idle) replaces that flag with `work/worker-paused`. Keep Running removes that flag and resumes claiming. Cancelling one active job only creates `work/job-cancel/cancel-<id>`.
   - Known exception to review before changing: the maintenance scopes `all_jobs` and `all` (Settings and `vd-reset`) call `_stop_worker_if_running()`, which sends `SIGTERM` to the process holding `encode.lock`. Under `launchd` with `KeepAlive`, the daemon is restarted afterwards.
   - `vd-web` does start `vd-scan` as a subprocess when the user clicks **Scan Now**. That is intentional.
2. **The queue is a SQLite table.** `jobs` rows with `state = 'queued'` are the queue. Claiming is an atomic `UPDATE ... WHERE id = ? AND state = 'queued'` under an in-process lock, ordered by `COALESCE(priority, 0) DESC, id ASC`.
3. **Priority.** Manually queued and manually re-queued jobs get `priority = 10`; auto-queued jobs get `priority = 0`. Manual picks therefore run first.
4. **Single daemon.** `encode.lock` (`fcntl.flock`) guarantees one `vd-encode` at a time. `scan.lock` does the same for `vd-scan`.
5. **Configuration.** `config.toml` is the single source of truth. The daemon hot-reloads it when its mtime changes, except worker-pool sizes (`max_workers`, `max_hw_encodes`, `max_cpu_encodes`), which are fixed when the daemon starts. A failed reload keeps the previous settings.

## Safety invariants

- **Image quality is job 1.** Never weaken the VMAF bands, structural checks, or decode check to increase savings. Defaults: Auto-Approve at mean >= 96.0 and P5 >= 93.0; Auto-Fail below mean 93.0 or P5 89.0.
- **Non-destructive swaps.** A swap moves the original into `<folder>/.vd-originals/` and puts the new `.mkv` in its place. Undo Swap restores the original. Never delete `.vd-originals/` backups except through the explicit purge actions, which require confirmation.
- **Writability first.** Swaps probe the destination folder (and `.vd-originals/` if it exists) by creating and removing a hidden temp file. Auto-approve falls back to `awaiting_review` if the folder is read-only.
- **Scanning is read-only on media.** `vd-scan` and auto-queue never modify media. The writability probe only creates and deletes its own hidden temp file.
- **Database discipline.** WAL mode, `busy_timeout = 30000`, and the retry helpers `with_db_retry()` / `run_write()` in `db.py`. Never delete `vd.db-wal` or `vd.db-shm` while processes may have the database open. Keep `vd.db` on local disk, not NFS. Migrations are additive and idempotent.
- **CSRF guard.** Every `POST` and `DELETE` to `vd-web` must send the header `X-VD-Request: 1`; otherwise the server returns 403. The UI's `api()` helper adds it.
- **Tests never touch live media or the live database.** Use a temporary database and temporary staging directory.

## Running syntax checks and safe tests

From the project root:

```bash
python3 -m py_compile bin/vd-scan bin/vd-encode bin/vd-web bin/vd-reset lib/vd/*.py
```

Safe single-job smoke test against a throwaway database (does nothing if that queue is empty):

```bash
mkdir -p /tmp/vd-test/work
bin/vd-encode --config config.toml --db /tmp/vd-test/vd.db --staging-dir /tmp/vd-test/work --once
```

Notes:

- `--db` and `--staging-dir` exist on `vd-encode` for testing. `vd-reset` also accepts `--db`.
- Do not run `--daemon` against the live database while the `launchd` daemon is running; the lock will refuse the second instance, and pointing a second daemon at the live DB is not a test.
- Exercise auto-queue logic by calling `vd.autoqueue.evaluate_auto_queue(conn, cfg, dry_run=True)` on a temporary database. Dry-run never writes.
- `vd-reset` defaults to dry-run unless `--yes` is passed.
- There is no committed automated test suite in older checkouts; add temporary-database tests rather than testing on the live library. Drain, pause, and worker-control API coverage lives in `tests/`.

## Things that are easy to get wrong

- `[budget] target_kbps`, `budget_gibph`, and `budget_hevc_gibph` are saved and used by the `/api/budget` display table, but the scan verdict ladder in `core.py` uses the module constants (3000 kbps, 2.0 GiB/h, 3.0 GiB/h). Only `picks` changes scan verdicts.
- `scan.interval_hours` is stored but does not change the scheduled scan; the schedule is the `StartCalendarInterval` in the scan LaunchDaemon or `OnCalendar` in `vd-scan.timer`.
- `auto_queue.min_gb` is still parsed (default 0) but is not applied as a filter. Auto-queue filters on potential savings **percent** only.
- `encode.auto_start_worker` is still accepted by the settings API, but the always-on daemon made it obsolete; nothing reads it to start a worker.
- Legacy keys `encode.codec`, `encode.engine`, `encode.parallel`, and `encode.keep_originals` are not read by the current code.
- A per-job track plan (`jobs.audio_plan_json`) is stored by the queue/re-queue API and is passed into `auto` pre-analysis, but the full-file encode currently builds its audio/subtitle plan from the global policies only. Verify before documenting or relying on per-job plans for the final output.
- The scan LaunchDaemon on the development machine passes `--roots` on its command line, which overrides `[scan] roots`. The template in `launchd/` uses `--config` so the configured roots apply.
