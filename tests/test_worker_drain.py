"""Temporary-database tests for worker drain, pause, and Settings hints."""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

from vd import db as vddb  # noqa: E402
from vd import workerctl  # noqa: E402

VD_WEB = SourceFileLoader("vd_web", str(ROOT / "bin" / "vd-web")).load_module()


def _write_config(path: Path, db_path: Path, staging: Path, auto_queue: bool = False) -> None:
    path.write_text(
        "\n".join(
            [
                "[paths]",
                f'db = "{db_path}"',
                "[web]",
                'bind = "127.0.0.1"',
                "port = 8090",
                "[scan]",
                'roots = ["/tmp"]',
                "[encode]",
                f'staging_dir = "{staging}"',
                "staging_cap_gb = 500",
                "min_free_gb = 1",
                "max_workers = 1",
                "max_hw_encodes = 1",
                "max_cpu_encodes = 1",
                "[auto_queue]",
                f"enabled = {'true' if auto_queue else 'false'}",
                "min_pct = 30.0",
                "max_queued = 5",
                "max_pending_review = 10",
                "min_free_gb = 0.0",
                "settle_minutes = 0.0",
                "skip_hdr = true",
                "",
            ]
        ),
        encoding="utf-8",
    )


def _init_db(db_path: Path) -> sqlite3.Connection:
    conn = vddb.connect(db_path, init=True)
    return conn


def _add_file(conn: sqlite3.Connection, path: str, *, eligible: bool = False) -> None:
    now = time.time() - 3600
    conn.execute(
        """
        INSERT INTO files (path, root, size_bytes, duration_sec, width, height, video_codec,
                           video_bitrate, audio_codecs, mtime, dir_writable)
        VALUES (?, '/tmp', ?, 60, 1920, 1080, 'h264', 8000, '["aac"]', ?, 1)
        """,
        (path, 2_000_000_000 if eligible else 1000, now),
    )
    if eligible:
        conn.execute(
            """
            INSERT INTO decisions (path, decision, estimate_bytes, decided_at)
            VALUES (?, 'bloated', ?, ?)
            """,
            (path, 800_000_000, now),
        )
    conn.commit()


def _add_job(conn: sqlite3.Connection, path: str, state: str = "queued") -> int:
    cur = conn.execute(
        "INSERT INTO jobs (path, state, selected_at, priority, preset) VALUES (?, ?, ?, 10, 'auto')",
        (path, state, time.time()),
    )
    conn.commit()
    return int(cur.lastrowid)


def _job_state(db_path: Path, job_id: int) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return str(row[0]) if row else ""
    finally:
        conn.close()


def _queued_count(db_path: Path) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        return int(conn.execute("SELECT COUNT(*) FROM jobs WHERE state = 'queued'").fetchone()[0])
    finally:
        conn.close()


class WorkerCtlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "vd.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_pause_clears_drain_and_start_clears_both(self):
        workerctl.set_worker_draining(self.db, True)
        self.assertTrue(workerctl.worker_is_draining(self.db))
        workerctl.set_worker_paused(self.db, True)
        self.assertTrue(workerctl.worker_is_paused(self.db))
        self.assertFalse(workerctl.worker_is_draining(self.db))
        self.assertFalse(workerctl.worker_draining_path(self.db).exists())
        workerctl.set_worker_paused(self.db, False)
        self.assertFalse(workerctl.worker_is_paused(self.db))
        self.assertFalse(workerctl.worker_holds_claims(self.db))

    def test_pause_wins_over_drain_flag(self):
        workerctl.set_worker_draining(self.db, True)
        workerctl.worker_paused_path(self.db).write_text("1\n", encoding="utf-8")
        self.assertTrue(workerctl.worker_is_paused(self.db))
        self.assertFalse(workerctl.worker_is_draining(self.db))
        self.assertTrue(workerctl.worker_holds_claims(self.db))

    def test_complete_drain_pauses_and_cancel_during_complete_does_not_pause(self):
        workerctl.set_worker_draining(self.db, True)
        self.assertTrue(workerctl.complete_drain_if_idle(self.db))
        self.assertTrue(workerctl.worker_is_paused(self.db))
        self.assertFalse(workerctl.worker_draining_path(self.db).exists())

        workerctl.set_worker_paused(self.db, False)
        workerctl.set_worker_draining(self.db, True)
        workerctl.set_worker_draining(self.db, False)
        self.assertFalse(workerctl.complete_drain_if_idle(self.db))
        self.assertFalse(workerctl.worker_is_paused(self.db))

    def test_drain_ignored_while_paused(self):
        workerctl.set_worker_paused(self.db, True)
        workerctl.set_worker_draining(self.db, True)
        self.assertTrue(workerctl.worker_is_paused(self.db))
        self.assertFalse(workerctl.worker_draining_path(self.db).exists())


class WebDrainApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = base / "vd.db"
        self.staging = base / "work"
        self.staging.mkdir()
        self.cfg = base / "config.toml"
        _write_config(self.cfg, self.db, self.staging)
        conn = _init_db(self.db)
        conn.close()
        VD_WEB.Handler.db_path = str(self.db)
        VD_WEB.Handler.config_path = str(self.cfg)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), VD_WEB.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.lock_fh = None

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        if self.lock_fh is not None:
            try:
                self.lock_fh.close()
            except OSError:
                pass
        self.tmp.cleanup()

    def _hold_encode_lock(self):
        lock_path = self.db.parent / "encode.lock"
        self.lock_fh = open(lock_path, "a+")
        import fcntl
        fcntl.flock(self.lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _req(self, method: str, path: str, body: dict | None = None, csrf: bool = True):
        data = None if body is None and method == "GET" else json.dumps(body or {}).encode()
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if method != "GET":
            headers["Content-Type"] = "application/json"
            if csrf:
                headers["X-VD-Request"] = "1"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                if "json" in ctype:
                    return resp.status, json.loads(raw.decode())
                return resp.status, raw.decode()
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                parsed = json.loads(raw.decode())
            except ValueError:
                parsed = raw.decode()
            return e.code, parsed

    def test_html_has_drain_controls_and_pool_hints(self):
        status, html = self._req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn('id="enc-drain"', html)
        self.assertIn("Finish &amp; Stop", html)
        self.assertIn('id="enc-drain-cancel"', html)
        self.assertIn("Keep Running", html)
        self.assertIn("Finishing…", html)
        self.assertNotIn("Cancel drain", html)
        self.assertNotIn("Stop after current", html)
        self.assertNotIn('"Draining"', html)
        self.assertNotIn("Draining —", html)
        self.assertNotIn("Draining:", html)
        self.assertIn('id="cfg-enc-pool-hint"', html)
        self.assertIn("restart the vd-encode daemon", html)
        self.assertIn("Max concurrent jobs is the total number of worker slots", html)
        self.assertIn("cfg-enc-maxworkers", html)
        self.assertIn("cfg-enc-maxhw", html)
        self.assertIn("cfg-enc-maxcpu", html)

    def test_html_header_places_updated_then_scan_then_start_encode(self):
        status, html = self._req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn('id="hdr-start-encode"', html)
        self.assertIn("Start Encode", html)
        i_ref = html.find('id="refreshed"')
        i_scan = html.find('id="scannow"')
        i_start = html.find('id="hdr-start-encode"')
        self.assertGreater(i_ref, 0)
        self.assertGreater(i_scan, i_ref)
        self.assertGreater(i_start, i_scan)
        self.assertIn('id="enc-start"', html)
        self.assertIn("Start Worker", html)

    def test_drain_requires_csrf(self):
        status, body = self._req("POST", "/api/encode/drain", csrf=False)
        self.assertEqual(status, 403)
        self.assertIn("X-VD-Request", body.get("error", ""))

    def test_drain_idle_pauses_immediately_and_start_resumes(self):
        status, body = self._req("POST", "/api/encode/drain")
        self.assertEqual(status, 200)
        self.assertTrue(body["paused"])
        self.assertFalse(body["draining"])
        st_code, st = self._req("GET", "/api/encode/status")
        self.assertEqual(st_code, 200)
        self.assertTrue(st["worker_paused"])
        self.assertFalse(st["worker_draining"])
        status, body = self._req("POST", "/api/encode/start")
        self.assertEqual(status, 200)
        self.assertFalse(body["paused"])
        self.assertFalse(workerctl.worker_is_paused(self.db))

    def test_drain_with_active_job_then_cancel_or_stop(self):
        self._hold_encode_lock()
        conn = sqlite3.connect(str(self.db))
        _add_file(conn, "/tmp/a.mkv")
        job_id = _add_job(conn, "/tmp/a.mkv", "running")
        conn.close()

        status, body = self._req("POST", "/api/encode/drain")
        self.assertEqual(status, 200)
        self.assertTrue(body["draining"])
        self.assertFalse(body["paused"])
        self.assertNotIn("drain", body["message"].lower())
        self.assertIn("Finishing", body["message"])
        _, st = self._req("GET", "/api/encode/status")
        self.assertTrue(st["worker_draining"])
        self.assertFalse(st["worker_paused"])
        self.assertEqual(st["daemon_state"]["key"], "draining")
        self.assertEqual(_job_state(self.db, job_id), "running")

        status, body = self._req("POST", "/api/encode/drain/cancel")
        self.assertEqual(status, 200)
        self.assertFalse(body["draining"])
        self.assertNotIn("drain", body["message"].lower())
        self.assertFalse(workerctl.worker_holds_claims(self.db))

        self._req("POST", "/api/encode/drain")
        status, body = self._req("POST", "/api/encode/stop")
        self.assertEqual(status, 200)
        self.assertTrue(body["paused"])
        self.assertFalse(workerctl.worker_is_draining(self.db))
        self.assertTrue(workerctl.worker_is_paused(self.db))

    def test_drain_while_paused_stays_paused(self):
        self._req("POST", "/api/encode/stop")
        status, body = self._req("POST", "/api/encode/drain")
        self.assertEqual(status, 200)
        self.assertTrue(body["paused"])
        self.assertFalse(body["draining"])


class DaemonDrainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = base / "vd.db"
        self.staging = base / "work"
        self.staging.mkdir()
        self.markers = base / "markers"
        self.markers.mkdir()
        self.cfg = base / "config.toml"
        self.proc = None

    def tearDown(self):
        self._stop_daemon()
        self.tmp.cleanup()

    def _start_daemon(self, auto_queue: bool = False):
        _write_config(self.cfg, self.db, self.staging, auto_queue=auto_queue)
        env = os.environ.copy()
        env["VD_TEST_MARKERS"] = str(self.markers)
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "tests" / "fake_encode_daemon.py"),
                "--config", str(self.cfg),
                "--db", str(self.db),
                "--staging-dir", str(self.staging),
                "--daemon",
            ],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def _stop_daemon(self):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()
        self.proc = None

    def _wait(self, pred, timeout=8.0, msg="condition"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return
            if self.proc is not None and self.proc.poll() is not None:
                err = self.proc.stderr.read().decode() if self.proc.stderr else ""
                out = self.proc.stdout.read().decode() if self.proc.stdout else ""
                self.fail(f"daemon exited while waiting for {msg}: {out}\n{err}")
            time.sleep(0.05)
        err = ""
        if self.proc is not None and self.proc.stderr:
            # Non-blocking leftover is not available; include states instead.
            err = f" paused={workerctl.worker_is_paused(self.db)} draining={workerctl.worker_is_draining(self.db)}"
        self.fail(f"timed out waiting for {msg}.{err}")

    def _seed_two_jobs(self, extra_eligible: bool = False):
        conn = _init_db(self.db)
        _add_file(conn, "/tmp/one.mkv")
        _add_file(conn, "/tmp/two.mkv")
        j1 = _add_job(conn, "/tmp/one.mkv")
        j2 = _add_job(conn, "/tmp/two.mkv")
        if extra_eligible:
            _add_file(conn, "/tmp/auto.mkv", eligible=True)
        conn.close()
        return j1, j2

    def test_drain_lets_current_job_finish_then_pauses_without_claiming_next(self):
        j1, j2 = self._seed_two_jobs()
        self._start_daemon()
        self._wait(lambda: (self.markers / f"started-{j1}").exists(), msg="job 1 start")
        workerctl.set_worker_draining(self.db, True)
        time.sleep(1.3)
        self.assertEqual(_job_state(self.db, j1), "running")
        self.assertEqual(_job_state(self.db, j2), "queued")
        self.assertFalse((self.markers / f"canceled-{j1}").exists())
        (self.markers / f"release-{j1}").write_text("1\n", encoding="utf-8")
        self._wait(lambda: (self.markers / f"finished-{j1}").exists(), msg="job 1 finish")
        self._wait(lambda: workerctl.worker_is_paused(self.db), msg="drain to pause")
        self.assertFalse(workerctl.worker_draining_path(self.db).exists())
        self.assertEqual(_job_state(self.db, j1), "completed")
        self.assertEqual(_job_state(self.db, j2), "queued")
        self.assertFalse((self.markers / f"started-{j2}").exists())

        workerctl.set_worker_paused(self.db, False)
        self._wait(lambda: (self.markers / f"started-{j2}").exists(), msg="job 2 start after resume")

    def test_cancel_drain_resumes_claiming(self):
        j1, j2 = self._seed_two_jobs()
        self._start_daemon()
        self._wait(lambda: (self.markers / f"started-{j1}").exists(), msg="job 1 start")
        workerctl.set_worker_draining(self.db, True)
        time.sleep(1.2)
        self.assertEqual(_job_state(self.db, j2), "queued")
        workerctl.set_worker_draining(self.db, False)
        (self.markers / f"release-{j1}").write_text("1\n", encoding="utf-8")
        self._wait(lambda: (self.markers / f"started-{j2}").exists(), msg="job 2 claimed after cancel drain")
        self.assertFalse(workerctl.worker_is_paused(self.db))

    def test_immediate_stop_still_cancels_active_job(self):
        j1, j2 = self._seed_two_jobs()
        self._start_daemon()
        self._wait(lambda: (self.markers / f"started-{j1}").exists(), msg="job 1 start")
        workerctl.set_worker_paused(self.db, True)
        self._wait(lambda: (self.markers / f"canceled-{j1}").exists(), msg="job 1 canceled")
        self.assertEqual(_job_state(self.db, j1), "canceled")
        self.assertEqual(_job_state(self.db, j2), "queued")
        self._wait(lambda: workerctl.worker_is_paused(self.db), msg="pause flag")

    def test_drain_blocks_auto_queue_top_up(self):
        j1, j2 = self._seed_two_jobs(extra_eligible=True)
        self._start_daemon(auto_queue=True)
        self._wait(lambda: (self.markers / f"started-{j1}").exists(), msg="job 1 start")
        workerctl.set_worker_draining(self.db, True)
        (self.markers / f"release-{j1}").write_text("1\n", encoding="utf-8")
        self._wait(lambda: workerctl.worker_is_paused(self.db), msg="drain to pause")
        time.sleep(1.2)
        conn = sqlite3.connect(str(self.db))
        auto_jobs = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE path = '/tmp/auto.mkv'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(auto_jobs, 0)
        self.assertEqual(_job_state(self.db, j2), "queued")

    def test_restart_while_draining_with_no_active_jobs_pauses(self):
        conn = _init_db(self.db)
        conn.close()
        workerctl.set_worker_draining(self.db, True)
        self._start_daemon()
        self._wait(lambda: workerctl.worker_is_paused(self.db), msg="restart drain completion")
        self.assertFalse(workerctl.worker_is_draining(self.db))


if __name__ == "__main__":
    unittest.main()
