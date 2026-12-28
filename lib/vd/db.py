"""vd.db schema + helpers. SQLite is the queue and the state store."""
from __future__ import annotations

import json
import os
import random
import sqlite3
import time
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 30000;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS files (
  path            TEXT PRIMARY KEY,
  root            TEXT,
  size_bytes      INTEGER,
  duration_sec    REAL,
  width           INTEGER,
  height          INTEGER,
  video_codec     TEXT,
  pix_fmt         TEXT,
  field_order     TEXT,
  color_transfer  TEXT,
  video_bitrate   INTEGER,
  audio_codecs    TEXT,
  sub_count       INTEGER,
  is_10bit        INTEGER,
  is_interlaced   INTEGER,
  is_dolby_vision INTEGER,
  is_hdr10        INTEGER,
  is_hdr10_plus   INTEGER,
  is_hlg          INTEGER,
  already_efficient INTEGER,
  mtime           REAL,
  probed_at       REAL
);

CREATE TABLE IF NOT EXISTS decisions (
  path            TEXT PRIMARY KEY REFERENCES files(path),
  decision        TEXT,
  reason          TEXT,
  scale           REAL,
  budget_gibph    REAL,
  target_kbps     INTEGER,
  gibph           REAL,
  estimate_bytes  INTEGER,
  estimate_rough  INTEGER,
  decided_at      REAL
);

CREATE TABLE IF NOT EXISTS jobs (
  id              INTEGER PRIMARY KEY,
  path            TEXT NOT NULL REFERENCES files(path),
  state           TEXT NOT NULL,
  selected_at     REAL,
  started_at      REAL,
  finished_at     REAL,
  attempts        INTEGER DEFAULT 0,
  encoder         TEXT,
  cmd             TEXT,
  handbrake_log   TEXT,
  failure_reason  TEXT,
  out_probe       TEXT,
  bytes_before    INTEGER,
  bytes_after     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state);
CREATE INDEX IF NOT EXISTS idx_jobs_path  ON jobs(path);

CREATE TABLE IF NOT EXISTS skips (
  path            TEXT PRIMARY KEY,
  size_bytes      INTEGER,
  target_kbps     INTEGER,
  skipped_at      REAL
);

CREATE TABLE IF NOT EXISTS scan_runs (
  id              INTEGER PRIMARY KEY,
  started_at      REAL,
  finished_at     REAL,
  roots           TEXT,
  seen            INTEGER,
  hits            INTEGER,
  shrink          INTEGER,
  lean            INTEGER,
  dv              INTEGER,
  nodur           INTEGER,
  within          INTEGER,
  errors          INTEGER,
  ignored         INTEGER,
  limited         INTEGER
);

