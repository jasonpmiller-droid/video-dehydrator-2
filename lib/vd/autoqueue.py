"""Auto-queue for vd (rolling buffer maintained by the vd-encode daemon), with safety guardrails.

Read-only with respect to media: this module only reads the local vd.db and
inserts rows into the jobs table (the same way the dashboard's Queue button
does). It never opens, encodes, moves, or deletes media files.

evaluate_auto_queue(conn, cfg, dry_run=True) reports every global gate and
classifies every active file, giving each skipped file exactly one reason.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

from vd.config import auto_queue_config, encode_config, SUPPORTED_PRESETS
from vd.core import assess_heavy_audio, _parse_audio_codecs_list

GIB = 1024 ** 3

# Job states that mean the file is already in flight, waiting for review, or done.
ACTIVE_OR_DONE_STATES = (
    "queued", "running", "encoding", "validating", "checking_vmaf",
    "extracting_frames", "awaiting_review", "completed", "done", "skipped_optimal",
)
# Job states that mean a previous attempt did not succeed.
PRIOR_FAILED_STATES = ("failed", "failed_check", "rejected", "canceled")

SKIP_REASONS = (
    "root_excluded", "skipped_folder", "verdict_excluded", "stamped_done",
    "below_min_pct", "below_min_gb", "readonly_dir", "heavy_audio",
    "extra_streams", "hdr_or_dv", "settling", "active_or_done",
    "prior_failed_same_algo",
)

_HDR_TRANSFERS = ("smpte2084", "arib-std-b67")


def _resolution_label(width, height) -> str:
    h = int(height or 0)
    w = int(width or 0)
    if h <= 0:
        return ""
    if h > 1440 or w >= 3200:
        return "2160p"
    if h > 720 or w >= 1600:
        return "1080p"
    if h > 576 or w >= 1100:
        return "720p"
    return "SD"


def _is_hdr(row) -> bool:
    for k in ("is_dolby_vision", "is_hdr10", "is_hdr10_plus", "is_hlg"):
        try:
            if int(row[k] or 0):
                return True
        except (TypeError, ValueError, IndexError, KeyError):
            pass
    ct = str(row["color_transfer"] or "").strip().lower()
    return ct in _HDR_TRANSFERS


def _under(path: str, root: str) -> bool:
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(root.rstrip("/") + "/")


def _in_originals(path: str) -> bool:
    return "/.vd-originals/" in path or path.endswith("/.vd-originals")


def _job_algo_version(checks_json) -> int | None:
    if not checks_json:
        return None
    try:
        obj = json.loads(checks_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    v = obj.get("algo_version")
    if v is None and isinstance(obj.get("pre_analysis"), dict):
        v = obj["pre_analysis"].get("algo_version")
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _staging_used_bytes(staging_dir: str) -> int:
    used = 0
    p = Path(staging_dir)
    if not p.exists():
        return 0
    for root, _dirs, files in os.walk(p):
        for fn in files:
            try:
                used += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return used


def _disk_free_bytes(path: str) -> int:
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return int(shutil.disk_usage(str(p)).free)
    except OSError:
        return 0


def _load_skips(conn) -> tuple[set[str], list[str]]:
    files: set[str] = set()
    dirs: list[str] = []
    try:
        rows = conn.execute("SELECT path, COALESCE(kind, 'file') AS kind FROM skips").fetchall()
    except sqlite3.Error:
        return files, dirs
    for r in rows:
        if r["kind"] == "dir":
            dirs.append(str(r["path"]).rstrip("/"))
        else:
            files.add(r["path"])
    return files, dirs


def evaluate_auto_queue(conn, cfg: dict, dry_run: bool = True, now: float | None = None,
                        ignore_enabled: bool = False) -> dict:
    """Evaluate (and optionally perform) auto-queueing from the files table.

    dry_run=True never writes. dry_run=False inserts queued jobs only when every
    gate passes. ignore_enabled=True lets a manual run proceed while the master
    toggle is off (all other gates still apply).
    """
    now = time.time() if now is None else float(now)
    aq = auto_queue_config(cfg)
    enc = encode_config(cfg)
    algo_version = int(enc.get("algo_version", 1) or 1)
    old_factory = conn.row_factory
    conn.row_factory = sqlite3.Row

    # ---- global gates ----
    queued_now = int(conn.execute("SELECT COUNT(*) FROM jobs WHERE state = 'queued'").fetchone()[0])
    pending_review_now = int(conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE state = 'awaiting_review'").fetchone()[0])
    staging_dir = str(enc.get("staging_dir") or "")
    free_gb = _disk_free_bytes(staging_dir) / GIB
    staging_used_gb = _staging_used_bytes(staging_dir) / GIB
    staging_cap_gb = float(enc.get("staging_cap_gb", 0) or 0)
    enc_min_free_gb = float(enc.get("min_free_gb", 0) or 0)

    slots_available = max(0, int(aq["max_queued"]) - queued_now)
    review_blocked = pending_review_now >= int(aq["max_pending_review"])
    disk_blocked = free_gb < float(aq["min_free_gb"])
    staging_blocked = (staging_cap_gb > 0 and staging_used_gb >= staging_cap_gb) or (
        enc_min_free_gb > 0 and free_gb < enc_min_free_gb)

    block_reasons: list[str] = []
    if not aq["enabled"] and not ignore_enabled:
        block_reasons.append("disabled")
    if slots_available <= 0:
        block_reasons.append("queue_full")
    if review_blocked:
        block_reasons.append("pending_review_limit")
    if disk_blocked:
        block_reasons.append("workspace_free_low")
    if staging_blocked:
        block_reasons.append("staging_cap")
    can_queue_now = not block_reasons

    gates = {
        "enabled": bool(aq["enabled"]),
        "queued_now": queued_now,
        "max_queued": int(aq["max_queued"]),
        "slots_available": slots_available,
        "pending_review_now": pending_review_now,
        "max_pending_review": int(aq["max_pending_review"]),
        "review_blocked": review_blocked,
        "workspace_free_gb": round(free_gb, 1),
        "min_free_gb": float(aq["min_free_gb"]),
        "disk_blocked": disk_blocked,
        "staging_used_gb": round(staging_used_gb, 2),
        "staging_cap_gb": staging_cap_gb,
        "staging_blocked": staging_blocked,
        "can_queue_now": can_queue_now,
        "block_reasons": block_reasons,
    }

    # ---- per-file rules ----
    skip_files, skip_dirs = _load_skips(conn)
    jobs_by_path: dict[str, list] = {}
    for j in conn.execute(
        "SELECT id, path, state, orig_bytes, bytes_before, finished_at, reviewed_at, checks_json FROM jobs"
    ):
        jobs_by_path.setdefault(j["path"], []).append(j)
    stamps: dict[str, sqlite3.Row] = {}
    try:
        for s in conn.execute("SELECT path, size_bytes, mtime, algo_version, verdict FROM analysis_stamps"):
            stamps[s["path"]] = s
    except sqlite3.Error:
        pass

    rows = conn.execute(
        "SELECT f.path, f.root, f.size_bytes, f.duration_sec, f.width, f.height, f.video_codec, "
        "f.manual_skip, "
        "f.video_bitrate, f.audio_codecs, f.dir_writable, f.mtime, f.color_transfer, "
        "f.is_dolby_vision, f.is_hdr10, f.is_hdr10_plus, f.is_hlg, "
        "d.decision, d.estimate_bytes "
        "FROM files f LEFT JOIN decisions d ON d.path = f.path "
        "WHERE f.deleted_at IS NULL"
    ).fetchall()

    roots = aq["roots"]
    verdicts = set(aq["verdicts"])
    min_pct = float(aq["min_pct"])
    min_bytes = float(aq["min_gb"]) * GIB
    settle_sec = float(aq["settle_minutes"]) * 60.0
    skip_counts = {r: 0 for r in SKIP_REASONS}
    eligible: list[dict] = []
    considered = 0

    for r in rows:
        considered += 1
        path = r["path"]
        size = int(r["size_bytes"] or 0)
        est = r["estimate_bytes"]
        saved = (size - int(est)) if est is not None else None
        pct = (saved * 100.0 / size) if (saved is not None and size > 0) else None

        reason = None
        if roots and not any(_under(path, rt) or (r["root"] and _under(str(r["root"]), rt)) for rt in roots):
            reason = "root_excluded"
        elif (_in_originals(path) or path in skip_files
              or int(r["manual_skip"] or 0) == 1
              or any(path == d or path.startswith(d + "/") for d in skip_dirs)):
            reason = "skipped_folder"
        elif (r["decision"] or "") not in verdicts:
            reason = "verdict_excluded"
        else:
            st = stamps.get(path)
            if (st is not None and int(st["algo_version"] or 0) >= algo_version
                    and st["verdict"] in ("encoded", "optimal")
                    and (st["size_bytes"] is None or st["size_bytes"] == size)
                    and (st["mtime"] is None or r["mtime"] is None or abs(st["mtime"] - r["mtime"]) < 2.0)):
                reason = "stamped_done"
        if reason is None:
            if pct is None or pct < min_pct or saved is None or saved <= 0:
                reason = "below_min_pct"
            elif r["dir_writable"] is None or int(r["dir_writable"]) != 1:
                reason = "readonly_dir"
            elif assess_heavy_audio(size, r["duration_sec"], r["height"], r["video_bitrate"],
                                    r["audio_codecs"], enc).get("is_heavy"):
                reason = "heavy_audio"
            elif len(_parse_audio_codecs_list(r["audio_codecs"])) > 1:
                reason = "extra_streams"
            elif aq["skip_hdr"] and _is_hdr(r):
                reason = "hdr_or_dv"
            elif r["mtime"] is not None and (now - float(r["mtime"])) < settle_sec:
                reason = "settling"
            else:
                jobs = jobs_by_path.get(path, [])
                if any(j["state"] in ACTIVE_OR_DONE_STATES for j in jobs):
                    reason = "active_or_done"
                else:
                    for j in jobs:
                        if j["state"] not in PRIOR_FAILED_STATES:
                            continue
                        jalgo = _job_algo_version(j["checks_json"])
                        if jalgo is not None and jalgo != algo_version:
                            continue
                        jsize = j["orig_bytes"] if j["orig_bytes"] is not None else j["bytes_before"]
                        if jsize is not None and int(jsize) != size:
                            continue  # source changed since that attempt
                        ended = j["finished_at"] or j["reviewed_at"]
                        if ended is not None and r["mtime"] is not None and float(r["mtime"]) > float(ended) + 2.0:
                            continue  # file modified after that attempt
                        reason = "prior_failed_same_algo"
                        break
        if reason is not None:
            skip_counts[reason] += 1
            continue
        eligible.append({
            "path": path,
            "name": os.path.basename(path),
            "size_bytes": size,
            "estimate_bytes": int(est) if est is not None else None,
            "potential_savings_bytes": int(saved),
            "potential_pct": round(pct, 1),
            "verdict": r["decision"],
            "resolution": _resolution_label(r["width"], r["height"]),
            "codec": r["video_codec"],
        })

    eligible.sort(key=lambda x: (-(x["potential_pct"] or 0), -(x["potential_savings_bytes"] or 0), x["path"]))

    preview_limited = slots_available <= 0
    take = slots_available if not preview_limited else int(aq["max_queued"])
    would_queue = eligible[:max(0, take)]

    queued: list[int] = []
    if not dry_run and can_queue_now and slots_available > 0:
        preset = aq["preset"] or str(enc.get("default_preset") or "auto")
        if preset not in SUPPORTED_PRESETS:
            preset = str(enc.get("default_preset") or "auto")
        ts = time.time()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Re-check the watermark inside the write transaction.
            q_now = int(conn.execute("SELECT COUNT(*) FROM jobs WHERE state = 'queued'").fetchone()[0])
            room = max(0, int(aq["max_queued"]) - q_now)
            pr_now = int(conn.execute("SELECT COUNT(*) FROM jobs WHERE state = 'awaiting_review'").fetchone()[0])
            if pr_now >= int(aq["max_pending_review"]):
                room = 0
            for item in eligible[:room]:
                exists = conn.execute(
                    "SELECT id FROM jobs WHERE path = ? AND state IN "
                    "('queued','running','encoding','validating','awaiting_review')",
                    (item["path"],),
                ).fetchone()
                if exists:
                    continue
                cur = conn.execute(
                    "INSERT INTO jobs (path, state, selected_at, bytes_before, orig_bytes, priority, preset, tune, note) "
                    "VALUES (?, 'queued', ?, ?, ?, 0, ?, '', ?)",
                    (item["path"], ts, item["size_bytes"], item["size_bytes"], preset, "Auto-queued (rolling buffer)"),
                )
                queued.append(int(cur.lastrowid))
            if queued:
                conn.execute(
                    "INSERT INTO events (ts, kind, path, detail) VALUES (?, 'auto_queue', '', ?)",
                    (ts, json.dumps({"queued": len(queued), "job_ids": queued,
                                     "eligible": len(eligible),
                                     "pending_review": pending_review_now,
                                     "free_gb": round(free_gb, 1)})),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    conn.row_factory = old_factory
    return {
        "dry_run": bool(dry_run),
        "gates": gates,
        "settings": aq,
        "considered": considered,
        "eligible_total": len(eligible),
        "would_queue": would_queue,
        "preview_limited_by_full_queue": preview_limited,
        "skip_counts": {k: v for k, v in skip_counts.items() if v},
        "queued": queued,
    }


def summary_line(result: dict) -> str:
    g = result["gates"]
    n = len(result.get("queued") or [])
    tail = (f"(eligible={result['eligible_total']}, "
            f"pending_review={g['pending_review_now']}/{g['max_pending_review']}, "
            f"free={g['workspace_free_gb']:.1f} GB)")
    if n:
        return f"auto-queue: queued {n} job(s) {tail}"
    if g["block_reasons"]:
        return f"auto-queue: held off ({', '.join(g['block_reasons'])}) {tail}"
    return f"auto-queue: nothing eligible to queue {tail}"
