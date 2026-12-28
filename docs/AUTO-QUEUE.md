# Rolling Auto-Queue

Auto-queue keeps the encode queue supplied with good candidates without anyone clicking **Queue**. It is maintained by the always-on `vd-encode --daemon`, which reads the `files` table that `vd-scan` keeps up to date. It is **off by default** (`auto_queue.enabled = false`).

## Rolling buffer

`max_queued` is a **rolling watermark**, not a per-scan batch.

- The daemon's supervisor checks about every 15 seconds, and again right after any job finishes.
- If auto-queue is enabled, the daemon is not paused or finishing (`work/worker-draining`), and the number of `queued` jobs is below `max_queued`, it runs one top-up pass.
- A pass fills only the open slots (`max_queued − queued now`), so the queue never grows past the watermark because of auto-queue.
- As jobs finish and move on to review or completion, slots open and the next best candidates are added. The machine stays busy between scans instead of stopping after one small batch.
- The top-up inserts rows into `jobs` exactly as the dashboard's Queue button does. It never opens, encodes, moves, or deletes media.
- Each successful pass writes an `auto_queue` event.

The insert runs in a `BEGIN IMMEDIATE` transaction that re-checks the watermark and the pending-review count, and skips a path that is already queued, running, validating, or awaiting review.

## Global gates

A top-up adds nothing while any gate blocks. Block reasons are reported by name.

| Gate | Block reason | Rule |
| --- | --- | --- |
| `auto_queue.enabled` | `disabled` | Master switch. Off by default. |
| `work/worker-paused` | (daemon skips the pass) | While the daemon is paused by **Stop Worker**, it does not top up. |
| `work/worker-draining` | (daemon skips the pass) | While **Finish & Stop** is waiting for current jobs to finish, it does not top up, so those jobs cannot pull new work into the queue. |
| `max_queued` | `queue_full` | No slots: queued jobs ≥ `max_queued`. |
| `max_pending_review` | `pending_review_limit` | Jobs in `awaiting_review` ≥ limit. Keeps the review backlog, and staging disk use, bounded. |
| `auto_queue.min_free_gb` | `workspace_free_low` | Free space on the staging volume is below this many GB. |
| `encode.staging_cap_gb`, `encode.min_free_gb` | `staging_cap` | Staging directory usage has reached the cap, or free space is below the encoder's minimum. |

## Per-file eligibility

Every active (not soft-deleted) file is considered and gets at most one skip reason, checked in this order:

| Order | Reason | Rule |
| --- | --- | --- |
| 1 | `root_excluded` | `auto_queue.roots` is set and the file is not under one of those roots. |
| 2 | `skipped_folder` | The file is inside `.vd-originals/`, is individually skipped (`files.manual_skip`, or an older per-file row in `skips`), or is under a skipped folder (folder rules in the `skips` table). |
| 3 | `verdict_excluded` | The scan verdict is not in `auto_queue.verdicts` (default `bloated` and `shrink`). |
| 4 | `stamped_done` | An `analysis_stamps` row for the unchanged file (same size, mtime within 2 s) has verdict `encoded` or `optimal` at the current or a newer `algo_version`. |
| 5 | `below_min_pct` | Forecast potential savings are below `min_pct`, not positive, or cannot be estimated. Potential savings = `(size − estimate_bytes) / size`. **Percent only**: there is no per-file GB floor, so many small files that each save a little can still be processed. |
| 6 | `readonly_dir` | `files.dir_writable` is not 1 (read-only or not yet checked). |
| 7 | `heavy_audio` | The file gets a Heavy Audio badge (lossless/legacy codec, 3+ audio tracks, or audio share above the resolution threshold). |
| 8 | `extra_streams` | More than one audio track. Per-track language tags are not stored by the scan, so any multi-track file is held for manual queueing. |
| 9 | `hdr_or_dv` | `skip_hdr` is on and the file is Dolby Vision, HDR10, HDR10+, or HLG (flags or PQ/HLG transfer). |
| 10 | `settling` | The file's mtime is newer than `settle_minutes` (default 15), so it may still be copying. |
| 11 | `active_or_done` | The file already has a job in `queued`, `running`, `encoding`, `validating`, `checking_vmaf`, `extracting_frames`, `awaiting_review`, `completed`, `done`, or `skipped_optimal`. |
| 12 | `prior_failed_same_algo` | A previous job for the unchanged file ended `failed`, `failed_check`, `rejected`, or `canceled` under the same `algo_version`. A changed file, or a newer algorithm version, becomes eligible again. |

`below_min_gb` still appears in the list of reason names, but `min_gb` is no longer applied.

## Ordering and priority

- Eligible files are sorted by **highest potential % savings**, then highest potential bytes, then path.
- Auto-queued jobs are inserted with `priority = 0` and the note `Auto-queued (rolling buffer)`.
- Manually queued and manually re-queued jobs get `priority = 10`.
- The daemon claims jobs by `priority DESC, id ASC`, so manual picks always run before auto-queued ones.
- The preset for auto-queued jobs is `auto_queue.preset`, or `encode.default_preset` when that is empty.

## Dry-run preview

- **Settings → Preview Auto-Queue** calls `GET /api/auto-queue/preview`. It evaluates the **saved** settings and reports gate status, the eligible count, the files it would queue next, and skip counts by reason. It never writes. Save settings first if you changed them.
- When the queue is full, the preview still lists up to `max_queued` candidates so you can see what would come next.
- `POST /api/auto-queue/run` performs one real pass. It respects every gate except the master `enabled` toggle.

## Defaults

| Key | Default |
| --- | --- |
| `enabled` | `false` |
| `verdicts` | `["bloated", "shrink"]` |
| `min_pct` | `30.0` |
| `max_queued` | `5` |
| `max_pending_review` | `10` |
| `min_free_gb` | `50.0` |
| `settle_minutes` | `15.0` |
| `skip_hdr` | `true` |
| `roots` | `[]` (all scan roots) |
| `preset` | `""` (use `encode.default_preset`) |

See [CONFIGURATION.md](CONFIGURATION.md) for ranges.