CREATE TABLE IF NOT EXISTS events (
  id              INTEGER PRIMARY KEY,
  ts              REAL,
  kind            TEXT,
  path            TEXT,
  detail          TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
"""




def _is_lock_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def with_db_retry(fn, *, retries: int = 8, base_delay: float = 0.05, max_delay: float = 1.5):
    """Execute fn() with jittered exponential backoff on SQLite lock/busy errors."""
    for attempt in range(retries + 1):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not _is_lock_error(exc) or attempt >= retries:
                raise
            delay = min(max_delay, base_delay * (2 ** attempt)) * (0.7 + 0.6 * random.random())
            time.sleep(delay)


def run_write(
    conn: sqlite3.Connection,
    fn,
    *,
    retries: int = 8,
    base_delay: float = 0.05,
    max_delay: float = 1.5,
):
    """Run a write function + conn.commit() with rollback & retry on lock/busy errors."""
    def _attempt():
        try:
            res = fn()
            conn.commit()
            return res
        except sqlite3.OperationalError as exc:
            if _is_lock_error(exc) and conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            raise

    return with_db_retry(_attempt, retries=retries, base_delay=base_delay, max_delay=max_delay)


def set_dir_writability(
    conn: sqlite3.Connection,
    path: str,
    dir_writable: int | bool | None,
    dir_perm_info: str | None,
) -> None:
    """Update cached NFS directory writability metadata on a files row."""
    dw = None if dir_writable is None else (1 if dir_writable else 0)
    info = _safe_text(dir_perm_info) if dir_perm_info is not None else None
    with_db_retry(
        lambda: conn.execute(
            "UPDATE files SET dir_writable = ?, dir_perm_info = ? WHERE path = ?",
            (dw, info, path),
        )
    )


def connect(db_path: str | Path, init: bool = True) -> sqlite3.Connection:
    """Open (and optionally initialize/migrate) the vd database."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # NOTE: never unlink vd.db-wal / vd.db-shm here. Other vd processes
    # (vd-web, a running scan) may have the database open, and deleting the
    # shared-memory file underneath them corrupts their view of the WAL.
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    if init:
        conn.executescript(SCHEMA)
        migrate(conn)
    else:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Additive, idempotent migrations. Never drops or rewrites rows."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    if "priority" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN priority INTEGER DEFAULT 0")
    # skips.kind: 'file' or 'dir'. Existing rows (none today) default to file.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(skips)")}
    if "kind" not in cols:
        conn.execute("ALTER TABLE skips ADD COLUMN kind TEXT DEFAULT 'file'")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
    if "deleted_at" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN deleted_at REAL")
    if "dir_writable" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN dir_writable INTEGER")
    if "dir_perm_info" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN dir_perm_info TEXT")
    # files.manual_skip: user explicitly ignored this file (Skip / reject+skip).
    # Folder rules stay in skips (kind='dir') so new files in an ignored folder stay ignored.
    if "manual_skip" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN manual_skip INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        """
        UPDATE files SET manual_skip = 1
         WHERE COALESCE(manual_skip, 0) = 0
           AND path IN (SELECT path FROM skips WHERE COALESCE(kind, 'file') <> 'dir')
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scan_status (
          id            INTEGER PRIMARY KEY CHECK (id = 1),
          pid           INTEGER,
          state         TEXT,
          started_at    REAL,
          updated_at    REAL,
          finished_at   REAL,
          current_root  TEXT,
          current_path  TEXT,
          seen          INTEGER,
          hits          INTEGER,
          shrink        INTEGER,
          errors        INTEGER,
          novideo       INTEGER,
          message       TEXT
        )
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(scan_status)")}
    if "last_error" not in cols:
        conn.execute("ALTER TABLE scan_status ADD COLUMN last_error TEXT")

    ev_cols = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    if "scan_run_id" not in ev_cols:
        conn.execute("ALTER TABLE events ADD COLUMN scan_run_id INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_scan_run_id ON events(scan_run_id)")

    job_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    new_job_cols = [
        ("preset", "TEXT"),
        ("tune", "TEXT"),
        ("command", "TEXT"),
        ("staged_path", "TEXT"),
        ("orig_bytes", "INTEGER"),
        ("new_bytes", "INTEGER"),
        ("save_bytes", "INTEGER"),
        ("save_pct", "REAL"),
        ("vmaf_mean", "REAL"),
        ("vmaf_p5", "REAL"),
        ("vmaf_min", "REAL"),
        ("worst_ts", "REAL"),
        ("worst_before_png", "TEXT"),
        ("worst_after_png", "TEXT"),
        ("checks_json", "TEXT"),
        ("stage", "TEXT"),
        ("progress_pct", "REAL"),
        ("fps", "REAL"),
        ("speed", "REAL"),
        ("eta_sec", "REAL"),
        ("power_watts", "REAL"),
        ("orig_backup_path", "TEXT"),
        ("swapped_at", "REAL"),
        ("reviewed_at", "REAL"),
        ("error", "TEXT"),
        ("note", "TEXT"),
        ("audio_plan_json", "TEXT"),
    ]
    for col, coltype in new_job_cols:
        if col not in job_cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {coltype}")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS encode_status (
          id            INTEGER PRIMARY KEY CHECK (id = 1),
          pid           INTEGER,
          state         TEXT,
          job_id        INTEGER,
          current_path  TEXT,
          stage         TEXT,
          progress_pct  REAL,
          fps           REAL,
          speed         REAL,
          eta_sec       REAL,
          power_watts   REAL,
          started_at    REAL,
          updated_at    REAL,
          message       TEXT
        )
        """
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS analysis_stamps (
            path               TEXT PRIMARY KEY,
            size_bytes         INTEGER,
            mtime              REAL,
            algo_version       INTEGER NOT NULL,
            verdict            TEXT NOT NULL,
            chosen_preset      TEXT,
            chosen_quality     TEXT,
            predicted_save_pct REAL,
            predicted_vmaf     REAL,
            detail_json        TEXT,
            stamped_at         REAL NOT NULL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_analysis_stamps_verdict "
        "ON analysis_stamps(algo_version, verdict)"
    )


    # Persistent savings ledger (survives history deletes/purges and resets).
    # job_id is not UNIQUE on purpose: jobs.id can be reused after a reset.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reclaimed_ledger (
          id           INTEGER PRIMARY KEY,
          job_id       INTEGER,
          path         TEXT NOT NULL,
          bytes_before INTEGER NOT NULL,
          bytes_after  INTEGER NOT NULL,
          saved_bytes  INTEGER NOT NULL,
          preset       TEXT,
          swapped_at   REAL NOT NULL,
          reverted_at  REAL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reclaimed_ledger_swapped_at ON reclaimed_ledger(swapped_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reclaimed_ledger_job_path ON reclaimed_ledger(job_id, path)"
    )
    backfill_reclaimed_ledger(conn)

    conn.commit()



