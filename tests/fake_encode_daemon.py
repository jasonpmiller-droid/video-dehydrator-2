#!/usr/bin/env python3
"""Test helper: run vd-encode --daemon with a fake process_job.

The fake job stays in encoding until tests create markers/release-<id>, unless
the daemon stop event is set (pause / shutdown / per-job cancel).
"""
from __future__ import annotations

import os
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

from vd import encode as vdenc  # noqa: E402

MARKERS = Path(os.environ["VD_TEST_MARKERS"])
MARKERS.mkdir(parents=True, exist_ok=True)


def fake_process_job(conn, cfg, jid, stop_event, hw_sem=None, cpu_sem=None, vt_sem=None):
    (MARKERS / f"started-{jid}").write_text("1\n", encoding="utf-8")
    conn.execute(
        "UPDATE jobs SET stage = 'encoding', progress_pct = 10.0, note = 'fake encode' WHERE id = ?",
        (jid,),
    )
    conn.commit()
    release = MARKERS / f"release-{jid}"
    while not release.exists():
        if stop_event.is_set():
            now = time.time()
            conn.execute(
                """
                UPDATE jobs
                   SET state = 'canceled', stage = 'canceled', finished_at = ?,
                       error = 'canceled by stop signal', failure_reason = 'canceled by stop signal'
                 WHERE id = ?
                """,
                (now, jid),
            )
            conn.commit()
            (MARKERS / f"canceled-{jid}").write_text("1\n", encoding="utf-8")
            return "canceled"
        time.sleep(0.05)
    # Pretend checks, VMAF, and swap completed.
    now = time.time()
    conn.execute(
        """
        UPDATE jobs
           SET state = 'completed', stage = 'completed', finished_at = ?,
               progress_pct = 100.0, note = 'fake complete'
         WHERE id = ?
        """,
        (now, jid),
    )
    conn.commit()
    (MARKERS / f"finished-{jid}").write_text("1\n", encoding="utf-8")
    return "completed"


vdenc.process_job = fake_process_job
vd_encode = SourceFileLoader("vd_encode", str(ROOT / "bin" / "vd-encode")).load_module()
sys.exit(vd_encode.main())