# ---------------------------------------------------------------------------
# Reclaimed-space ledger
# ---------------------------------------------------------------------------
# Persistent record of every swap (and its revert, if any). Unlike jobs rows it
# survives history deletes/purges and vd-reset, so "Reclaimed so far" and
# "Cumulative Saved" stay correct. job_id is intentionally NOT unique: jobs.id
# is a plain INTEGER PRIMARY KEY, so SQLite can hand a deleted job's id to a
# later job (this happened on Eden: job 9 was swapped, cleared by an all_jobs
# reset, and id 9 was reused by a different file that was also swapped).

_LEDGER_MATCH_WINDOW_SEC = 900.0


def _json_obj(raw) -> dict:
    if not raw:
        return {}
    try:
        d = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _int_or_none(v) -> int | None:
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def record_reclaimed(
    conn: sqlite3.Connection,
    *,
    job_id: int | None,
    path: str,
    bytes_before: int,
    bytes_after: int,
    preset: str | None = None,
    swapped_at: float | None = None,
    reverted_at: float | None = None,
) -> int | None:
    """Insert one swap into reclaimed_ledger (no commit; caller's transaction).

    Idempotent for the same swap: if a row with the same job_id and path was
    recorded within a few minutes of swapped_at, nothing is inserted.
    Returns the new row id, or None if it was already recorded.
    """
    ts = float(swapped_at if swapped_at is not None else time.time())
    before = int(bytes_before)
    after = int(bytes_after)
    if job_id is not None:
        dup = conn.execute(
            "SELECT id FROM reclaimed_ledger WHERE job_id = ? AND path = ? "
            "AND ABS(swapped_at - ?) <= ? LIMIT 1",
            (int(job_id), str(path), ts, _LEDGER_MATCH_WINDOW_SEC),
        ).fetchone()
    else:
        dup = conn.execute(
            "SELECT id FROM reclaimed_ledger WHERE job_id IS NULL AND path = ? "
            "AND ABS(swapped_at - ?) <= 1.0 LIMIT 1",
            (str(path), ts),
        ).fetchone()
    if dup:
        return None
    cur = conn.execute(
        """
        INSERT INTO reclaimed_ledger
          (job_id, path, bytes_before, bytes_after, saved_bytes, preset, swapped_at, reverted_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (int(job_id) if job_id is not None else None, str(path), before, after,
         before - after, preset, ts, reverted_at),
    )
    return int(cur.lastrowid)


def mark_reclaimed_reverted(
    conn: sqlite3.Connection,
    *,
    job_id: int | None,
    path: str | None,
    reverted_at: float | None = None,
) -> int:
    """Mark the swap for this job (or, failing that, the latest live swap of path) reverted.

    Matches job_id together with path when both are known, because job ids can be
    reused after history resets. No commit. Returns the number of rows updated.
    """
    ts = float(reverted_at if reverted_at is not None else time.time())
    row = None
    if job_id is not None and path:
        row = conn.execute(
            "SELECT id FROM reclaimed_ledger WHERE job_id = ? AND path = ? AND reverted_at IS NULL "
            "AND swapped_at <= ? ORDER BY swapped_at DESC, id DESC LIMIT 1",
            (int(job_id), str(path), ts + _LEDGER_MATCH_WINDOW_SEC),
        ).fetchone()
    if row is None and job_id is not None and not path:
        row = conn.execute(
            "SELECT id FROM reclaimed_ledger WHERE job_id = ? AND reverted_at IS NULL "
            "ORDER BY swapped_at DESC, id DESC LIMIT 1",
            (int(job_id),),
        ).fetchone()
    if row is None and path:
        row = conn.execute(
            "SELECT id FROM reclaimed_ledger WHERE path = ? AND reverted_at IS NULL "
            "AND swapped_at <= ? ORDER BY swapped_at DESC, id DESC LIMIT 1",
            (str(path), ts + _LEDGER_MATCH_WINDOW_SEC),
        ).fetchone()
    if row is None:
        return 0
    conn.execute(
        "UPDATE reclaimed_ledger SET reverted_at = ? WHERE id = ? AND reverted_at IS NULL",
        (ts, row[0]),
    )
    return 1


def _ledger_has_swap(conn, job_id, path, ts) -> bool:
    if job_id is not None:
        r = conn.execute(
            "SELECT 1 FROM reclaimed_ledger WHERE job_id = ? AND path = ? "
            "AND ABS(swapped_at - ?) <= ? LIMIT 1",
            (int(job_id), str(path), float(ts), _LEDGER_MATCH_WINDOW_SEC),
        ).fetchone()
        if r:
            return True
        # Same job id + path swapped once and recorded live with a different clock? Fall through.
    r = conn.execute(
        "SELECT 1 FROM reclaimed_ledger WHERE path = ? AND ABS(swapped_at - ?) <= 5.0 LIMIT 1",
        (str(path), float(ts)),
    ).fetchone()
    return bool(r)


def backfill_reclaimed_ledger(conn: sqlite3.Connection) -> dict:
    """Idempotently fill reclaimed_ledger from jobs and events history.

    1. jobs in state completed/done with known before/after bytes.
    2. encode_swapped events whose job row is gone (history deleted / reset) or
       now belongs to a different file (job id reuse). Original size comes from
       the job row if it still matches, else from an encode_original_deleted
       event for the same backup (freed_bytes), else from the backup file on
       disk if it still exists. Swaps whose original size cannot be recovered
       are skipped and counted.
    3. Reverts: jobs in state reverted, and encode_reverted events.
    Safe to call any time; never double-counts.
    """
    stats = {"from_jobs": 0, "from_events": 0, "unresolved_events": 0, "reverted": 0}

    # --- 1. existing completed jobs -------------------------------------------------
    for j in conn.execute(
        """
        SELECT id, path, preset, swapped_at, finished_at, reviewed_at,
               COALESCE(orig_bytes, bytes_before) AS b_before,
               COALESCE(new_bytes, bytes_after) AS b_after
          FROM jobs
         WHERE state IN ('completed', 'done')
        """
    ).fetchall():
        before, after = _int_or_none(j["b_before"]), _int_or_none(j["b_after"])
        if before is None or after is None:
            continue
        ts = j["swapped_at"] or j["reviewed_at"] or j["finished_at"] or 0.0
        if _ledger_has_swap(conn, j["id"], j["path"], ts):
            continue
        if record_reclaimed(
            conn, job_id=j["id"], path=j["path"], bytes_before=before, bytes_after=after,
            preset=j["preset"], swapped_at=ts,
        ) is not None:
            stats["from_jobs"] += 1

    # --- 2. swap events whose job row no longer matches ------------------------------
    freed_by_backup: dict[str, int] = {}
    for ev in conn.execute(
        "SELECT detail FROM events WHERE kind = 'encode_original_deleted' ORDER BY id"
    ).fetchall():
        d = _json_obj(ev["detail"])
        fb = _int_or_none(d.get("freed_bytes"))
        if d.get("backup") and fb and fb > 0:
            freed_by_backup[str(d["backup"])] = fb

    for ev in conn.execute(
        "SELECT id, ts, path, detail FROM events WHERE kind = 'encode_swapped' ORDER BY id"
    ).fetchall():
        d = _json_obj(ev["detail"])
        jid = _int_or_none(d.get("job_id"))
        path = ev["path"]
        ts = float(ev["ts"] or 0.0)
        if not path:
            continue
        job = None
        if jid is not None:
            job = conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
        if job is not None and job["path"] == path and job["state"] in ("completed", "done"):
            continue  # handled in step 1
        if _ledger_has_swap(conn, jid, path, ts):
            continue
        after = _int_or_none(d.get("new_bytes"))
        before = None
        preset = None
        if job is not None and job["path"] == path:
            before = _int_or_none(job["orig_bytes"] if job["orig_bytes"] is not None else job["bytes_before"])
            if after is None:
                after = _int_or_none(job["new_bytes"] if job["new_bytes"] is not None else job["bytes_after"])
            preset = job["preset"]
        backup = d.get("backup")
        if before is None and backup:
            before = freed_by_backup.get(str(backup))
        if before is None and backup:
            try:
                if os.path.isfile(backup):
                    before = int(os.path.getsize(backup))
            except OSError:
                before = None
        if before is None or after is None:
            stats["unresolved_events"] += 1
            continue
        reverted_at = None
        if job is not None and job["path"] == path and job["state"] == "reverted":
            reverted_at = ts
        if record_reclaimed(
            conn, job_id=jid, path=path, bytes_before=before, bytes_after=after,
            preset=preset, swapped_at=ts, reverted_at=reverted_at,
        ) is not None:
            stats["from_events"] += 1

    # --- 3. reverts ------------------------------------------------------------------
    for j in conn.execute("SELECT id, path FROM jobs WHERE state = 'reverted'").fetchall():
        stats["reverted"] += mark_reclaimed_reverted(conn, job_id=j["id"], path=j["path"])
    for ev in conn.execute(
        "SELECT ts, path, detail FROM events WHERE kind = 'encode_reverted' ORDER BY id"
    ).fetchall():
        d = _json_obj(ev["detail"])
        jid = _int_or_none(d.get("job_id"))
        ts = float(ev["ts"] or 0.0)
        # Only mark a swap that happened before this revert and is still live.
        row = None
        if jid is not None and ev["path"]:
            row = conn.execute(
                "SELECT id FROM reclaimed_ledger WHERE job_id = ? AND path = ? AND reverted_at IS NULL "
                "AND swapped_at <= ? ORDER BY swapped_at DESC, id DESC LIMIT 1",
                (jid, ev["path"], ts),
            ).fetchone()
        if row is None and ev["path"]:
            # Fall back to path only if the job id in the event does not identify a live swap,
            # and only when that swap predates the revert.
            row = conn.execute(
                "SELECT id FROM reclaimed_ledger WHERE path = ? AND reverted_at IS NULL "
                "AND swapped_at <= ? ORDER BY swapped_at DESC, id DESC LIMIT 1",
                (ev["path"], ts),
            ).fetchone()
        if row is not None:
            conn.execute("UPDATE reclaimed_ledger SET reverted_at = ? WHERE id = ?", (ts, row["id"]))
            stats["reverted"] += 1
    return stats


def upsert_file(
    conn: sqlite3.Connection,
    probe,
    root: str,
    mtime: float,
    dir_writable: int | bool | None = None,
    dir_perm_info: str | None = None,
) -> None:
    dw = None if dir_writable is None else (1 if dir_writable else 0)
    dinfo = _safe_text(dir_perm_info) if dir_perm_info is not None else None
    conn.execute(
        """
        INSERT INTO files (
            path, root, size_bytes, duration_sec, width, height, video_codec,
            pix_fmt, field_order, color_transfer, video_bitrate, audio_codecs,
            sub_count, is_10bit, is_interlaced, is_dolby_vision, is_hdr10,
            is_hdr10_plus, is_hlg, already_efficient, mtime, probed_at,
            dir_writable, dir_perm_info
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(path) DO UPDATE SET
            root=excluded.root, size_bytes=excluded.size_bytes,
            duration_sec=excluded.duration_sec, width=excluded.width,
            height=excluded.height, video_codec=excluded.video_codec,
            pix_fmt=excluded.pix_fmt, field_order=excluded.field_order,
            color_transfer=excluded.color_transfer,
            video_bitrate=excluded.video_bitrate,
            audio_codecs=excluded.audio_codecs, sub_count=excluded.sub_count,
            is_10bit=excluded.is_10bit, is_interlaced=excluded.is_interlaced,
            is_dolby_vision=excluded.is_dolby_vision,
            is_hdr10=excluded.is_hdr10, is_hdr10_plus=excluded.is_hdr10_plus,
            is_hlg=excluded.is_hlg,
            already_efficient=excluded.already_efficient,
            mtime=excluded.mtime, probed_at=excluded.probed_at,
            deleted_at=NULL,
            dir_writable=COALESCE(excluded.dir_writable, files.dir_writable),
            dir_perm_info=COALESCE(excluded.dir_perm_info, files.dir_perm_info)
        """,
        (
            probe.path, root, probe.size_bytes, probe.duration_sec,
            probe.width, probe.height, probe.video_codec, probe.pix_fmt,
            probe.field_order, probe.color_transfer, probe.video_bitrate,
            json.dumps(probe.audio_codecs), probe.sub_count,
            int(probe.is_10bit), int(probe.is_interlaced),
            int(probe.is_dolby_vision), int(probe.is_hdr10),
            int(probe.is_hdr10_plus), int(probe.is_hlg),
            int(probe.already_efficient), mtime, time.time(),
            dw, dinfo,
        ),
    )


def upsert_decision(conn: sqlite3.Connection, path: str, dec) -> None:
    conn.execute(
        """
        INSERT INTO decisions (
            path, decision, reason, scale, budget_gibph, target_kbps,
            gibph, estimate_bytes, estimate_rough, decided_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(path) DO UPDATE SET
            decision=excluded.decision, reason=excluded.reason,
            scale=excluded.scale, budget_gibph=excluded.budget_gibph,
            target_kbps=excluded.target_kbps, gibph=excluded.gibph,
            estimate_bytes=excluded.estimate_bytes,
            estimate_rough=excluded.estimate_rough,
            decided_at=excluded.decided_at
        """,
        (
            path, dec.decision, dec.reason, dec.scale, dec.budget_gibph,
            dec.target_kbps, dec.gibph, dec.estimate_bytes,
            int(dec.estimate_rough), time.time(),
        ),
    )


def get_cached_decision(conn: sqlite3.Connection, path: str, mtime: float, size: int):
    """Return the cached decision row if the file is unchanged, else None."""
    row = conn.execute(
        """
        SELECT f.mtime, f.size_bytes, f.deleted_at, f.dir_writable, f.dir_perm_info, d.decision, d.target_kbps
        FROM files f JOIN decisions d ON d.path = f.path
        WHERE f.path = ?
        """,
        (path,),
    ).fetchone()
    if row is None:
        return None
    if row["deleted_at"] is not None:
        return None  # was marked deleted; re-probe and re-evaluate it
    if abs(row["mtime"] - mtime) < 0.001 and row["size_bytes"] == size:
        return row
    return None


def record_skip(conn: sqlite3.Connection, path: str, size: int, target_kbps: int) -> None:
    conn.execute(
        """
        INSERT INTO skips (path, size_bytes, target_kbps, skipped_at)
        VALUES (?,?,?,?)
        ON CONFLICT(path) DO UPDATE SET
            size_bytes=excluded.size_bytes,
            target_kbps=excluded.target_kbps,
            skipped_at=excluded.skipped_at
        """,
        (path, size, target_kbps, time.time()),
    )


def is_remembered_skip(conn: sqlite3.Connection, path: str, size: int, target_kbps: int) -> bool:
    row = conn.execute(
        "SELECT size_bytes, target_kbps FROM skips WHERE path = ?", (path,)
    ).fetchone()
    if row is None:
        return False
    return row["size_bytes"] == size and row["target_kbps"] == target_kbps


def _safe_text(val: str | None) -> str:
    if val is None:
        return ""
    s = str(val)
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", errors="surrogateescape").decode("latin-1", errors="replace")


def add_event(
    conn: sqlite3.Connection,
    kind: str,
    path: str,
    detail: str = "",
    scan_run_id: int | None = None,
) -> None:
    params = (time.time(), _safe_text(kind), _safe_text(path), _safe_text(detail), scan_run_id)
    with_db_retry(
        lambda: conn.execute(
            "INSERT INTO events (ts, kind, path, detail, scan_run_id) VALUES (?,?,?,?,?)",
            params,
        )
    )


def start_scan_run(conn: sqlite3.Connection, roots: list[str]) -> int:
    cur = conn.execute(
        "INSERT INTO scan_runs (started_at, roots) VALUES (?,?)",
        (time.time(), json.dumps(roots)),
    )
    return cur.lastrowid


def finish_scan_run(conn: sqlite3.Connection, run_id: int, counts: dict) -> None:
    conn.execute(
        """
        UPDATE scan_runs SET finished_at=?, seen=?, hits=?, shrink=?, lean=?,
            dv=?, nodur=?, within=?, errors=?, ignored=?, limited=?
        WHERE id=?
        """,
        (
            time.time(), counts.get("seen", 0), counts.get("hits", 0),
            counts.get("shrink", 0), counts.get("lean", 0),
            counts.get("dv", 0), counts.get("nodur", 0),
            counts.get("within", 0), counts.get("errors", 0),
            counts.get("ignored", 0), int(counts.get("limited", False)),
            run_id,
        ),
    )


def claim_jobs(conn: sqlite3.Connection, limit: int) -> list[int]:
    """Atomically claim up to `limit` queued jobs. Returns their ids."""
    now = time.time()
    cur = conn.execute(
        """
        UPDATE jobs SET state='running', started_at=?
        WHERE id IN (
            SELECT id FROM jobs WHERE state='queued' ORDER BY id LIMIT ?
        )
        """,
        (now, limit),
    )
    rows = conn.execute(
        "SELECT id FROM jobs WHERE state='running' AND started_at=?", (now,)
    ).fetchall()
    return [r["id"] for r in rows]

def upsert_novideo(
    conn: sqlite3.Connection,
    path: str,
    root: str,
    size: int,
    mtime: float,
    reason: str = "",
    dir_writable: int | bool | None = None,
    dir_perm_info: str | None = None,
) -> None:
    """Record a file that ffprobe read but which has no video picture.

    Stores size + mtime so get_cached_decision() skips it on later rescans.
    """
    dw = None if dir_writable is None else (1 if dir_writable else 0)
    dinfo = _safe_text(dir_perm_info) if dir_perm_info is not None else None
    conn.execute(
        """
        INSERT INTO files (path, root, size_bytes, mtime, probed_at, dir_writable, dir_perm_info)
        VALUES (?,?,?,?,?,?,?)
        ON CONFLICT(path) DO UPDATE SET
            root=excluded.root, size_bytes=excluded.size_bytes,
            mtime=excluded.mtime, probed_at=excluded.probed_at,
            deleted_at=NULL,
            dir_writable=COALESCE(excluded.dir_writable, files.dir_writable),
            dir_perm_info=COALESCE(excluded.dir_perm_info, files.dir_perm_info)
        """,
        (path, root, size, mtime, time.time(), dw, dinfo),
    )
    conn.execute(
        """
        INSERT INTO decisions (path, decision, reason, decided_at)
        VALUES (?, 'novideo', ?, ?)
        ON CONFLICT(path) DO UPDATE SET
            decision='novideo', reason=excluded.reason,
            estimate_bytes=NULL, target_kbps=NULL, decided_at=excluded.decided_at
        """,
        (path, reason or "No video picture (audio-only or non-video file).", time.time()),
    )


def set_scan_status(conn: sqlite3.Connection, *, commit: bool = True, **fields) -> None:
    """Upsert the single scan_status row (id=1) with lock retry and prompt commit."""
    allowed = {"pid", "state", "started_at", "updated_at", "finished_at",
               "current_root", "current_path", "seen", "hits", "shrink",
               "errors", "novideo", "message", "last_error"}
    fields = {
        k: (_safe_text(v) if isinstance(v, str) else v)
        for k, v in fields.items()
        if k in allowed
    }
    fields["updated_at"] = time.time()
    sets = ", ".join(f"{k}=?" for k in fields)
    vals = tuple(fields.values())

    def _do():
        conn.execute("INSERT OR IGNORE INTO scan_status (id) VALUES (1)")
        conn.execute(f"UPDATE scan_status SET {sets} WHERE id=1", vals)

    if commit:
        run_write(conn, _do)
    else:
        with_db_retry(_do)


def load_skips(conn: sqlite3.Connection) -> tuple[set[str], list[str]]:
    """Return (skipped file paths, skipped directory paths)."""
    files: set[str] = set()
    dirs: list[str] = []
    try:
        rows = conn.execute("SELECT path, kind FROM skips").fetchall()
    except sqlite3.OperationalError:
        rows = conn.execute("SELECT path, 'file' AS kind FROM skips").fetchall()
    for r in rows:
        if (r["kind"] or "file") == "dir":
            dirs.append(r["path"].rstrip("/"))
        else:
            files.add(r["path"])
    # Manual per-file skips are also marked on files.manual_skip.
    try:
        for r in conn.execute("SELECT path FROM files WHERE COALESCE(manual_skip, 0) = 1"):
            files.add(r["path"])
    except sqlite3.OperationalError:
        pass
    return files, dirs


def path_is_skipped(path: str, skip_files: set[str], skip_dirs: list[str]) -> bool:
    if path in skip_files:
        return True
    return any(path == d or path.startswith(d + "/") for d in skip_dirs)


def _under_root_sql() -> str:
    return "(path = ? OR SUBSTR(path, 1, ?) = ?)"


def _under_root_params(root: str) -> tuple:
    root = root.rstrip("/") or "/"
    prefix = root + "/"
    return (root, len(prefix), prefix)


def is_deleted(conn: sqlite3.Connection, path: str) -> bool:
    row = conn.execute("SELECT deleted_at FROM files WHERE path = ?", (path,)).fetchone()
    return row is not None and row["deleted_at"] is not None


def clear_deleted(conn: sqlite3.Connection, path: str) -> None:
    """A previously deleted file is back on disk: un-mark it."""
    conn.execute(
        "UPDATE files SET deleted_at = NULL WHERE path = ? AND deleted_at IS NOT NULL",
        (path,),
    )


def mark_missing_deleted(conn: sqlite3.Connection, root: str, seen_paths: set,
                         now: float | None = None) -> int:
    """Soft-delete rows under root that were not seen on disk.

    Caller must only call this after a full, unlimited, error-free walk of root.
    Rows stay in the DB (files.deleted_at set, decision 'deleted') until purged.
    """
    now = time.time() if now is None else now
    rows = conn.execute(
        "SELECT path FROM files WHERE deleted_at IS NULL AND " + _under_root_sql(),
        _under_root_params(root),
    ).fetchall()
    missing = [r["path"] for r in rows if r["path"] not in seen_paths]
    for path in missing:
        conn.execute("UPDATE files SET deleted_at = ? WHERE path = ?", (now, path))
        conn.execute(
            """
            INSERT INTO decisions (path, decision, reason, estimate_bytes, decided_at)
            VALUES (?, 'deleted', 'file missing on scan', NULL, ?)
            ON CONFLICT(path) DO UPDATE SET
                decision='deleted', reason='file missing on scan',
                estimate_bytes=NULL, estimate_rough=NULL, target_kbps=NULL,
                decided_at=excluded.decided_at
            """,
            (path, now),
        )
    if missing:
        add_event(conn, "deleted_marked", root, json.dumps({"count": len(missing)}))
    return len(missing)


def purge_deleted(conn: sqlite3.Connection, older_than_days: float | None = None) -> int:
    """Remove soft-deleted rows from files and decisions.

    older_than_days > 0: only rows deleted longer ago than that.
    None or 0: every currently deleted row.
    scan_runs, jobs and events history are left intact.
    """
    sql = "SELECT path FROM files WHERE deleted_at IS NOT NULL"
    params: list = []
    if older_than_days is not None and float(older_than_days) > 0:
        sql += " AND deleted_at < ?"
        params.append(time.time() - float(older_than_days) * 86400)
    paths = [r[0] for r in conn.execute(sql, params).fetchall()]
    for path in paths:
        conn.execute("DELETE FROM decisions WHERE path = ?", (path,))
        conn.execute("DELETE FROM files WHERE path = ? AND deleted_at IS NOT NULL", (path,))
    add_event(conn, "deleted_purged", "", json.dumps(
        {"count": len(paths), "older_than_days": older_than_days}))
    return len(paths)


def set_encode_status(conn: sqlite3.Connection, *, commit: bool = True, **fields) -> None:
    """Upsert singleton encode_status row (id=1) with lock retry and prompt commit."""
    allowed = {
        "pid", "state", "job_id", "current_path", "stage",
        "progress_pct", "fps", "speed", "eta_sec", "power_watts",
        "started_at", "updated_at", "message",
    }
    data = {k: v for k, v in fields.items() if k in allowed}
    data.setdefault("updated_at", time.time())
    cols = ["id"] + list(data.keys())
    vals = [1] + [data[k] for k in data]
    placeholders = ",".join("?" for _ in cols)
    updates = ",".join(f"{k}=excluded.{k}" for k in data)
    sql = (
        f"INSERT INTO encode_status ({','.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT(id) DO UPDATE SET {updates}"
    )

    def _do():
        conn.execute(sql, vals)

    if commit:
        run_write(conn, _do)
    else:
        with_db_retry(_do)


def record_stamp(
    conn: sqlite3.Connection,
    path: str,
    size_bytes: int | None,
    mtime: float | None,
    algo_version: int,
    verdict: str,
    chosen_preset: str | None = None,
    chosen_quality: str | None = None,
    predicted_save_pct: float | None = None,
    predicted_vmaf: float | None = None,
    detail: dict | list | str | None = None,
) -> None:
    """Record or update a versioned analysis/encode stamp for a file."""
    detail_str = None
    if detail is not None:
        detail_str = detail if isinstance(detail, str) else json.dumps(detail)
    conn.execute(
        """
        INSERT INTO analysis_stamps (
            path, size_bytes, mtime, algo_version, verdict,
            chosen_preset, chosen_quality, predicted_save_pct,
            predicted_vmaf, detail_json, stamped_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET
            size_bytes = excluded.size_bytes,
            mtime = excluded.mtime,
            algo_version = excluded.algo_version,
            verdict = excluded.verdict,
            chosen_preset = excluded.chosen_preset,
            chosen_quality = excluded.chosen_quality,
            predicted_save_pct = excluded.predicted_save_pct,
            predicted_vmaf = excluded.predicted_vmaf,
            detail_json = excluded.detail_json,
            stamped_at = excluded.stamped_at
        """,
        (
            path,
            int(size_bytes) if size_bytes is not None else None,
            float(mtime) if mtime is not None else None,
            int(algo_version),
            str(verdict),
            chosen_preset,
            str(chosen_quality) if chosen_quality is not None else None,
            float(predicted_save_pct) if predicted_save_pct is not None else None,
            float(predicted_vmaf) if predicted_vmaf is not None else None,
            detail_str,
            time.time(),
        ),
    )


def is_file_stamped(
    conn: sqlite3.Connection,
    path: str,
    size_bytes: int | None,
    mtime: float | None,
    current_algo_version: int,
) -> dict | None:
    """Return stamp dict if path is unchanged and stamped at >= current_algo_version."""
    row = conn.execute(
        "SELECT * FROM analysis_stamps WHERE path = ?", (path,)
    ).fetchone()
    if not row:
        return None
    d = dict(row)
    if int(d.get("algo_version") or 0) < int(current_algo_version):
        return None
    if d.get("verdict") not in ("encoded", "optimal"):
        return None
    if size_bytes is not None and d.get("size_bytes") is not None:
        if int(d["size_bytes"]) != int(size_bytes):
            return None
    if mtime is not None and d.get("mtime") is not None:
        if abs(float(d["mtime"]) - float(mtime)) >= 2.0:
            return None
    return d


def count_stamps(conn: sqlite3.Connection, current_algo_version: int = 1) -> dict:
    """Return summary counts of analysis_stamps rows."""
    total = conn.execute("SELECT COUNT(*) FROM analysis_stamps").fetchone()[0]
    current = conn.execute(
        "SELECT COUNT(*) FROM analysis_stamps WHERE algo_version >= ? AND verdict IN ('encoded', 'optimal')",
        (int(current_algo_version),),
    ).fetchone()[0]
    encoded = conn.execute(
        "SELECT COUNT(*) FROM analysis_stamps WHERE algo_version >= ? AND verdict = 'encoded'",
        (int(current_algo_version),),
    ).fetchone()[0]
    optimal = conn.execute(
        "SELECT COUNT(*) FROM analysis_stamps WHERE algo_version >= ? AND verdict = 'optimal'",
        (int(current_algo_version),),
    ).fetchone()[0]
    return {
        "total": int(total),
        "current": int(current),
        "encoded": int(encoded),
        "optimal": int(optimal),
        "algo_version": int(current_algo_version),
    }


def clear_stamps(conn: sqlite3.Connection, dry_run: bool = False) -> dict:
    """Clear all rows in analysis_stamps (respecting dry_run)."""
    n = int(conn.execute("SELECT COUNT(*) FROM analysis_stamps").fetchone()[0])
    if not dry_run and n > 0:
        conn.execute("DELETE FROM analysis_stamps")
        add_event(conn, "stamps_cleared", "", json.dumps({"count": n}))
        conn.commit()
    return {"count": n, "deleted": 0 if dry_run else n, "dry_run": dry_run}
