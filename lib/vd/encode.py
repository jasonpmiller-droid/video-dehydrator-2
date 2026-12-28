"""vd-encode engine: ffmpeg transcoding, structural + libvmaf gates, safe swap & undo."""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import select
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from vd.core import (
    assess_heavy_audio,
    check_dir_writable,
    is_heavy_audio_codec,
    normalize_lang_code,
    parse_keep_languages,
    short_audio_codec_label,
)
from pathlib import Path
from typing import Callable

from vd import config as vdcfg
from vd import db as vddb
from vd import platform as vdplat

try:
    from vd import thermal as vdthermal
except Exception:
    vdthermal = None


# Input protocols ffmpeg/ffprobe may use. Media is always a local file (or pipe),
# so playlists/manifests cannot make the tools open network URLs (e.g. HLS, http).
MEDIA_PROTOCOL_WHITELIST = ("-protocol_whitelist", "file,pipe")


def _media_cmd(cmd: list) -> list:
    """Return cmd with '-protocol_whitelist file,pipe' applied to every input.

    ffmpeg: inserted right before each '-i'. ffprobe: inserted before the
    trailing input path (or before a '--' separator preceding it).
    """
    cmd = [str(c) for c in cmd]
    if len(cmd) < 2 or "-protocol_whitelist" in cmd:
        return cmd
    name = Path(cmd[0]).name.lower()
    if "ffmpeg" not in name and "ffprobe" not in name:
        return cmd
    out: list[str] = []
    saw_input_flag = False
    for tok in cmd:
        if tok == "-i":
            out.extend(MEDIA_PROTOCOL_WHITELIST)
            saw_input_flag = True
        out.append(tok)
    if not saw_input_flag:
        # ffprobe-style positional input at the end.
        idx = len(out) - 1
        if idx >= 2 and out[idx - 1] == "--":
            idx -= 1
        out[idx:idx] = list(MEDIA_PROTOCOL_WHITELIST)
    return out


def _run_media(cmd, **kwargs):
    return subprocess.run(_media_cmd(cmd), **kwargs)


def _popen_media(cmd, **kwargs):
    return subprocess.Popen(_media_cmd(cmd), **kwargs)



def read_power_watts() -> float | None:
    """Read live system input power (Watts) from AppleSmartBattery via ioreg (no sudo)."""
    if sys.platform.startswith("linux"):
        # No generic system-power sensor on Linux; report NVIDIA GPU draw when available.
        if vdthermal is None:
            return None
        try:
            return vdthermal.get_linux_telemetry().get("gpu_watts")
        except Exception:
            return None
    try:
        r = subprocess.run(
            ["/usr/sbin/ioreg", "-rn", "AppleSmartBattery"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode != 0:
            return None
        out = r.stdout
        m = re.search(r'"PowerTelemetryData"\s*=\s*\{([^}]+)\}', out)
        if m:
            blob = m.group(1)
            for key in ("SystemPowerIn", "SystemLoad"):
                km = re.search(r'"' + key + r'"\s*=\s*(\d+)', blob)
                if km:
                    mw = int(km.group(1))
                    if 0 <= mw < 500_000:
                        return round(mw / 1000.0, 2)
    except Exception:
        return None
    return None


def read_system_telemetry() -> dict:
    """Fast non-root power + battery + CPU/GPU thermal telemetry."""
    info: dict = {
        "power_watts": None,
        "battery_pct": None,
        "external_connected": None,
        "cpu_temp": None,
        "gpu_temp": None,
    }
    if sys.platform.startswith("linux"):
        info.update({"power_source": "AC", "external_connected": True, "gpu_watts": None,
                     "power_kind": None})
        if vdthermal is not None:
            try:
                lin = vdthermal.get_linux_telemetry()
                info["power_source"] = lin["power_source"]
                info["external_connected"] = lin["external_connected"]
                info["battery_pct"] = lin["battery_pct"]
                info["cpu_temp"] = lin["cpu"]
                info["gpu_temp"] = lin["gpu"]
                info["gpu_watts"] = lin["gpu_watts"]
                if lin["gpu_watts"] is not None:
                    info["power_watts"] = lin["gpu_watts"]
                    info["power_kind"] = "gpu"
            except Exception:
                pass
        return info
    try:
        r = subprocess.run(
            ["/usr/sbin/ioreg", "-rn", "AppleSmartBattery"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0:
            out = r.stdout
            m = re.search(r'"PowerTelemetryData"\s*=\s*\{([^}]+)\}', out)
            if m:
                blob = m.group(1)
                for key in ("SystemPowerIn", "SystemLoad"):
                    km = re.search(r'"' + key + r'"\s*=\s*(\d+)', blob)
                    if km:
                        mw = int(km.group(1))
                        if 0 <= mw < 500_000:
                            info["power_watts"] = round(mw / 1000.0, 2)
                            break
            cm = re.search(r'"CurrentCapacity"\s*=\s*(\d+)', out)
            if cm:
                info["battery_pct"] = int(cm.group(1))
            em = re.search(r'"ExternalConnected"\s*=\s*(Yes|No)', out)
            if em:
                info["external_connected"] = (em.group(1) == "Yes")
    except Exception:
        pass

    if vdthermal is not None:
        try:
            cg = vdthermal.get_cpu_gpu_temps()
            if "cpu" in cg:
                info["cpu_temp"] = round(float(cg["cpu"]), 1)
            if "gpu" in cg:
                info["gpu_temp"] = round(float(cg["gpu"]), 1)
        except Exception:
            pass
    return info


def staging_usage(staging_dir: str | Path, cap_gb: float, min_free_gb: float) -> dict:
    """Compute staging directory size, filesystem free space, and whether cap is reached."""
    p = Path(staging_dir)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    ensure_staging_marker(p)

    used_bytes = 0
    if p.exists():
        for root, _dirs, files in os.walk(p):
            for fn in files:
                try:
                    used_bytes += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass

    free_bytes = 0
    try:
        st = os.statvfs(str(p if p.exists() else p.parent))
        free_bytes = int(st.f_bavail * st.f_frsize)
    except OSError:
        pass

    cap_bytes = int(max(0.0, float(cap_gb)) * (1024 ** 3))
    min_free_bytes = int(max(0.0, float(min_free_gb)) * (1024 ** 3))
    capped = False
    reason = ""
    if cap_bytes > 0 and used_bytes >= cap_bytes:
        capped = True
        reason = f"staging cap reached ({used_bytes / (1024**3):.1f} / {cap_gb:g} GB)"
    elif min_free_bytes > 0 and free_bytes < min_free_bytes:
        capped = True
        reason = f"low disk space ({free_bytes / (1024**3):.1f} GB free < {min_free_gb:g} GB min)"

    return {
        "staging_dir": str(p),
        "used_bytes": used_bytes,
        "cap_bytes": cap_bytes,
        "free_bytes": free_bytes,
        "min_free_bytes": min_free_bytes,
        "capped": capped,
        "reason": reason,
    }


def encode_lock_held(lock_path: str | Path) -> bool:
    p = Path(lock_path)
    if not p.exists():
        return False
    try:
        with open(p, "r") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def pid_is_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (ValueError, TypeError, OSError):
        return False


def _tail_file(path: Path, max_lines: int = 8, max_chars: int = 500) -> str:
    try:
        if not path.exists():
            return ""
        lines = [ln.strip() for ln in path.read_text(errors="replace").splitlines() if ln.strip()]
        if not lines:
            return ""
        return " | ".join(lines[-max_lines:])[-max_chars:]
    except OSError:
        return ""


def reconcile_dead_worker(
    conn: sqlite3.Connection,
    db_path: str | Path | None = None,
    ignore_lock: bool = False,
) -> bool:
    """Detect a dead vd-encode worker and reconcile stuck running status/jobs.

    Returns True if dead/orphaned state was reconciled.
    """
    lock_held = False
    err_path: Path | None = None
    if db_path is not None:
        base = Path(db_path).parent
        err_path = base / "encode.err"
        if not ignore_lock:
            lock_held = encode_lock_held(base / "encode.lock")

    if lock_held:
        return False

    changed = False
    st = conn.execute("SELECT * FROM encode_status WHERE id = 1").fetchone()
    err_tail = _tail_file(err_path) if err_path else ""
    now = time.time()

    if st and st["state"] in ("running", "starting"):
        pid = st["pid"]
        alive = pid_is_alive(pid) if not ignore_lock else False
        if not alive:
            msg = f"worker exited unexpectedly (pid {pid})"
            if err_tail:
                msg = f"{msg}: {err_tail}"
            msg = msg[:500]
            vddb.set_encode_status(
                conn,
                pid=None,
                state="dead",
                stage="dead",
                fps=None,
                speed=None,
                eta_sec=None,
                message=msg,
            )
            stuck = conn.execute(
                "SELECT id, path FROM jobs WHERE state IN ('running', 'encoding', 'validating')"
            ).fetchall()
            for r in stuck:
                conn.execute(
                    """
                    UPDATE jobs
                       SET state = 'failed', stage = 'failed', finished_at = ?,
                           error = ?, failure_reason = ?
                     WHERE id = ?
                    """,
                    (now, msg, msg, r["id"]),
                )
            vddb.add_event(conn, "encode_worker_dead", st["current_path"] or "", msg[:400])
            conn.commit()
            return True

    # Also clean up any orphaned running jobs if no worker is running
    stuck = conn.execute(
        "SELECT id, path FROM jobs WHERE state IN ('running', 'encoding', 'validating')"
    ).fetchall()
    if stuck:
        msg = "worker exited unexpectedly" + (f": {err_tail}" if err_tail else "")
        msg = msg[:500]
        for r in stuck:
            conn.execute(
                """
                UPDATE jobs
                   SET state = 'failed', stage = 'failed', finished_at = ?,
                       error = ?, failure_reason = ?
                 WHERE id = ?
                """,
                (now, msg, msg, r["id"]),
            )
            vddb.add_event(conn, "encode_worker_dead", r["path"] or "", msg[:400])
        conn.commit()
        changed = True
    return changed


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return 24.0
    if "/" in rate_str:
        a, b = rate_str.split("/", 1)
        try:
            fa, fb = float(a), float(b)
            if fb > 0 and fa > 0:
                return fa / fb
        except ValueError:
            pass
    try:
        v = float(rate_str)
        return v if v > 0 else 24.0
    except ValueError:
        return 24.0


def probe_media(ffprobe_bin: str, path: str | Path, timeout: int = 45) -> dict:
    """Run ffprobe and return structured stream/format/chapter metadata."""
    cmd = [
        ffprobe_bin, "-v", "error",
        "-show_format", "-show_streams", "-show_chapters",
        "-of", "json", str(path),
    ]
    r = _run_media(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed ({r.returncode}): {(r.stderr or '').strip()[:300]}")
    data = json.loads(r.stdout or "{}")
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    chapters = data.get("chapters") or []

    vstream = next((s for s in streams if s.get("codec_type") == "video"
                    and not (s.get("disposition") or {}).get("attached_pic")), None)
    if not vstream:
        raise RuntimeError("no video stream found")

    dur = 0.0
    for cand in (fmt.get("duration"), vstream.get("duration")):
        if cand is not None:
            try:
                dur = float(cand)
                if dur > 0:
                    break
            except (TypeError, ValueError):
                pass

    def _stream_bitrate(st: dict, st_tags: dict) -> int:
        for cand in (st.get("bit_rate"), st_tags.get("BPS"), st_tags.get("BPS-eng")):
            if cand is not None:
                try:
                    v = int(float(str(cand).strip()))
                    if v > 0:
                        return v
                except (TypeError, ValueError):
                    pass
        for tk, tv in st_tags.items():
            if str(tk).upper().startswith("BPS-") and tv is not None:
                try:
                    v = int(float(str(tv).strip()))
                    if v > 0:
                        return v
                except (TypeError, ValueError):
                    pass
        codec_l = (st.get("codec_name") or "").lower()
        if codec_l.startswith("pcm"):
            try:
                sr = int(st.get("sample_rate") or 0)
                ch = int(st.get("channels") or 0)
                bps = int(st.get("bits_per_sample") or st.get("bits_per_raw_sample") or 16)
                if sr > 0 and ch > 0 and bps > 0:
                    return sr * ch * bps
            except (TypeError, ValueError):
                pass
        return 0

    audio_streams = []
    subtitle_streams = []
    for s in streams:
        ct = s.get("codec_type")
        tags = s.get("tags") or {}
        disp = s.get("disposition") or {}
        if ct == "audio":
            lang = tags.get("language") or ""
            audio_streams.append({
                "index": int(s.get("index") or 0),
                "audio_idx": len(audio_streams),
                "codec": s.get("codec_name") or "",
                "channels": int(s.get("channels") or 0),
                "channel_layout": s.get("channel_layout") or "",
                "bit_rate": _stream_bitrate(s, tags),
                "lang": lang,
                "language": lang,
                "disposition": {
                    "default": bool(disp.get("default")),
                    "forced": bool(disp.get("forced")),
                },
                "title": tags.get("title") or "",
            })
        elif ct == "subtitle":
            subtitle_streams.append({
                "index": int(s.get("index") or 0),
                "sub_idx": len(subtitle_streams),
                "codec": s.get("codec_name") or "",
                "language": tags.get("language") or "",
                "disposition": {
                    "default": bool(disp.get("default")),
                    "forced": bool(disp.get("forced")),
                },
                "title": tags.get("title") or "",
            })
    sub_count = len(subtitle_streams)

    def _clean_color(v):
        if not v or str(v).lower() in ("unknown", "unspecified", "reserved"):
            return ""
        return str(v)

    nb_frames: int | None = None
    vtags = vstream.get("tags") or {}
    for cand in (
        vstream.get("nb_frames"),
        vstream.get("nb_read_frames"),
        vtags.get("NUMBER_OF_FRAMES"),
        vtags.get("NUMBER_OF_FRAMES-eng"),
    ):
        if cand is not None:
            try:
                val = int(str(cand).strip())
                if val > 0:
                    nb_frames = val
                    break
            except (TypeError, ValueError):
                pass

    return {
        "path": str(path),
        "size_bytes": os.path.getsize(path),
        "duration": dur,
        "width": int(vstream.get("width") or 0),
        "height": int(vstream.get("height") or 0),
        "video_codec": vstream.get("codec_name") or "",
        "pix_fmt": vstream.get("pix_fmt") or "",
        "fps": _parse_fps(vstream.get("avg_frame_rate") or vstream.get("r_frame_rate")),
        "nb_frames": nb_frames,
        "color_primaries": _clean_color(vstream.get("color_primaries")),
        "color_transfer": _clean_color(vstream.get("color_transfer")),
        "color_space": _clean_color(vstream.get("color_space")),
        "color_range": _clean_color(vstream.get("color_range")),
        "audio_streams": audio_streams,
        "subtitle_streams": subtitle_streams,
        "sub_count": sub_count,
        "chapter_count": len(chapters),
    }


def probe_frame_count(
    ffprobe_bin: str,
    path: str | Path,
    probe_info: dict,
    timeout: int = 90,
) -> tuple[int | None, str]:
    """Return (frame_count, source) using metadata first, then fast -count_packets, then fps*duration."""
    if probe_info.get("nb_frames") and int(probe_info["nb_frames"]) > 0:
        return int(probe_info["nb_frames"]), "metadata"
    try:
        r = _run_media(
            [
                ffprobe_bin, "-v", "error",
                "-select_streams", "v:0",
                "-count_packets",
                "-show_entries", "stream=nb_read_packets",
                "-of", "default=nw=1:nk=1",
                str(path),
            ],
            capture_output=True, text=True, timeout=timeout,
        )
        if r.returncode == 0:
            for line in (r.stdout or "").splitlines():
                line = line.strip()
                if line.isdigit() and int(line) > 0:
                    return int(line), "packets"
    except Exception:
        pass
    dur = float(probe_info.get("duration") or 0.0)
    fps = float(probe_info.get("fps") or 0.0)
    if dur > 0 and fps > 0:
        return int(round(dur * fps)), "estimated"
    return None, "unknown"


_AAC_ENCODER_CACHE: dict[str, str] = {}


def detect_aac_encoder(ffmpeg_bin: str) -> str:
    """Return 'aac_at' (Apple AudioToolbox) if supported by ffmpeg_bin, else 'aac'."""
    key = str(ffmpeg_bin or "ffmpeg")
    if key in _AAC_ENCODER_CACHE:
        return _AAC_ENCODER_CACHE[key]
    enc = "aac"
    try:
        r = subprocess.run(
            [key, "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0 and re.search(r"^\s*A\S*\s+aac_at\b", r.stdout or "", re.M):
            enc = "aac_at"
    except Exception:
        enc = "aac"
    _AAC_ENCODER_CACHE[key] = enc
    return enc


def channel_label_for_count(channels: int, layout: str = "") -> str:
    ch = int(channels or 0)
    lay = (layout or "").lower()
    if "7.1" in lay or ch == 8:
        return "7.1"
    if "5.1" in lay or ch == 6:
        return "5.1"
    if "2.1" in lay or ch == 3:
        return "2.1"
    if ch == 2:
        return "Stereo"
    if ch == 1:
        return "Mono"
    if ch > 0:
        return f"{ch}ch"
    return "—"


def parse_audio_plan_json(raw: str | dict | None) -> dict | None:
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw if (raw.get("audio") or raw.get("subtitles")) else None
    try:
        data = json.loads(str(raw))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data if (data.get("audio") or data.get("subtitles")) else None


def validate_audio_plan(
    audio_plan: dict | None,
    audio_stream_count: int | None = None,
) -> dict | None:
    if not audio_plan:
        return None
    if not isinstance(audio_plan, dict):
        raise ValueError("audio_plan must be a JSON object")
    raw_audio = audio_plan.get("audio")
    raw_subs = audio_plan.get("subtitles")
    norm_audio: list[dict] = []
    if raw_audio is not None:
        if not isinstance(raw_audio, list):
            raise ValueError("audio_plan.audio must be a list")
        seen_pos: set[int] = set()
        for item in raw_audio:
            if not isinstance(item, dict):
                raise ValueError("audio_plan.audio entries must be objects")
            pos = int(item.get("stream_pos"))
            if pos < 0 or pos in seen_pos:
                raise ValueError(f"invalid or duplicate audio stream_pos: {pos}")
            seen_pos.add(pos)
            action = str(item.get("action") or "copy").strip().lower()
            if action not in ("copy", "aac", "drop"):
                raise ValueError(f"invalid audio action: {action}")
            entry: dict = {"stream_pos": pos, "action": action}
            if action == "aac" and item.get("bitrate_kbps") is not None:
                br = int(item["bitrate_kbps"])
                if br < 64 or br > 640:
                    raise ValueError(f"invalid AAC bitrate_kbps: {br}")
                entry["bitrate_kbps"] = br
            norm_audio.append(entry)
        if norm_audio and all(x["action"] == "drop" for x in norm_audio):
            if audio_stream_count is None or audio_stream_count > 0:
                raise ValueError("At least one audio track must be kept (cannot drop all audio tracks)")

    norm_subs: list[dict] = []
    if raw_subs is not None:
        if not isinstance(raw_subs, list):
            raise ValueError("audio_plan.subtitles must be a list")
        seen_s: set[int] = set()
        for item in raw_subs:
            if not isinstance(item, dict):
                raise ValueError("audio_plan.subtitles entries must be objects")
            pos = int(item.get("stream_pos"))
            if pos < 0 or pos in seen_s:
                raise ValueError(f"invalid or duplicate subtitle stream_pos: {pos}")
            seen_s.add(pos)
            action = str(item.get("action") or "keep").strip().lower()
            if action not in ("keep", "drop"):
                raise ValueError(f"invalid subtitle action: {action}")
            norm_subs.append({"stream_pos": pos, "action": action})

    if not norm_audio and not norm_subs:
        return None
    out: dict = {"audio": norm_audio, "subtitles": norm_subs}
    if audio_plan.get("summary"):
        out["summary"] = str(audio_plan["summary"]).strip()[:240]
    return out


def plan_audio_sub_args(
    src_probe: dict,
    enc_cfg: dict,
    aac_encoder: str = "aac",
    audio_plan: dict | None = None,
) -> dict:
    """Plan ffmpeg -map and audio/subtitle codec args according to audio/language policies.

    When all policies are off, returns the default byte-for-byte copy mapping.
    """
    filter_audio = bool(enc_cfg.get("audio_filter_languages", False))
    filter_subs = bool(enc_cfg.get("sub_filter_languages", False))
    compress_heavy = bool(enc_cfg.get("audio_compress_heavy", False))
    keep_langs = parse_keep_languages(enc_cfg.get("keep_languages", "eng,spa,und"))
    heavy_kbps = int(enc_cfg.get("audio_heavy_kbps", 384) or 384)
    stereo_kbps = int(enc_cfg.get("audio_aac_stereo_kbps", 192) or 192)
    surround_kbps = int(enc_cfg.get("audio_aac_surround_kbps", 384) or 384)

    duration = float(src_probe.get("duration") or 0.0)
    audio_streams = list(src_probe.get("audio_streams") or [])
    sub_streams = list(src_probe.get("subtitle_streams") or [])
    sub_count = int(src_probe.get("sub_count") if src_probe.get("sub_count") is not None else len(sub_streams))

    def _est_orig_stream_bps(s: dict) -> int:
        br = int(s.get("bit_rate") or 0)
        if br > 0:
            return br
        c = str(s.get("codec") or "").lower()
        ch = int(s.get("channels") or 2)
        if c.startswith("pcm"):
            return 48000 * max(1, ch) * 16
        if c in ("truehd", "mlp"):
            return 3000000
        if c == "flac":
            return 1000000 if ch <= 2 else 2000000
        if c.startswith("dts"):
            return 1509000 if ch > 2 else 768000
        if c in ("ac3", "eac3"):
            return 448000 if ch > 2 else 192000
        return 192000 if ch <= 2 else 384000

    orig_audio_bytes = 0.0
    if duration > 0:
        for s in audio_streams:
            orig_audio_bytes += (_est_orig_stream_bps(s) / 8.0) * duration

    custom_plan = parse_audio_plan_json(audio_plan)
    if custom_plan:
        audio_by_pos = {
            int(item["stream_pos"]): item
            for item in (custom_plan.get("audio") or [])
            if isinstance(item, dict) and item.get("stream_pos") is not None
        }
        track_actions: list[tuple[int, str, dict | None]] = []
        for i, s in enumerate(audio_streams):
            spec = audio_by_pos.get(i)
            act = str((spec or {}).get("action") or "copy").strip().lower()
            if act not in ("copy", "aac", "drop"):
                act = "copy"
            track_actions.append((i, act, spec))

        if audio_streams and all(act == "drop" for _, act, _ in track_actions):
            track_actions[0] = (0, "copy", audio_by_pos.get(0))

        kept_audio_indices: list[int] = []
        dropped_audio_indices: list[int] = []
        audio_map_args: list[str] = []
        audio_codec_args: list[str] = []
        expected_audio: list[dict] = []
        actions: list[str] = []
        summary_parts: list[str] = []
        est_audio_bytes = 0.0
        any_transcoded = False

        for in_idx, act, spec in track_actions:
            s = audio_streams[in_idx]
            codec = str(s.get("codec") or "").lower()
            ch = int(s.get("channels") or 0)
            ch_lbl = channel_label_for_count(ch, s.get("channel_layout") or "")
            short_c = short_audio_codec_label(codec)
            if act == "drop":
                dropped_audio_indices.append(in_idx)
                summary_parts.append(f"drop {short_c}")
                continue
            out_idx = len(kept_audio_indices)
            kept_audio_indices.append(in_idx)
            audio_map_args += ["-map", f"0:a:{in_idx}"]
            if act == "aac":
                any_transcoded = True
                target_ch = 6 if ch > 6 else (ch if ch > 0 else 2)
                req_kbps = (spec or {}).get("bitrate_kbps")
                if req_kbps is not None and int(req_kbps) > 0:
                    target_kbps = max(64, min(640, int(req_kbps)))
                else:
                    target_kbps = surround_kbps if target_ch > 2 else stereo_kbps
                audio_codec_args += [
                    f"-c:a:{out_idx}", aac_encoder,
                    f"-b:a:{out_idx}", f"{target_kbps}k",
                ]
                if ch > 6:
                    audio_codec_args += [f"-ac:a:{out_idx}", "6"]
                expected_audio.append({
                    "in_idx": in_idx,
                    "codec": "aac",
                    "expected_channels": target_ch,
                    "channel_layout": s.get("channel_layout") or "",
                    "transcoded": True,
                    "target_kbps": target_kbps,
                })
                actions.append(f"{short_c}→AAC {target_kbps}k")
                summary_parts.append(f"{short_c}→AAC {target_kbps}k")
                if duration > 0:
                    est_audio_bytes += (target_kbps * 1000.0 / 8.0) * duration
            else:
                audio_codec_args += [f"-c:a:{out_idx}", "copy"]
                expected_audio.append({
                    "in_idx": in_idx,
                    "codec": codec,
                    "expected_channels": ch,
                    "channel_layout": s.get("channel_layout") or "",
                    "transcoded": False,
                })
                summary_parts.append(f"copy {short_c}" + (f" {ch_lbl}" if ch_lbl not in ("—", "") else ""))
                if duration > 0:
                    est_audio_bytes += (_est_orig_stream_bps(s) / 8.0) * duration

        kept_sub_indices: list[int] = []
        dropped_sub_indices: list[int] = []
        sub_map_args: list[str] = []
        sub_codec_args: list[str] = []
        if custom_plan.get("subtitles") is not None and sub_streams:
            sub_by_pos = {
                int(item["stream_pos"]): item
                for item in (custom_plan.get("subtitles") or [])
                if isinstance(item, dict) and item.get("stream_pos") is not None
            }
            for i, _s in enumerate(sub_streams):
                s_act = str((sub_by_pos.get(i) or {}).get("action") or "keep").strip().lower()
                if s_act == "drop":
                    dropped_sub_indices.append(i)
                else:
                    kept_sub_indices.append(i)
            for i in kept_sub_indices:
                sub_map_args += ["-map", f"0:s:{i}"]
            if kept_sub_indices:
                sub_codec_args = ["-c:s", "copy"]
            expected_sub_count = len(kept_sub_indices)
        else:
            kept_sub_indices = list(range(sub_count))
            sub_map_args = ["-map", "0:s?"]
            sub_codec_args = ["-c:s", "copy"]
            expected_sub_count = sub_count

        if dropped_sub_indices:
            summary_parts.append(f"subs {len(kept_sub_indices)}/{len(sub_streams)}")

        modified = bool(dropped_audio_indices or dropped_sub_indices or any_transcoded)
        summary = ("Audio: " + ", ".join(summary_parts)) if summary_parts else (custom_plan.get("summary") or "")
        orig_audio_i = int(round(orig_audio_bytes))
        est_audio_i = int(round(est_audio_bytes))
        saved_audio_i = max(0, orig_audio_i - est_audio_i)

        return {
            "modified": modified,
            "policies_active": True,
            "custom_plan": True,
            "map_args": audio_map_args + sub_map_args,
            "codec_args": audio_codec_args + sub_codec_args,
            "kept_audio_indices": kept_audio_indices,
            "dropped_audio_indices": dropped_audio_indices,
            "kept_sub_indices": kept_sub_indices,
            "dropped_sub_indices": dropped_sub_indices,
            "expected_audio_streams": expected_audio,
            "expected_sub_count": expected_sub_count,
            "orig_audio_bytes": orig_audio_i,
            "est_audio_bytes": est_audio_i,
            "est_audio_saved_bytes": saved_audio_i,
            "aac_encoder": aac_encoder,
            "actions": actions,
            "summary": summary,
        }

    if not filter_audio and not filter_subs and not compress_heavy:
        expected_audio = [
            {
                "in_idx": i,
                "codec": s.get("codec") or "",
                "expected_channels": int(s.get("channels") or 0),
                "channel_layout": s.get("channel_layout") or "",
                "transcoded": False,
            }
            for i, s in enumerate(audio_streams)
        ]
        return {
            "modified": False,
            "policies_active": False,
            "map_args": ["-map", "0:a?", "-map", "0:s?"],
            "codec_args": ["-c:a", "copy", "-c:s", "copy"],
            "kept_audio_indices": list(range(len(audio_streams))),
            "dropped_audio_indices": [],
            "kept_sub_indices": list(range(sub_count)),
            "dropped_sub_indices": [],
            "expected_audio_streams": expected_audio,
            "expected_sub_count": sub_count,
            "orig_audio_bytes": int(round(orig_audio_bytes)),
            "est_audio_bytes": int(round(orig_audio_bytes)),
            "est_audio_saved_bytes": 0,
            "aac_encoder": aac_encoder,
            "actions": [],
            "summary": "",
        }

    # --- Audio selection ---
    kept_audio_indices: list[int] = []
    dropped_audio_indices: list[int] = []
    if filter_audio and audio_streams:
        for i, s in enumerate(audio_streams):
            disp = s.get("disposition") or {}
            lang = normalize_lang_code(s.get("language") or s.get("lang"))
            is_first_or_default = (i == 0) or bool(disp.get("default"))
            if is_first_or_default or lang in keep_langs:
                kept_audio_indices.append(i)
            else:
                dropped_audio_indices.append(i)
        if not kept_audio_indices:
            kept_audio_indices = [0]
            dropped_audio_indices = [i for i in range(1, len(audio_streams))]
    else:
        kept_audio_indices = list(range(len(audio_streams)))

    audio_map_args: list[str] = []
    audio_codec_args: list[str] = []
    expected_audio: list[dict] = []
    actions: list[str] = []
    est_audio_bytes = 0.0
    any_transcoded = False

    if not filter_audio and not compress_heavy:
        audio_map_args = ["-map", "0:a?"]
        audio_codec_args = ["-c:a", "copy"]
        for i, s in enumerate(audio_streams):
            expected_audio.append({
                "in_idx": i,
                "codec": s.get("codec") or "",
                "expected_channels": int(s.get("channels") or 0),
                "channel_layout": s.get("channel_layout") or "",
                "transcoded": False,
            })
            if duration > 0:
                est_audio_bytes += (_est_orig_stream_bps(s) / 8.0) * duration
    else:
        for out_idx, in_idx in enumerate(kept_audio_indices):
            s = audio_streams[in_idx]
            audio_map_args += ["-map", f"0:a:{in_idx}"]
            codec = str(s.get("codec") or "").lower()
            orig_bps = int(s.get("bit_rate") or 0)
            is_heavy = compress_heavy and (
                is_heavy_audio_codec(codec) or (orig_bps > heavy_kbps * 1000)
            )
            ch = int(s.get("channels") or 0)
            if is_heavy:
                any_transcoded = True
                target_ch = 6 if ch > 6 else (ch if ch > 0 else 2)
                target_kbps = surround_kbps if target_ch > 2 else stereo_kbps
                audio_codec_args += [
                    f"-c:a:{out_idx}", aac_encoder,
                    f"-b:a:{out_idx}", f"{target_kbps}k",
                ]
                if ch > 6:
                    audio_codec_args += [f"-ac:a:{out_idx}", "6"]
                expected_audio.append({
                    "in_idx": in_idx,
                    "codec": "aac",
                    "expected_channels": target_ch,
                    "channel_layout": s.get("channel_layout") or "",
                    "transcoded": True,
                    "target_kbps": target_kbps,
                })
                actions.append(f"{short_audio_codec_label(codec)}→AAC {target_kbps}k")
                if duration > 0:
                    est_audio_bytes += (target_kbps * 1000.0 / 8.0) * duration
            else:
                audio_codec_args += [f"-c:a:{out_idx}", "copy"]
                expected_audio.append({
                    "in_idx": in_idx,
                    "codec": codec,
                    "expected_channels": ch,
                    "channel_layout": s.get("channel_layout") or "",
                    "transcoded": False,
                })
                if duration > 0:
                    est_audio_bytes += (_est_orig_stream_bps(s) / 8.0) * duration

    # --- Subtitle selection ---
    kept_sub_indices: list[int] = []
    dropped_sub_indices: list[int] = []
    sub_map_args: list[str] = []
    sub_codec_args: list[str] = []

    if filter_subs and sub_streams:
        for i, s in enumerate(sub_streams):
            disp = s.get("disposition") or {}
            lang = normalize_lang_code(s.get("language"))
            if bool(disp.get("default")) or bool(disp.get("forced")) or lang in keep_langs:
                kept_sub_indices.append(i)
            else:
                dropped_sub_indices.append(i)
        for i in kept_sub_indices:
            sub_map_args += ["-map", f"0:s:{i}"]
        if kept_sub_indices:
            sub_codec_args = ["-c:s", "copy"]
        expected_sub_count = len(kept_sub_indices)
    elif filter_subs and sub_count == 0:
        expected_sub_count = 0
    else:
        kept_sub_indices = list(range(sub_count))
        sub_map_args = ["-map", "0:s?"]
        sub_codec_args = ["-c:s", "copy"]
        expected_sub_count = sub_count

    modified = bool(dropped_audio_indices or dropped_sub_indices or any_transcoded)

    # Build human-readable summary
    parts: list[str] = []
    if dropped_audio_indices:
        kept_langs_lbl = []
        for idx in kept_audio_indices:
            lg = normalize_lang_code(audio_streams[idx].get("language") or audio_streams[idx].get("lang"))
            if lg not in kept_langs_lbl:
                kept_langs_lbl.append(lg)
        parts.append(f"kept {len(kept_audio_indices)}/{len(audio_streams)} tracks ({','.join(kept_langs_lbl)})")
    if actions:
        parts.append("compressed " + ", ".join(actions))
    if dropped_sub_indices:
        parts.append(f"subs {len(kept_sub_indices)}/{len(sub_streams)}")
    summary = ("Audio: " + ", ".join(parts)) if parts else ""

    orig_audio_i = int(round(orig_audio_bytes))
    est_audio_i = int(round(est_audio_bytes))
    saved_audio_i = max(0, orig_audio_i - est_audio_i)

    return {
        "modified": modified,
        "policies_active": True,
        "map_args": audio_map_args + sub_map_args,
        "codec_args": audio_codec_args + sub_codec_args,
        "kept_audio_indices": kept_audio_indices,
        "dropped_audio_indices": dropped_audio_indices,
        "kept_sub_indices": kept_sub_indices,
        "dropped_sub_indices": dropped_sub_indices,
        "expected_audio_streams": expected_audio,
        "expected_sub_count": expected_sub_count,
        "orig_audio_bytes": orig_audio_i,
        "est_audio_bytes": est_audio_i,
        "est_audio_saved_bytes": saved_audio_i,
        "aac_encoder": aac_encoder,
        "actions": actions,
        "summary": summary,
    }


def build_ffmpeg_cmd(
    ffmpeg_bin: str,
    src: str,
    dst: str,
    preset: str,
    enc_cfg: dict,
    tune: str,
    src_probe: dict,
    quality_override: int | str | None = None,
    preset_speed_override: str | None = None,
    video_only: bool = False,
    algo_version: int | None = None,
    audio_plan: dict | None = None,
) -> list[str]:
    """Construct ffmpeg command preserving video/chapters/attachments and applying audio/sub policy."""
    if video_only:
        cmd = [
            ffmpeg_bin, "-hide_banner", "-y", "-v", "error",
            "-i", src,
            "-map", "0:v:0",
            "-an", "-sn", "-dn",
        ]
    else:
        if audio_plan is None:
            audio_plan = plan_audio_sub_args(src_probe, enc_cfg, aac_encoder=detect_aac_encoder(ffmpeg_bin), audio_plan=job_audio_plan)
        cmd = [
            ffmpeg_bin, "-hide_banner", "-y",
            "-i", src,
            "-map", "0:v:0",
            *audio_plan["map_args"],
            "-map", "0:t?",
            "-map_chapters", "0",
            "-map_metadata", "0",
        ]

    eff_quality = ""
    if preset == "vt_h265_10bit":
        q = int(quality_override) if quality_override is not None else int(enc_cfg.get("vt_h265_q", 65))
        eff_quality = f"q={q}"
        cmd += [
            "-c:v", "hevc_videotoolbox",
            "-profile:v", "main10",
            "-pix_fmt", "p010le",
            "-q:v", str(q),
            "-tag:v", "hvc1",
        ]
    elif preset == "vt_h264":
        q = int(quality_override) if quality_override is not None else int(enc_cfg.get("vt_h264_q", 65))
        eff_quality = f"q={q}"
        cmd += [
            "-c:v", "h264_videotoolbox",
            "-q:v", str(q),
        ]
    elif preset == "nvenc_h265_10bit":
        cq = int(quality_override) if quality_override is not None else int(enc_cfg.get("nvenc_hevc_cq", 24))
        eff_quality = f"cq={cq}"
        cmd += [
            "-c:v", "hevc_nvenc",
            "-profile:v", "main10",
            "-pix_fmt", "p010le",
            "-rc", "vbr",
            "-cq", str(cq),
            "-b:v", "0",
            "-preset", "p6",
            "-multipass", "qres",
            "-spatial-aq", "1",
            "-temporal-aq", "1",
            "-tag:v", "hvc1",
        ]
    elif preset == "nvenc_h264":
        cq = int(quality_override) if quality_override is not None else int(enc_cfg.get("nvenc_h264_cq", 22))
        eff_quality = f"cq={cq}"
        cmd += [
            "-c:v", "h264_nvenc",
            "-pix_fmt", "yuv420p",
            "-rc", "vbr",
            "-cq", str(cq),
            "-b:v", "0",
            "-preset", "p6",
            "-spatial-aq", "1",
            "-temporal-aq", "1",
        ]
    elif preset == "x265_10bit":
        crf = int(quality_override) if quality_override is not None else int(enc_cfg.get("x265_crf", 19))
        spd = str(preset_speed_override or enc_cfg.get("x265_preset", "slow"))
        eff_quality = f"crf={crf}/{spd}"
        cmd += [
            "-c:v", "libx265",
            "-pix_fmt", "yuv420p10le",
            "-crf", str(crf),
            "-preset", spd,
        ]
        eff_tune = (tune or enc_cfg.get("x265_tune") or "").strip()
        if eff_tune in ("grain", "animation"):
            cmd += ["-tune", eff_tune]
    elif preset == "x264":
        crf = int(quality_override) if quality_override is not None else int(enc_cfg.get("x264_crf", 22))
        spd = str(preset_speed_override or enc_cfg.get("x264_preset", "medium"))
        eff_quality = f"crf={crf}/{spd}"
        cmd += [
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-crf", str(crf),
            "-preset", spd,
        ]
        eff_tune = (tune or enc_cfg.get("x264_tune") or "").strip()
        if eff_tune in ("film", "animation", "grain", "fastdecode"):
            cmd += ["-tune", eff_tune]
    else:
        raise ValueError(f"unsupported preset: {preset}")

    # Keep irregular input timestamps instead of dropping/duplicating to CFR.
    cmd += ["-fps_mode", "passthrough"]
    # With passthrough, the encoder otherwise runs on the frame-rate time base and
    # Matroska (1 ms ticks) then stores distinct frames with identical/skipped
    # timestamps. A 90 kHz encoder time base preserves the source timestamps exactly.
    cmd += ["-enc_time_base:v", "1/90000"]

    if src_probe.get("color_primaries"):
        cmd += ["-color_primaries", src_probe["color_primaries"]]
    if src_probe.get("color_transfer"):
        cmd += ["-color_trc", src_probe["color_transfer"]]
    if src_probe.get("color_space"):
        cmd += ["-colorspace", src_probe["color_space"]]
    if src_probe.get("color_range") in ("tv", "pc"):
        cmd += ["-color_range", src_probe["color_range"]]

    if video_only:
        cmd += [dst]
    else:
        eff_algo = int(algo_version if algo_version is not None else enc_cfg.get("algo_version", 1))
        cmd += [
            "-metadata", f"VD_ALGO=v{eff_algo}",
            "-metadata", f"VD_PRESET={preset}",
            "-metadata", f"VD_QUALITY={eff_quality}",
            *audio_plan["codec_args"],
            "-c:t", "copy",
            "-progress", "pipe:1",
            "-nostats",
            dst,
        ]
    return cmd


def _terminate_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass


def run_ffmpeg_encode(
    cmd: list[str],
    duration: float,
    stall_timeout_sec: int,
    on_progress: Callable[[dict], None],
    stop_event: threading.Event,
) -> tuple[int, str]:
    """Run ffmpeg with -progress pipe:1 parsing, live callbacks, and stall watchdog."""
    proc = _popen_media(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    stderr_lines: list[str] = []

    def _drain_stderr():
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_lines.append(line.rstrip())
            if len(stderr_lines) > 80:
                del stderr_lines[:20]

    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_err.start()

    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    cur: dict[str, str] = {}
    last_activity = time.monotonic()
    last_emit = 0.0

    try:
        while True:
            if stop_event.is_set():
                _terminate_proc(proc)
                return (-15, "canceled by stop signal")

            ready, _, _ = select.select([fd], [], [], 1.0)
            now = time.monotonic()
            if ready:
                line = proc.stdout.readline()
                if line == "":
                    break
                last_activity = now
                line = line.strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    cur[k.strip()] = v.strip()
                    if k.strip() == "progress":
                        if now - last_emit >= 1.8 or v.strip() == "end":
                            out_sec = 0.0
                            for tk in ("out_time_us", "out_time_ms"):
                                if tk in cur and cur[tk] not in ("", "N/A"):
                                    try:
                                        out_sec = max(0.0, float(cur[tk]) / 1_000_000.0)
                                        break
                                    except ValueError:
                                        pass
                            fps = None
                            try:
                                fps = float(cur.get("fps", ""))
                            except ValueError:
                                pass
                            speed = None
                            sp_raw = (cur.get("speed") or "").rstrip("x").strip()
                            try:
                                speed = float(sp_raw)
                            except ValueError:
                                pass
                            pct = min(99.9, (out_sec / duration) * 100.0) if duration > 0 else 0.0
                            if v.strip() == "end":
                                pct = 100.0
                            eta = None
                            if duration > 0 and speed and speed > 0:
                                eta = max(0.0, (duration - out_sec) / speed)
                            on_progress({
                                "progress_pct": round(pct, 2),
                                "fps": round(fps, 2) if fps is not None else None,
                                "speed": round(speed, 3) if speed is not None else None,
                                "eta_sec": round(eta, 1) if eta is not None else None,
                            })
                            last_emit = now
            else:
                if proc.poll() is not None:
                    break
                if stall_timeout_sec > 0 and (now - last_activity) >= stall_timeout_sec:
                    _terminate_proc(proc)
                    return (-9, f"ffmpeg stalled (no progress for {stall_timeout_sec}s)")
    finally:
        proc.wait()
        t_err.join(timeout=2)

    tail = "\n".join(stderr_lines[-15:])
    return (proc.returncode, tail)


def run_structural_checks(
    src_probe: dict,
    dst_probe: dict,
    orig_bytes: int,
    new_bytes: int,
    min_save_pct: float,
    audio_plan: dict | None = None,
) -> tuple[bool, dict, list[str]]:
    """Verify container, duration, geometry, audio/sub/chapter counts, color metadata, and savings."""
    checks: dict = {}
    failures: list[str] = []

    dur_diff = abs(dst_probe["duration"] - src_probe["duration"])
    dur_tol = max(2.0, 0.002 * src_probe["duration"])
    dur_ok = dur_diff <= dur_tol and dst_probe["duration"] > 0
    checks["duration"] = {
        "ok": dur_ok,
        "orig_sec": round(src_probe["duration"], 2),
        "new_sec": round(dst_probe["duration"], 2),
        "diff_sec": round(dur_diff, 2),
        "tol_sec": round(dur_tol, 2),
    }
    if not dur_ok:
        signed_dur = dst_probe["duration"] - src_probe["duration"]
        failures.append(
            f"duration mismatch ({src_probe['duration']:.1f}s -> {dst_probe['duration']:.1f}s, "
            f"Δ {signed_dur:+.1f}s, tol ±{dur_tol:.1f}s)"
        )

    orig_frames = src_probe.get("frame_count") or src_probe.get("nb_frames")
    new_frames = dst_probe.get("frame_count") or dst_probe.get("nb_frames")
    if orig_frames and new_frames and orig_frames > 0 and new_frames > 0:
        diff_frames = int(new_frames) - int(orig_frames)
        abs_diff_frames = abs(diff_frames)
        diff_pct = round(abs_diff_frames / float(orig_frames) * 100.0, 2)
        frame_tol = max(12, int(round(0.005 * float(orig_frames))))
        frames_ok = abs_diff_frames <= frame_tol
        checks["frames"] = {
            "ok": frames_ok,
            "orig_frames": int(orig_frames),
            "new_frames": int(new_frames),
            "diff_frames": diff_frames,
            "diff_pct": diff_pct,
            "tol_frames": frame_tol,
            "source": f"{src_probe.get('frame_count_source', 'meta')}/{dst_probe.get('frame_count_source', 'meta')}",
        }
        if not frames_ok:
            failures.append(
                f"frame mismatch ({orig_frames} -> {new_frames}, Δ {diff_frames:+d} / {diff_pct:.2f}%)"
            )

    res_ok = (dst_probe["width"] == src_probe["width"] and dst_probe["height"] == src_probe["height"])
    checks["resolution"] = {
        "ok": res_ok,
        "orig": f"{src_probe['width']}x{src_probe['height']}",
        "new": f"{dst_probe['width']}x{dst_probe['height']}",
    }
    if not res_ok:
        failures.append(f"resolution mismatch ({checks['resolution']['orig']} vs {checks['resolution']['new']})")

    sa = src_probe["audio_streams"]
    da = dst_probe["audio_streams"]
    if audio_plan and audio_plan.get("modified"):
        exp_a = audio_plan.get("expected_audio_streams") or []
        audio_ok = len(da) == len(exp_a) and all(
            (b["channels"] == e["expected_channels"])
            and (e.get("transcoded") or b["channel_layout"] == e["channel_layout"])
            for e, b in zip(exp_a, da)
        )
        exp_audio_count = len(exp_a)
    else:
        audio_ok = (
            len(sa) == len(da)
            and all(a["channels"] == b["channels"] and a["channel_layout"] == b["channel_layout"]
                    for a, b in zip(sa, da))
        )
        exp_audio_count = len(sa)
    checks["audio"] = {
        "ok": audio_ok,
        "orig_count": len(sa),
        "expected_count": exp_audio_count,
        "new_count": len(da),
        "orig_channels": [a["channels"] for a in sa],
        "new_channels": [b["channels"] for b in da],
    }
    if audio_plan and audio_plan.get("summary"):
        checks["audio"]["plan"] = audio_plan["summary"]
    if not audio_ok:
        failures.append(f"audio mismatch (expected {exp_audio_count}, got {len(da)} tracks)")

    exp_sub_count = (
        int(audio_plan["expected_sub_count"])
        if (audio_plan and audio_plan.get("modified"))
        else src_probe["sub_count"]
    )
    sub_ok = (dst_probe["sub_count"] == exp_sub_count)
    checks["subtitles"] = {
        "ok": sub_ok,
        "orig_count": src_probe["sub_count"],
        "expected_count": exp_sub_count,
        "new_count": dst_probe["sub_count"],
    }
    if not sub_ok:
        failures.append(f"subtitle count mismatch (expected {exp_sub_count}, got {dst_probe['sub_count']})")

    chap_ok = (dst_probe["chapter_count"] == src_probe["chapter_count"])
    checks["chapters"] = {
        "ok": chap_ok,
        "orig_count": src_probe["chapter_count"],
        "new_count": dst_probe["chapter_count"],
    }
    if not chap_ok:
        failures.append(f"chapter count mismatch ({src_probe['chapter_count']} -> {dst_probe['chapter_count']})")

    src_color = (src_probe["color_primaries"], src_probe["color_transfer"], src_probe["color_space"])
    dst_color = (dst_probe["color_primaries"], dst_probe["color_transfer"], dst_probe["color_space"])
    if any(src_color):
        color_ok = all((not s) or (s == d) for s, d in zip(src_color, dst_color))
    else:
        color_ok = True
    checks["color"] = {
        "ok": color_ok,
        "orig": "/".join(x or "-" for x in src_color),
        "new": "/".join(x or "-" for x in dst_color),
    }
    if not color_ok:
        failures.append(f"color metadata changed ({checks['color']['orig']} -> {checks['color']['new']})")

    save_bytes = orig_bytes - new_bytes
    save_pct = (save_bytes / orig_bytes * 100.0) if orig_bytes > 0 else 0.0
    sav_ok = (new_bytes > 0 and save_pct >= min_save_pct)
    checks["savings"] = {
        "ok": sav_ok,
        "orig_bytes": orig_bytes,
        "new_bytes": new_bytes,
        "save_bytes": save_bytes,
        "save_pct": round(save_pct, 2),
        "min_save_pct": min_save_pct,
    }
    if not sav_ok:
        failures.append(f"savings too low ({save_pct:.1f}% < {min_save_pct:.1f}%)")

    return (len(failures) == 0, checks, failures)


_BENIGN_DECODE_MSG_RE = re.compile(r"non monotonically increasing dts to muxer", re.IGNORECASE)


def run_decode_check(ffmpeg_bin: str, dst: str, duration: float, stop_event: threading.Event) -> dict:
    """Spot-check (or full-check for short clips) decode integrity with zero bitstream errors."""
    if duration <= 90:
        windows = [(0.0, None)]
    else:
        windows = [
            (max(0.0, duration * 0.05), 10.0),
            (max(0.0, duration * 0.50), 10.0),
            (max(0.0, duration - 15.0), 10.0),
        ]
    errors: list[str] = []
    for ts, seg in windows:
        if stop_event.is_set():
            return {"ok": False, "errors": ["canceled"]}
        cmd = [ffmpeg_bin, "-hide_banner", "-v", "error"]
        if seg is not None:
            cmd += ["-ss", f"{ts:.2f}", "-t", f"{seg:.2f}"]
        cmd += ["-i", dst, "-f", "null", "-"]
        r = _run_media(cmd, capture_output=True, text=True, timeout=180)
        err_txt = (r.stderr or "").strip()
        # The null muxer warns when the *decoder's* output time base rounds two
        # frames onto the same DTS (common with ms-rounded source timestamps).
        # That is a timestamp-rounding artifact, not a bitstream/decode error,
        # and it also shows up on healthy sources, so ignore only that line.
        real_lines = [
            ln for ln in err_txt.splitlines()
            if ln.strip() and not _BENIGN_DECODE_MSG_RE.search(ln)
        ]
        if r.returncode != 0 or real_lines:
            shown = "\n".join(real_lines) if real_lines else err_txt
            errors.append(f"@{ts:.0f}s rc={r.returncode}: {shown[:200]}")
    return {"ok": len(errors) == 0, "windows": len(windows), "errors": errors}


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (pct / 100.0) * (len(sorted_vals) - 1)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _float_or_none(v) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _probe_video_start_offset(ffprobe_bin: str, src: str, dst: str) -> float:
    """Relative video start offset of src vs dst, in seconds.

    base_offset = (src_v_start - src_fmt_start) - (dst_v_start - dst_fmt_start).
    Returns 0.0 if either side cannot be read.
    """
    def _starts(path: str) -> tuple[float, float] | None:
        cmd = [
            ffprobe_bin, "-v", "error",
            "-show_entries", "format=start_time:stream=index,codec_type,start_time:stream_disposition=attached_pic",
            "-of", "json",
            str(path),
        ]
        r = _run_media(cmd, capture_output=True, text=True, timeout=45)
        if r.returncode != 0:
            return None
        data = json.loads(r.stdout or "{}")
        fmt_start = _float_or_none((data.get("format") or {}).get("start_time"))
        v_start = None
        for s in data.get("streams") or []:
            if s.get("codec_type") != "video":
                continue
            if (s.get("disposition") or {}).get("attached_pic"):
                continue
            v_start = _float_or_none(s.get("start_time"))
            break
        if v_start is None and fmt_start is None:
            return None
        return (
            v_start if v_start is not None else 0.0,
            fmt_start if fmt_start is not None else 0.0,
        )

    try:
        src_s = _starts(src)
        dst_s = _starts(dst)
        if not src_s or not dst_s:
            return 0.0
        return (src_s[0] - src_s[1]) - (dst_s[0] - dst_s[1])
    except Exception:
        return 0.0


def _decode_gray_window(
    ffmpeg_bin: str,
    path: str,
    ts: float,
    duration: float,
    width: int = 64,
    height: int = 36,
) -> list[bytes]:
    """Decode a short grayscale window with hybrid frame-exact seeking."""
    ts = max(0.0, float(ts))
    coarse = max(0.0, ts - 10.0)
    fine = max(0.0, ts - coarse)
    vf = (
        f"trim=start={fine:.3f}:duration={float(duration):.3f},"
        f"setpts=PTS-STARTPTS,scale={width}:{height},format=gray"
    )
    cmd = [
        ffmpeg_bin, "-hide_banner", "-loglevel", "error",
        "-ss", f"{coarse:.3f}",
        "-t", f"{fine + float(duration) + 1.0:.3f}",
        "-i", str(path),
        "-an", "-sn", "-dn",
        "-vf", vf,
        "-f", "rawvideo", "-",
    ]
    r = _run_media(cmd, capture_output=True, timeout=60)
    if r.returncode != 0:
        err = (r.stderr or b"")[-200:]
        raise RuntimeError(err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err))
    frame_size = width * height
    data = r.stdout or b""
    return [data[i:i + frame_size] for i in range(0, len(data) - frame_size + 1, frame_size)]


def _mad(a: bytes, b: bytes) -> float:
    if not a or not b or len(a) != len(b):
        return 1e9
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def _decode_gray_frames(
    ffmpeg_bin: str,
    path: str,
    start_frame: int,
    count: int,
    width: int = 64,
    height: int = 36,
) -> list[bytes]:
    """Decode grayscale frames by frame number (not timestamp).

    Soft-telecine MPEG-2 and its re-timed encode can carry different PTS for the
    same picture, and the default output sync duplicates repeat_pict frames, so
    timestamp windows can land one frame apart. Frame-number windows with
    -fps_mode passthrough compare the same coded pictures on both sides.
    """
    start_frame = max(0, int(start_frame))
    end_frame = start_frame + max(1, int(count))
    vf = (
        f"trim=start_frame={start_frame}:end_frame={end_frame},"
        f"scale={width}:{height},format=gray"
    )
    cmd = [
        ffmpeg_bin, "-hide_banner", "-loglevel", "error",
        "-i", str(path),
        "-an", "-sn", "-dn",
        "-vf", vf,
        "-fps_mode", "passthrough",
        "-f", "rawvideo", "-",
    ]
    r = _run_media(cmd, capture_output=True, timeout=900)
    if r.returncode != 0:
        err = (r.stderr or b"")[-200:]
        raise RuntimeError(err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err))
    frame_size = width * height
    data = r.stdout or b""
    return [data[i:i + frame_size] for i in range(0, len(data) - frame_size + 1, frame_size)]


def _detect_frame_offset(
    ffmpeg_bin: str,
    src: str,
    dst: str,
    probe_ts: float,
    fps: float,
    base_offset: float,
) -> float:
    """Find the dst frame offset (seconds) that best aligns dst with src near probe_ts.

    The returned value is added to a src timestamp to get the matching dst timestamp.
    Frames are compared by frame number so telecine/re-timed timestamps cannot
    fake a one-frame lag. The base (0-lag) alignment is kept unless another lag
    has at least 25% lower pixel error. Falls back to base_offset on any error.
    """
    try:
        safe_fps = fps if fps and fps > 0 else 24.0
        base = float(base_offset or 0.0)
        probe_ts = max(0.0, float(probe_ts))
        n_win = 48
        pad = 6
        src_k = max(0, int(round(probe_ts * safe_fps)))
        base_frames = int(round(base * safe_fps))
        dst_k = src_k + base_frames - pad
        if dst_k < 0:
            dst_k = 0
        src_frames = _decode_gray_frames(ffmpeg_bin, src, src_k, n_win)
        if len(src_frames) < 4:
            return base
        dst_frames = _decode_gray_frames(ffmpeg_bin, dst, dst_k, n_win + (src_k + base_frames - dst_k) + pad)
        if len(dst_frames) < 4:
            return base

        scores: dict[int, float] = {}
        for lag in range(-5, 6):
            shift = (src_k + base_frames - dst_k) + lag
            if shift < 0:
                continue
            n = min(len(src_frames), len(dst_frames) - shift)
            if n < 4:
                continue
            scores[lag] = sum(_mad(src_frames[i], dst_frames[shift + i]) for i in range(n)) / n
        if 0 not in scores or not scores:
            return base
        zero_score = scores[0]
        best_lag = min(scores, key=lambda k: (scores[k], abs(k)))
        if best_lag != 0 and scores[best_lag] <= 0.75 * zero_score:
            return float(base + best_lag / safe_fps)
        return float(base)
    except Exception:
        try:
            return float(base_offset or 0.0)
        except (TypeError, ValueError):
            return 0.0


def _video_start_time(ffprobe_bin: str, path: str) -> float:
    """Video stream start_time in seconds (0.0 if unknown). Used with -copyts seeks."""
    try:
        r = _run_media(
            [
                ffprobe_bin, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=start_time",
                "-of", "default=nw=1:nk=1",
                str(path),
            ],
            capture_output=True, text=True, timeout=45,
        )
        for line in (r.stdout or "").splitlines():
            v = _float_or_none(line.strip())
            if v is not None:
                return float(v)
    except Exception:
        pass
    return 0.0


def _extract_frame_exact(ffmpeg_bin: str, video_path: str, ts: float, out_png: str | Path) -> bool:
    """Extract one frame at ts using hybrid seeking on original timestamps (-copyts).

    Force 8-bit rgb24 so 10-bit HEVC does not write 16-bit rgb48be PNGs, which
    browsers display washed out beside 8-bit Before frames.
    """
    ts = max(0.0, float(ts))
    coarse = max(0.0, ts - 12.0)
    start = _video_start_time(_ffprobe_bin_for(ffmpeg_bin), str(video_path))
    # Nudge slightly earlier so millisecond-rounded timestamps (2.567 vs 2.566667)
    # still include the intended frame instead of skipping to the next one.
    target = max(0.0, start + ts - 0.002)
    cmd = [
        ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
        "-copyts",
        "-ss", f"{coarse:.3f}",
        "-i", str(video_path),
        "-ss", f"{target:.3f}",
        "-frames:v", "1",
        "-pix_fmt", "rgb24",
        "-q:v", "2",
        str(out_png),
    ]
    r = _run_media(cmd, capture_output=True, text=True, timeout=90)
    try:
        return r.returncode == 0 and os.path.exists(out_png) and os.path.getsize(out_png) > 0
    except OSError:
        return False


def _write_sync_offset(work_dir: Path, sync_offset_sec: float) -> None:
    try:
        Path(work_dir).mkdir(parents=True, exist_ok=True)
        (Path(work_dir) / "sync_offset.json").write_text(
            json.dumps({"sync_offset_sec": round(float(sync_offset_sec), 4)})
        )
    except OSError:
        pass


def _read_sync_offset(work_dir: Path) -> float | None:
    p = Path(work_dir) / "sync_offset.json"
    try:
        if not p.exists():
            return None
        data = json.loads(p.read_text())
        v = data.get("sync_offset_sec")
        return None if v is None else float(v)
    except Exception:
        return None


def _ffprobe_bin_for(ffmpeg_bin: str) -> str:
    cand = Path(ffmpeg_bin).with_name("ffprobe")
    if cand.exists():
        return str(cand)
    return vdplat.find_tool("ffprobe")


def _probe_fps(ffprobe_bin: str, path: str) -> float:
    try:
        r = _run_media(
            [
                ffprobe_bin, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=avg_frame_rate,r_frame_rate",
                "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=45,
        )
        data = json.loads(r.stdout or "{}")
        streams = data.get("streams") or []
        if streams:
            return _parse_fps(streams[0].get("avg_frame_rate") or streams[0].get("r_frame_rate"))
    except Exception:
        pass
    return 24.0


def _resolve_sync_offset(
    ffmpeg_bin: str,
    src: str,
    dst: str,
    duration: float,
    work_dir: Path,
    sync_offset_sec: float | None = None,
) -> float:
    if sync_offset_sec is not None:
        return float(sync_offset_sec)
    cached = _read_sync_offset(work_dir)
    if cached is not None:
        return cached
    ffprobe_bin = _ffprobe_bin_for(ffmpeg_bin)
    base = _probe_video_start_offset(ffprobe_bin, src, dst)
    fps = _probe_fps(ffprobe_bin, src)
    probe_ts = max(0.0, float(duration or 0.0) * 0.25)
    off = _detect_frame_offset(ffmpeg_bin, src, dst, probe_ts, fps, base)
    off = _confirm_sync_offset(ffmpeg_bin, src, dst, probe_ts, fps if fps and fps > 0 else 24.0, off, base, work_dir)
    _write_sync_offset(work_dir, off)
    return off




def _quick_pair_score(
    ffmpeg_bin: str,
    src: str,
    dst: str,
    ts: float,
    seg: float,
    sync: float,
    safe_fps: float,
    src_start: float,
    dst_start: float,
    log_path: Path,
) -> float:
    """Best short-window VMAF mean for one candidate sync offset."""
    ts_src = max(0.0, float(ts))
    ts_dst = max(0.0, ts_src + float(sync))
    coarse_src = max(0.0, ts_src - 12.0)
    fine_src = max(0.0, ts_src - coarse_src)
    coarse_dst = max(0.0, ts_dst - 12.0)
    fine_dst = max(0.0, ts_dst - coarse_dst)
    abs_src = max(0.0, src_start + ts_src - 0.002)
    abs_dst = max(0.0, dst_start + ts_dst - 0.002)
    best = -1.0
    for norm in (
        f"fps={safe_fps:.6f},setpts=PTS-STARTPTS",
        f"setpts=N/({safe_fps:.6f}*TB)",
    ):
        try:
            if log_path.exists():
                log_path.unlink()
        except OSError:
            pass
        lavfi = (
            f"[0:v]trim=start={abs_dst:.3f}:duration={seg:.3f},{norm}[dist];"
            f"[1:v]trim=start={abs_src:.3f}:duration={seg:.3f},{norm}[ref];"
            f"[dist][ref]libvmaf=log_fmt=json:log_path={_vmaf_log_name(log_path)}:n_threads=4"
        )
        cmd = [
            ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
            "-copyts", "-ss", f"{coarse_dst:.3f}", "-t", f"{fine_dst + seg + 2.0:.3f}", "-i", os.path.abspath(dst),
            "-copyts", "-ss", f"{coarse_src:.3f}", "-t", f"{fine_src + seg + 2.0:.3f}", "-i", os.path.abspath(src),
            "-lavfi", lavfi,
            "-f", "null", "-",
        ]
        r = _run_media(cmd, capture_output=True, text=True, timeout=180, cwd=os.path.abspath(Path(log_path).parent))
        if r.returncode != 0 or not log_path.exists():
            continue
        try:
            data = json.loads(log_path.read_text())
            scores = [
                float(fr["metrics"]["vmaf"])
                for fr in (data.get("frames") or [])
                if fr.get("metrics", {}).get("vmaf") is not None
            ]
        except Exception:
            scores = []
        if scores:
            best = max(best, sum(scores) / len(scores))
    try:
        if log_path.exists():
            log_path.unlink()
    except OSError:
        pass
    return best


def _confirm_sync_offset(
    ffmpeg_bin: str,
    src: str,
    dst: str,
    probe_ts: float,
    safe_fps: float,
    detected: float,
    base_offset: float,
    work_dir: Path,
) -> float:
    """Keep a detected sync offset only if it scores at least as well as 0 / base."""
    detected = float(detected or 0.0)
    candidates = []
    for cand in (detected, 0.0, float(base_offset or 0.0)):
        if all(abs(cand - prev) > 0.004 for prev in candidates):
            candidates.append(cand)
    if len(candidates) == 1:
        return detected
    probe_bin = _ffprobe_bin_for(ffmpeg_bin)
    src_start = _video_start_time(probe_bin, src)
    dst_start = _video_start_time(probe_bin, dst)
    log_path = Path(work_dir) / "sync_probe.json"
    best_off = detected
    best_score = -1.0
    for cand in candidates:
        score = _quick_pair_score(
            ffmpeg_bin, src, dst, probe_ts, 2.0, cand, safe_fps, src_start, dst_start, log_path
        )
        if score > best_score + 0.25:
            best_score = score
            best_off = cand
    return float(best_off)



def classify_vmaf_band(vmaf_mean, vmaf_p5, enc_cfg) -> tuple[str, str]:
    """Classify a finished encode into fail / review / auto_approve.

    Returns (band, reason).
    - "fail" if mean < vmaf_min_mean or P5 < vmaf_min_p5
    - "auto_approve" if auto-approve is enabled and mean >= vmaf_auto_mean and P5 >= vmaf_auto_p5
    - "review" otherwise (manual-review band, or auto-approve disabled)
    """
    min_mean = float(enc_cfg.get("vmaf_min_mean", 93.0))
    min_p5 = float(enc_cfg.get("vmaf_min_p5", 89.0))
    auto_mean = float(enc_cfg.get("vmaf_auto_mean", 96.0))
    auto_p5 = float(enc_cfg.get("vmaf_auto_p5", 93.0))
    enabled = bool(enc_cfg.get("auto_approve_enabled", True))
    try:
        mean = float(vmaf_mean)
        p5 = float(vmaf_p5)
    except (TypeError, ValueError):
        return ("review", "VMAF scores unavailable — awaiting manual review")

    if mean < min_mean or p5 < min_p5:
        bits = []
        if mean < min_mean:
            bits.append(f"mean {mean:.2f} < {min_mean:g}")
        if p5 < min_p5:
            bits.append(f"P5 {p5:.2f} < {min_p5:g}")
        return ("fail", "VMAF below fail floor (" + ", ".join(bits) + ")")

    if enabled and mean >= auto_mean and p5 >= auto_p5:
        return ("auto_approve", f"Auto-approved (VMAF mean {mean:.1f} / P5 {p5:.1f})")

    if not enabled:
        return (
            "review",
            f"Auto-approve disabled — awaiting manual review (VMAF mean {mean:.1f} / P5 {p5:.1f})",
        )
    return ("review", f"Manual review (VMAF mean {mean:.1f} / P5 {p5:.1f})")


def run_vmaf_check(
    ffmpeg_bin: str,
    src: str,
    dst: str,
    duration: float,
    fps: float,
    enc_cfg: dict,
    work_dir: Path,
    on_sample: Callable[[int, int], None],
    stop_event: threading.Event,
    ffprobe_bin: str | None = None,
) -> dict:
    """Run sampled libvmaf across the video, compute mean/p5/min, and capture worst-frame PNG pair."""
    n_samples = max(1, int(enc_cfg.get("vmaf_samples", 6)))
    sample_sec = max(2, int(enc_cfg.get("vmaf_sample_sec", 10)))
    min_mean = float(enc_cfg.get("vmaf_min_mean", 93.0))
    min_p5 = float(enc_cfg.get("vmaf_min_p5", 89.0))

    if duration <= sample_sec * 1.5:
        windows = [(0.0, max(1.0, duration))]
    else:
        lo = duration * 0.10
        hi = max(lo, duration * 0.90 - sample_sec)
        if n_samples == 1 or hi <= lo:
            windows = [(lo, float(sample_sec))]
        else:
            step = (hi - lo) / (n_samples - 1)
            windows = [(lo + i * step, float(sample_sec)) for i in range(n_samples)]

    all_frames: list[tuple[float, float]] = []
    sample_means: list[dict] = []
    safe_fps = fps if fps and fps > 0 else 24.0

    probe_bin = ffprobe_bin or _ffprobe_bin_for(ffmpeg_bin)
    base_offset = _probe_video_start_offset(probe_bin, src, dst)
    probe_ts = duration * 0.25 if duration and duration > 0 else (windows[0][0] if windows else 0.0)
    sync_offset_sec = _detect_frame_offset(ffmpeg_bin, src, dst, probe_ts, safe_fps, base_offset)
    sync_offset_sec = _confirm_sync_offset(
        ffmpeg_bin, src, dst, probe_ts, safe_fps, sync_offset_sec, base_offset, work_dir
    )
    _write_sync_offset(work_dir, sync_offset_sec)
    src_start = _video_start_time(probe_bin, src)
    dst_start = _video_start_time(probe_bin, dst)
    orig_frames = None
    new_frames = None
    try:
        orig_frames, _ = probe_frame_count(probe_bin, src, {"duration": duration, "fps": safe_fps})
        new_frames, _ = probe_frame_count(probe_bin, dst, {"duration": duration, "fps": safe_fps})
    except Exception:
        orig_frames = None
        new_frames = None

    for idx, (ts, seg) in enumerate(windows):
        if stop_event.is_set():
            raise RuntimeError("canceled during VMAF")
        on_sample(idx + 1, len(windows))
        log_path = work_dir / f"vmaf_{idx}.json"
        if log_path.exists():
            log_path.unlink()

        ts_src = float(ts)
        ts_dst = max(0.0, ts_src + sync_offset_sec)
        coarse_src = max(0.0, ts_src - 12.0)
        fine_src = max(0.0, ts_src - coarse_src)
        coarse_dst = max(0.0, ts_dst - 12.0)
        fine_dst = max(0.0, ts_dst - coarse_dst)
        # -copyts keeps original PTS, so trim on absolute timestamps.
        abs_src = max(0.0, src_start + ts_src - 0.002)
        abs_dst = max(0.0, dst_start + ts_dst - 0.002)

        def _score_window(norm: str, dst_shift: float = 0.0) -> list[float]:
            if log_path.exists():
                log_path.unlink()
            abs_dst_shifted = max(0.0, abs_dst + float(dst_shift))
            lavfi = (
                f"[0:v]trim=start={abs_dst_shifted:.3f}:duration={seg:.3f},{norm}[dist];"
                f"[1:v]trim=start={abs_src:.3f}:duration={seg:.3f},{norm}[ref];"
                f"[dist][ref]libvmaf=log_fmt=json:log_path={_vmaf_log_name(log_path)}:n_threads=4"
            )
            cmd = [
                ffmpeg_bin, "-hide_banner", "-y",
                "-copyts", "-ss", f"{coarse_dst:.3f}", "-t", f"{fine_dst + seg + 2.0:.3f}", "-i", os.path.abspath(dst),
                "-copyts", "-ss", f"{coarse_src:.3f}", "-t", f"{fine_src + seg + 2.0:.3f}", "-i", os.path.abspath(src),
                "-lavfi", lavfi,
                "-f", "null", "-",
            ]
            r = _run_media(cmd, capture_output=True, text=True, timeout=600, cwd=os.path.abspath(Path(log_path).parent))
            if r.returncode != 0 or not log_path.exists():
                raise RuntimeError(f"libvmaf sample {idx+1} failed (rc={r.returncode}): {(r.stderr or '')[-250:]}")
            data = json.loads(log_path.read_text())
            try:
                log_path.unlink()
            except OSError:
                pass
            scores = []
            for fr in data.get("frames") or []:
                m = fr.get("metrics") or {}
                sc = m.get("vmaf")
                if sc is None:
                    continue
                scores.append(float(sc))
            return scores

        # Default: constant-rate resample, which pairs irregular CFR/MP4 timestamps.
        # Soft-telecine MPEG-2 can still score near 0 here, so re-score by frame index
        # and keep whichever pairing aligns better.
        norm_fps = f"fps={safe_fps:.6f},setpts=PTS-STARTPTS"
        norm_idx = f"setpts=N/({safe_fps:.6f}*TB)"
        seg_scores = _score_window(norm_fps)
        pairing = "fps"
        if seg_scores:
            seg_mean = sum(seg_scores) / len(seg_scores)
            seg_min = min(seg_scores)
            counts_close = True
            if orig_frames and new_frames:
                tol = max(12, int(round(0.005 * float(orig_frames))))
                counts_close = abs(int(new_frames) - int(orig_frames)) <= tol
            suspect = (seg_min < 20.0 and counts_close) or (seg_mean < 90.0)
            if suspect:
                try:
                    alt_scores = _score_window(norm_idx)
                except RuntimeError:
                    alt_scores = []
                if alt_scores:
                    alt_mean = sum(alt_scores) / len(alt_scores)
                    if alt_mean > seg_mean + 0.05 or (
                        abs(alt_mean - seg_mean) <= 0.05 and min(alt_scores) > seg_min
                    ):
                        seg_scores = alt_scores
                        pairing = "frame_index"
            # Telecine/re-timed sources can put the same picture on slightly
            # different PTS, so a timestamp trim may start dst one frame off.
            # If the window still looks misaligned, retry with dst trim nudged
            # by +/-1 and +/-2 frames and keep the best alignment.
            if seg_scores:
                cur_mean = sum(seg_scores) / len(seg_scores)
                cur_min = min(seg_scores)
                if (cur_min < 20.0 and counts_close) or cur_mean < 90.0:
                    for nudge in (-1, 1, -2, 2):
                        for norm_name, norm in (("fps", norm_fps), ("frame_index", norm_idx)):
                            try:
                                cand = _score_window(norm, nudge / safe_fps)
                            except RuntimeError:
                                cand = []
                            if not cand:
                                continue
                            cand_mean = sum(cand) / len(cand)
                            if cand_mean > cur_mean + 0.05:
                                seg_scores = cand
                                pairing = norm_name
                                cur_mean = cand_mean
                                cur_min = min(cand)
        for fnum, sc_f in enumerate(seg_scores):
            approx_ts = ts_src + (fnum / safe_fps)
            all_frames.append((sc_f, approx_ts))
        if seg_scores:
            sample_means.append({
                "ts": round(ts_src, 1),
                "mean": round(sum(seg_scores) / len(seg_scores), 2),
                "min": round(min(seg_scores), 2),
                "frames": len(seg_scores),
                "pairing": pairing,
            })
            continue

    if not all_frames:
        raise RuntimeError("libvmaf produced 0 frame scores")

    scores_only = sorted(s for s, _ in all_frames)
    vmaf_mean = sum(scores_only) / len(scores_only)
    vmaf_p5 = _percentile(scores_only, 5.0)
    worst_score, worst_ts = min(all_frames, key=lambda pair: pair[0])

    before_png = work_dir / "worst_before.png"
    after_png = work_dir / "worst_after.png"
    _extract_frame_exact(ffmpeg_bin, src, worst_ts, before_png)
    _extract_frame_exact(ffmpeg_bin, dst, max(0.0, worst_ts + sync_offset_sec), after_png)

    ok = (vmaf_mean >= min_mean) and (vmaf_p5 >= min_p5)
    return {
        "ok": ok,
        "mean": round(vmaf_mean, 2),
        "p5": round(vmaf_p5, 2),
        "min": round(worst_score, 2),
        "worst_ts": round(worst_ts, 3),
        "min_mean": min_mean,
        "min_p5": min_p5,
        "frames": len(all_frames),
        "samples": sample_means,
        "sync_offset_sec": round(sync_offset_sec, 4),
        "base_offset_sec": round(base_offset, 4),
        "worst_before_png": str(before_png) if before_png.exists() else None,
        "worst_after_png": str(after_png) if after_png.exists() else None,
    }


FRAME_SLOTS = ("worst", "p25", "p50", "p75")


def extract_comparison_frames(
    ffmpeg_bin: str,
    src: str,
    dst: str,
    duration: float,
    worst_ts: float | None,
    work_dir: Path,
    sync_offset_sec: float | None = None,
) -> dict[str, float]:
    """Extract 4 Before/After PNG pairs (worst, p25, p50, p75) into work_dir.
    Returns mapping of slot -> timestamp (seconds) for slots that succeeded.
    """
    dur = max(0.5, float(duration or 0.0))
    safe_worst = float(worst_ts) if worst_ts is not None else dur * 0.50
    slot_ts = {
        "worst": max(0.0, min(dur - 0.1, safe_worst)),
        "p25": max(0.0, min(dur - 0.1, dur * 0.25)),
        "p50": max(0.0, min(dur - 0.1, dur * 0.50)),
        "p75": max(0.0, min(dur - 0.1, dur * 0.75)),
    }
    sync = _resolve_sync_offset(ffmpeg_bin, src, dst, dur, work_dir, sync_offset_sec)
    extracted: dict[str, float] = {}
    for slot, ts in slot_ts.items():
        b_png = work_dir / f"{slot}_before.png"
        a_png = work_dir / f"{slot}_after.png"
        # Always overwrite so stale misaligned frames from an earlier run are replaced.
        _extract_frame_exact(ffmpeg_bin, src, ts, b_png)
        _extract_frame_exact(ffmpeg_bin, dst, max(0.0, ts + sync), a_png)
        if b_png.exists() and b_png.stat().st_size > 0 and a_png.exists() and a_png.stat().st_size > 0:
            extracted[slot] = round(ts, 3)
    return extracted


def _has_audio_stream(ffprobe_bin: str, path: str) -> bool:
    try:
        r = _run_media(
            [
                ffprobe_bin, "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=index", "-of", "csv=p=0", str(path),
            ],
            capture_output=True, text=True, timeout=30,
        )
        return r.returncode == 0 and bool((r.stdout or "").strip())
    except Exception:
        return False


def generate_preview_clip(
    ffmpeg_bin: str,
    src: str,
    dst: str,
    ts: float,
    work_dir: Path,
    duration: float = 10.0,
    sync_offset_sec: float | None = None,
) -> Path:
    """Generate a synced 10-second side-by-side (ORIGINAL left | NEW right) H.264/AAC MP4 preview."""
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    ts_int = max(0, int(round(float(ts))))
    out_path = work_dir / f"preview_{ts_int}.mp4"
    marker = work_dir / f"preview_{ts_int}.sync"
    if out_path.exists() and out_path.stat().st_size > 1024 and marker.exists():
        try:
            prev_ver = json.loads(marker.read_text()).get("version")
        except Exception:
            prev_ver = None
        if prev_ver == 3:
            return out_path

    sync = _resolve_sync_offset(ffmpeg_bin, src, dst, max(float(ts) + float(duration), float(duration)), work_dir, sync_offset_sec)
    ts_src = max(0.0, float(ts))
    ts_dst = max(0.0, ts_src + sync)
    coarse_src = max(0.0, ts_src - 12.0)
    fine_src = max(0.0, ts_src - coarse_src)
    coarse_dst = max(0.0, ts_dst - 12.0)
    fine_dst = max(0.0, ts_dst - coarse_dst)
    dur = float(duration)

    tmp_path = work_dir / f".preview_{ts_int}.{os.getpid()}.tmp.mp4"
    # Scale both sides to 540p even width, add a 2px white divider on the right of ORIGINAL, hstack
    ffprobe_bin = _ffprobe_bin_for(ffmpeg_bin)
    abs_src = max(0.0, _video_start_time(ffprobe_bin, src) + ts_src - 0.002)
    abs_dst = max(0.0, _video_start_time(ffprobe_bin, dst) + ts_dst - 0.002)
    filter_complex = (
        f"[0:v]trim=start={abs_src:.3f}:duration={dur:.3f},setpts=PTS-STARTPTS,"
        "scale=-2:540:flags=lanczos,setsar=1,pad=iw+2:ih:0:0:color=white[left];"
        f"[1:v]trim=start={abs_dst:.3f}:duration={dur:.3f},fps={_probe_fps(ffprobe_bin, src):.6f},setpts=PTS-STARTPTS,"
        "scale=-2:540:flags=lanczos,setsar=1[right];"
        "[left][right]hstack=inputs=2,format=yuv420p[v]"
    )
    filter_complex = filter_complex.replace(
        f"[0:v]trim=start={abs_src:.3f}:duration={dur:.3f},setpts=PTS-STARTPTS,",
        f"[0:v]trim=start={abs_src:.3f}:duration={dur:.3f},fps={_probe_fps(ffprobe_bin, src):.6f},setpts=PTS-STARTPTS,",
        1,
    )
    use_audio = _has_audio_stream(ffprobe_bin, dst)
    if use_audio:
        filter_complex += (
            f";[1:a:0]atrim=start={abs_dst:.3f}:duration={dur:.3f},asetpts=PTS-STARTPTS[a]"
        )
    cmd = [
        ffmpeg_bin, "-hide_banner", "-y",
        "-copyts", "-ss", f"{coarse_src:.3f}", "-t", f"{fine_src + dur + 2.0:.3f}", "-i", src,
        "-copyts", "-ss", f"{coarse_dst:.3f}", "-t", f"{fine_dst + dur + 2.0:.3f}", "-i", dst,
        "-filter_complex", filter_complex,
        "-map", "[v]",
    ]
    if use_audio:
        cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "128k", "-ac", "2"]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-movflags", "+faststart",
        "-shortest",
        str(tmp_path),
    ]
    r = _run_media(cmd, capture_output=True, text=True, timeout=180)
    if (r.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size < 512) and use_audio:
        # Audio trim can fail on odd streams; retry video-only rather than failing the preview.
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        cmd = [
            ffmpeg_bin, "-hide_banner", "-y",
            "-copyts", "-ss", f"{coarse_src:.3f}", "-t", f"{fine_src + dur + 2.0:.3f}", "-i", src,
            "-copyts", "-ss", f"{coarse_dst:.3f}", "-t", f"{fine_dst + dur + 2.0:.3f}", "-i", dst,
            "-filter_complex", filter_complex.split(";[1:a:0]")[0],
            "-map", "[v]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-movflags", "+faststart",
            "-shortest",
            str(tmp_path),
        ]
        r = _run_media(cmd, capture_output=True, text=True, timeout=180)
    if r.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size < 512:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise RuntimeError(f"preview clip ffmpeg failed (rc={r.returncode}): {(r.stderr or '')[-300:]}")
    os.replace(str(tmp_path), str(out_path))
    try:
        marker.write_text(json.dumps({"sync_offset_sec": round(sync, 4), "version": 3}))
    except OSError:
        pass
    return out_path



STAGING_MARKER = ".vd-staging"


def ensure_staging_marker(staging_dir: str | Path) -> None:
    """Create staging_dir if needed and mark it as ours with a .vd-staging file."""
    root = Path(staging_dir)
    try:
        if root.is_symlink():
            return
        root.mkdir(parents=True, exist_ok=True)
        marker = root / STAGING_MARKER
        if marker.is_symlink() or marker.exists():
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(marker), flags, 0o644)
        with os.fdopen(fd, "w") as fh:
            fh.write("Video Dehydrator staging directory\n")
    except OSError:
        pass


def _default_staging_dir() -> Path:
    cfg_path = Path(__file__).resolve().parents[2] / "config.toml"
    try:
        cfg = vdcfg.load_config(cfg_path)
        return Path(vdcfg.encode_config(cfg)["staging_dir"])
    except Exception:
        return Path.home() / "vd" / "work"


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _copy_staged_exclusive(staged_path: Path, tmp_path: Path) -> None:
    """Copy staged encode to tmp_path without following symlinks at tmp_path.

    Uses O_CREAT|O_EXCL|O_NOFOLLOW so a pre-planted symlink or file at the
    predictable temp name cannot redirect the write. A stale regular file left
    by an interrupted swap is removed once and the exclusive create retried.
    """
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow
    try:
        fd = os.open(str(tmp_path), flags, 0o644)
    except FileExistsError:
        if tmp_path.is_symlink() or not tmp_path.is_file():
            raise RuntimeError(f"refusing to overwrite existing temp path: {tmp_path}")
        tmp_path.unlink()
        fd = os.open(str(tmp_path), flags, 0o644)
    except OSError as e:
        raise RuntimeError(f"could not create temp file {tmp_path}: {e}")
    try:
        src_fd = os.open(str(staged_path), os.O_RDONLY | nofollow)
        with os.fdopen(src_fd, "rb") as inp, os.fdopen(fd, "wb") as out:
            fd = -1
            shutil.copyfileobj(inp, out, 1024 * 1024)
    finally:
        if fd >= 0:
            os.close(fd)


def _target_path_for(orig_path: Path) -> Path:
    if orig_path.suffix.lower() == ".mkv":
        return orig_path
    return orig_path.with_suffix(".mkv")


def swap_job(
    conn: sqlite3.Connection,
    job_id: int,
    allow_internal_states: bool = False,
    staging_dir: str | Path | None = None,
) -> dict:
    """Safely swap staged encode onto NAS, moving original to .vd-originals/.

    Web callers leave allow_internal_states=False, so only 'awaiting_review'
    jobs can be swapped. The encode daemon's auto-approve passes True, which
    also permits its own in-progress 'validating'/'running' job.

    The job is claimed atomically (state -> 'swapping') before any file is
    touched, so concurrent approvals cannot swap the same job twice.
    """
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise ValueError(f"job {job_id} not found")
    job = dict(row)
    allowed = ("awaiting_review", "validating", "running") if allow_internal_states else ("awaiting_review",)
    if job["state"] not in allowed:
        raise ValueError(f"job {job_id} is in state '{job['state']}', cannot swap")
    prev_state = str(job["state"])
    def _claim():
        if allow_internal_states:
            # Encode daemon auto-approve: its own job may still be 'validating'/'running'.
            cur = conn.execute(
                "UPDATE jobs SET state = 'swapping' WHERE id = ? AND state IN ('awaiting_review', 'validating', 'running')",
                (job_id,),
            )
        else:
            cur = conn.execute(
                "UPDATE jobs SET state = 'swapping' WHERE id = ? AND state = 'awaiting_review'",
                (job_id,),
            )
        return cur.rowcount

    if vddb.run_write(conn, _claim) != 1:
        raise ValueError(f"job {job_id} is no longer awaiting approval (already being swapped or changed)")

    progress = {"replaced": False}
    try:
        return _swap_claimed_job(conn, job_id, job, staging_dir, progress)
    except Exception:
        # Roll the claim back to the prior state, but only if the staged file
        # has not already replaced the target (otherwise the swap is on disk
        # and the job must not look approvable again).
        if not progress["replaced"]:
            def _restore():
                conn.execute(
                    "UPDATE jobs SET state = ? WHERE id = ? AND state = 'swapping'",
                    (prev_state, job_id),
                )
            try:
                vddb.run_write(conn, _restore)
            except Exception:
                pass
        raise


def _swap_claimed_job(conn, job_id, job, staging_dir, progress) -> dict:


    orig_path = Path(job["path"])
    staged_path = Path(job["staged_path"] or "")
    if orig_path.is_symlink():
        raise RuntimeError(f"original path is a symlink; refusing to swap: {orig_path}")
    if not orig_path.exists():
        raise FileNotFoundError(f"original file missing: {orig_path}")
    if not orig_path.is_file():
        raise RuntimeError(f"original path is not a regular file: {orig_path}")
    if not job["staged_path"]:
        raise FileNotFoundError(f"staged encode missing: {staged_path}")
    if staged_path.is_symlink():
        raise RuntimeError(f"staged encode is a symlink; refusing to swap: {staged_path}")
    if not staged_path.exists():
        raise FileNotFoundError(f"staged encode missing: {staged_path}")
    if not staged_path.is_file():
        raise RuntimeError(f"staged encode is not a regular file: {staged_path}")

    staging_root = Path(staging_dir) if staging_dir else _default_staging_dir()
    real_root = Path(os.path.realpath(staging_root))
    real_staged = Path(os.path.realpath(staged_path))
    if real_staged == real_root or not _is_within(real_staged, real_root):
        raise RuntimeError(f"staged encode is outside the staging directory; refusing to swap: {staged_path}")
    if staged_path.parent.name != str(int(job_id)):
        raise RuntimeError(f"staged encode is not in this job's staging folder; refusing to swap: {staged_path}")

    # Refuse if the source changed since the job recorded its size.
    recorded_size = job.get("orig_bytes")
    if recorded_size is None:
        recorded_size = job.get("bytes_before")
    if recorded_size is not None:
        cur_size = orig_path.stat().st_size
        if int(cur_size) != int(recorded_size):
            raise RuntimeError(
                f"original file size changed since this job started "
                f"({int(recorded_size)} -> {cur_size} bytes); refusing to swap: {orig_path}"
            )

    staged_size = staged_path.stat().st_size
    if staged_size <= 0:
        raise RuntimeError(f"staged encode is empty: {staged_path}")

    orig_dir = orig_path.parent
    target_path = _target_path_for(orig_path)
    if target_path != orig_path and os.path.lexists(target_path):
        raise RuntimeError(
            f"Cannot swap: converting {orig_path.name} would overwrite an existing file {target_path}. "
            "Move or rename that file, then retry Approve."
        )
    tmp_path = orig_dir / f".vd-tmp.{job_id}.{target_path.name}"
    originals_dir = orig_dir / ".vd-originals"
    if originals_dir.is_symlink():
        raise RuntimeError(f".vd-originals is a symlink; refusing to swap: {originals_dir}")

    # Graceful pre-swap NFS writability check before copying anything over NFS.
    dir_ok, perm_info = check_dir_writable(orig_dir)
    if dir_ok and originals_dir.exists():
        bak_ok, bak_info = check_dir_writable(originals_dir)
        if not bak_ok:
            dir_ok = False
            perm_info = f".vd-originals: {bak_info}"
    try:
        vddb.run_write(
            conn,
            lambda: vddb.set_dir_writability(conn, str(orig_path), 1 if dir_ok else 0, perm_info),
        )
    except Exception:
        pass
    if not dir_ok:
        raise PermissionError(
            f"Cannot swap: folder is not writable over NFS ({perm_info}). "
            "Fix folder permissions on the NAS (e.g. grant write access to Synology admin/uid 1024), "
            "then retry Approve."
        )

    backup_path = originals_dir / orig_path.name
    if os.path.lexists(backup_path):
        backup_path = originals_dir / f"{orig_path.stem}.vd{job_id}{orig_path.suffix}"
    if backup_path.is_symlink():
        raise RuntimeError(f"backup destination is a symlink; refusing to swap: {backup_path}")

    try:
        _copy_staged_exclusive(staged_path, tmp_path)
        if tmp_path.stat().st_size != staged_size:
            raise RuntimeError("copied temp file size mismatch")
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise

    originals_dir.mkdir(exist_ok=True)
    if originals_dir.is_symlink():
        raise RuntimeError(f".vd-originals is a symlink; refusing to swap: {originals_dir}")
    moved_orig = False
    try:
        shutil.move(str(orig_path), str(backup_path))
        moved_orig = True
        os.replace(str(tmp_path), str(target_path))
        progress["replaced"] = True
    except Exception:
        if moved_orig and backup_path.exists() and not orig_path.exists():
            try:
                shutil.move(str(backup_path), str(orig_path))
            except Exception:
                pass
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise

    try:
        staged_path.unlink()
    except OSError:
        pass

    now = time.time()
    try:
        new_mtime = target_path.stat().st_mtime
    except OSError:
        new_mtime = now
    chk_obj = {}
    try:
        if job.get("checks_json"):
            chk_obj = json.loads(job["checks_json"]) or {}
    except Exception:
        chk_obj = {}
    eff_algo = int(chk_obj.get("algo_version") or (chk_obj.get("pre_analysis") or {}).get("algo_version") or 1)
    chosen_q = None
    if isinstance(chk_obj.get("pre_analysis"), dict) and chk_obj["pre_analysis"].get("winner"):
        chosen_q = str(chk_obj["pre_analysis"]["winner"].get("quality_label") or "")

    def _commit_swap():
        conn.execute(
            """
            UPDATE jobs
               SET state = 'completed',
                   stage = 'completed',
                   progress_pct = 100.0,
                   swapped_at = ?,
                   reviewed_at = COALESCE(reviewed_at, ?),
                   finished_at = COALESCE(finished_at, ?),
                   orig_backup_path = ?
             WHERE id = ?
            """,
            (now, now, now, str(backup_path), job_id),
        )
        ref = _refresh_files_row_after_swap(conn, orig_path, target_path, staged_size, now)
        _record_original_backup(conn, str(backup_path), job_id, str(orig_path))
        # Persistent savings ledger, in the same transaction as state='completed'.
        ledger_before = job.get("orig_bytes")
        if ledger_before is None:
            ledger_before = job.get("bytes_before")
        if ledger_before is None:
            try:
                ledger_before = backup_path.stat().st_size
            except OSError:
                ledger_before = None
        if ledger_before is not None:
            vddb.record_reclaimed(
                conn,
                job_id=job_id,
                path=str(orig_path),
                bytes_before=int(ledger_before),
                bytes_after=int(staged_size),
                preset=job.get("preset"),
                swapped_at=now,
            )
        vddb.record_stamp(
            conn, str(target_path), staged_size, new_mtime,
            algo_version=eff_algo,
            verdict="encoded",
            chosen_preset=job.get("preset"),
            chosen_quality=chosen_q,
            predicted_save_pct=job.get("save_pct"),
            predicted_vmaf=job.get("vmaf_mean"),
            detail={"job_id": job_id, "orig_bytes": job.get("orig_bytes"), "new_bytes": staged_size},
        )
        vddb.add_event(
            conn, "encode_swapped", str(orig_path),
            json.dumps({"job_id": job_id, "backup": str(backup_path), "new_bytes": staged_size}),
        )
        return ref

    refresh = vddb.run_write(conn, _commit_swap)
    return {
        "ok": True,
        "job_id": job_id,
        "target_path": str(target_path),
        "orig_backup_path": str(backup_path),
        "new_bytes": staged_size,
        "files_refreshed": refresh.get("probed"),
        "video_codec": refresh.get("video_codec"),
    }


def undo_job(conn: sqlite3.Connection, job_id: int) -> dict:
    """Restore original from .vd-originals/ and remove swapped encode."""
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise ValueError(f"job {job_id} not found")
    job = dict(row)
    if job["state"] != "completed":
        raise ValueError(f"job {job_id} is in state '{job['state']}', only completed jobs can be reverted")

    orig_path = Path(job["path"])
    backup_path = Path(job["orig_backup_path"] or "")
    if not job["orig_backup_path"] or not is_original_backup_path(backup_path):
        raise RuntimeError(f"backup path is not inside a .vd-originals folder; refusing to undo: {backup_path}")
    if backup_path.parent.is_symlink():
        raise RuntimeError(f".vd-originals is a symlink; refusing to undo: {backup_path.parent}")
    if backup_path.is_symlink():
        raise RuntimeError(f"backup file is a symlink; refusing to undo: {backup_path}")
    if not backup_path.exists():
        raise FileNotFoundError(f"backup file missing: {backup_path}")
    if not backup_path.is_file():
        raise RuntimeError(f"backup path is not a regular file; refusing to undo: {backup_path}")

    target_path = _target_path_for(orig_path)
    if target_path.is_symlink():
        raise RuntimeError(f"current file is a symlink; refusing to undo: {target_path}")
    if orig_path.is_symlink():
        raise RuntimeError(f"original path is a symlink; refusing to undo: {orig_path}")
    if target_path != orig_path and os.path.lexists(orig_path):
        raise RuntimeError(
            f"Cannot undo: restoring {orig_path.name} would overwrite an existing file. Move it aside, then retry Undo."
        )
    undo_tmp = target_path.parent / f".vd-undo-tmp.{job_id}.{target_path.name}"
    if undo_tmp.is_symlink():
        raise RuntimeError(f"undo temp path is a symlink; refusing to undo: {undo_tmp}")

    moved_target = False
    try:
        if target_path.exists():
            os.replace(str(target_path), str(undo_tmp))
            moved_target = True
        shutil.move(str(backup_path), str(orig_path))
        if moved_target and undo_tmp.exists():
            undo_tmp.unlink()
    except Exception:
        if moved_target and undo_tmp.exists() and not target_path.exists():
            try:
                os.replace(str(undo_tmp), str(target_path))
            except Exception:
                pass
        raise

    orig_size = orig_path.stat().st_size
    orig_mtime = orig_path.stat().st_mtime
    conn.execute(
        "UPDATE jobs SET state = 'reverted', stage = 'reverted' WHERE id = ?",
        (job_id,),
    )
    conn.execute(
        "UPDATE files SET size_bytes = ?, mtime = ?, deleted_at = NULL WHERE path = ?",
        (orig_size, orig_mtime, str(orig_path)),
    )
    _mark_original_backup_removed(conn, str(backup_path), "reverted")
    vddb.add_event(conn, "encode_reverted", str(orig_path), json.dumps({"job_id": job_id}))
    # Swaps made before the ledger existed are picked up from jobs/events first,
    # then this swap is marked reverted so it stops counting toward savings.
    vddb.backfill_reclaimed_ledger(conn)
    vddb.mark_reclaimed_reverted(conn, job_id=job_id, path=str(orig_path), reverted_at=time.time())
    conn.commit()
    return {"ok": True, "job_id": job_id, "restored_path": str(orig_path)}


def reject_job(conn: sqlite3.Connection, job_id: int, add_skip: bool = False) -> dict:
    """Reject an awaiting_review job, deleting its staged .mkv."""
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise ValueError(f"job {job_id} not found")
    job = dict(row)
    if job["state"] not in ("awaiting_review", "failed_check"):
        raise ValueError(f"job {job_id} is in state '{job['state']}', cannot reject")

    staged = Path(job["staged_path"] or "")
    if staged.exists():
        try:
            staged.unlink()
        except OSError:
            pass

    now = time.time()
    conn.execute(
        "UPDATE jobs SET state = 'rejected', stage = 'rejected', reviewed_at = ? WHERE id = ?",
        (now, job_id),
    )
    if add_skip:
        conn.execute(
            """
            INSERT INTO skips (path, size_bytes, target_kbps, skipped_at, kind)
            VALUES (?, ?, NULL, ?, 'file')
            ON CONFLICT(path) DO UPDATE SET skipped_at = excluded.skipped_at
            """,
            (job["path"], job.get("orig_bytes") or job.get("bytes_before"), now),
        )
        conn.execute("UPDATE files SET manual_skip = 1 WHERE path = ?", (job["path"],))
    vddb.add_event(conn, "encode_rejected", job["path"], json.dumps({"job_id": job_id, "skip": add_skip}))
    conn.commit()
    return {"ok": True, "job_id": job_id, "skipped": add_skip}


_UNSET = object()


def requeue_job(
    conn: sqlite3.Connection,
    cfg: dict,
    job_id: int,
    preset: str | None = None,
    tune: str | None = None,
    audio_plan=_UNSET,
) -> dict:
    """Reset a failed/failed_check/rejected/canceled job back to queued and remove partial staging.

    Optional preset/tune override the job's encoder settings for the next run.
    """
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise ValueError(f"job {job_id} not found")
    job = dict(row)
    allowed = ("failed", "failed_check", "rejected", "canceled", "skipped_optimal")
    if job["state"] not in allowed:
        raise ValueError(f"job {job_id} is in state '{job['state']}', only {', '.join(allowed)} jobs can be re-queued")

    enc_cfg = vdcfg.encode_config(cfg)
    new_preset = job.get("preset") or enc_cfg["default_preset"]
    new_tune = (job.get("tune") or "").strip()
    if preset is not None and str(preset).strip():
        new_preset = str(preset).strip()
        if new_preset not in vdcfg.SUPPORTED_PRESETS:
            raise ValueError(f"unsupported preset: {new_preset}")
    if tune is not None:
        new_tune = str(tune).strip()
    elif preset is not None and str(preset).strip() and new_preset != (job.get("preset") or ""):
        # Preset changed and no tune supplied: drop a tune that the new encoder cannot use.
        new_tune = ""
    allowed_tunes = vdcfg.SUPPORTED_X264_TUNES if new_preset == "x264" else vdcfg.SUPPORTED_X265_TUNES
    if new_preset == "auto" or vdplat.is_hw_preset(new_preset):
        if tune is not None:
            new_tune = ""
    elif new_tune not in allowed_tunes:
        raise ValueError(f"unsupported tune for {new_preset}: {new_tune}")

    work_dir = Path(enc_cfg["staging_dir"]) / str(job_id)
    if work_dir.exists() and work_dir.is_dir():
        shutil.rmtree(work_dir, ignore_errors=True)

    if audio_plan is _UNSET:
        new_audio_plan_json = job.get("audio_plan_json")
    elif audio_plan is None:
        new_audio_plan_json = None
    else:
        validated_ap = validate_audio_plan(audio_plan)
        new_audio_plan_json = json.dumps(validated_ap) if validated_ap else None

    now = time.time()
    conn.execute(
        """
        UPDATE jobs
           SET state = 'queued', stage = 'queued',
               preset = ?, tune = ?, audio_plan_json = ?,
               selected_at = ?, started_at = NULL, finished_at = NULL, reviewed_at = NULL,
               progress_pct = 0.0, fps = NULL, speed = NULL, eta_sec = NULL,
               error = NULL, failure_reason = NULL,
               checks_json = NULL, out_probe = NULL,
               vmaf_mean = NULL, vmaf_p5 = NULL, vmaf_min = NULL, worst_ts = NULL,
               worst_before_png = NULL, worst_after_png = NULL,
               staged_path = NULL, new_bytes = NULL, bytes_after = NULL,
               save_bytes = NULL, save_pct = NULL
         WHERE id = ?
        """,
        (new_preset, new_tune, new_audio_plan_json, now, job_id),
    )
    vddb.add_event(conn, "encode_requeued", job["path"], json.dumps({"job_id": job_id, "preset": new_preset, "tune": new_tune}))
    conn.commit()
    return {"ok": True, "job_id": job_id, "preset": new_preset, "tune": new_tune, "message": f"Re-queued job #{job_id} with {new_preset}"}


def _stop_worker_if_running(db_path: Path, conn: sqlite3.Connection) -> dict:
    """Send SIGTERM to running vd-encode worker if any, wait briefly for exit."""
    import signal as _sig
    lock_path = db_path.parent / "encode.lock"
    # Only signal a PID while a live worker actually holds encode.lock.
    # Otherwise the PID in the lock file / encode_status may be stale and reused
    # by an unrelated process.
    if not encode_lock_held(lock_path):
        return {"stopped": False, "pid": None, "reason": "encode lock is not held"}
    pid: int | None = None
    if lock_path.exists():
        try:
            pid = int(lock_path.read_text().strip())
        except Exception:
            pid = None
    if not pid:
        row = conn.execute("SELECT pid FROM encode_status WHERE id = 1").fetchone()
        if row and row["pid"]:
            pid = int(row["pid"])
    if not pid or pid <= 1 or pid == os.getpid() or not pid_is_alive(pid):
        return {"stopped": False, "pid": None}
    try:
        os.kill(pid, _sig.SIGTERM)
    except ProcessLookupError:
        return {"stopped": False, "pid": None}
    for _ in range(20):
        if not pid_is_alive(pid):
            break
        time.sleep(0.2)
    return {"stopped": True, "pid": pid}


def perform_reset(
    conn: sqlite3.Connection,
    cfg: dict,
    scope: str,
    dry_run: bool = False,
    db_path: str | Path | None = None,
    wipe_files: bool = False,
) -> dict:
    """Master reset/cleanup helper shared by vd-reset CLI and vd-web Settings.

    Scopes: 'stuck_jobs', 'all_jobs', 'deleted', 'errors', 'all'.
    Safety: NEVER touches NAS media files or .vd-originals/ directories.
    """
    valid_scopes = ("stuck_jobs", "all_jobs", "deleted", "errors", "all")
    if scope not in valid_scopes:
        raise ValueError(f"invalid reset scope '{scope}'; expected one of {', '.join(valid_scopes)}")

    enc_cfg = vdcfg.encode_config(cfg)
    staging_root = Path(enc_cfg["staging_dir"]).resolve()
    # Safety guard: refuse to touch staging_root if it points to /mnt or /System/Volumes/Data/mnt
    if str(staging_root).startswith(("/mnt", "/System/Volumes/Data/mnt", "/Volumes")):
        raise RuntimeError(f"refusing to clean staging_dir pointing at mounted volume: {staging_root}")

    do_stuck = scope == "stuck_jobs"
    do_all_jobs = scope in ("all_jobs", "all")
    do_deleted = scope in ("deleted", "all")
    do_errors = scope in ("errors", "all")
    do_wipe_files = bool(wipe_files and scope == "all")

    summary: dict = {
        "scope": scope,
        "dry_run": dry_run,
        "jobs_removed": 0,
        "staging_dirs_removed": [],
        "deleted_purged": 0,
        "errors_cleared": False,
        "files_wiped": 0,
        "worker_stopped": None,
    }

    if do_stuck:
        stuck_states = ("running", "encoding", "validating", "failed", "failed_check", "canceled")
        rows = conn.execute(
            "SELECT id FROM jobs WHERE state IN ('running','encoding','validating','failed','failed_check','canceled')"
        ).fetchall()
        ids = [int(r["id"]) for r in rows]
        summary["jobs_removed"] = len(ids)
        for jid in ids:
            d = staging_root / str(jid)
            if d.exists():
                summary["staging_dirs_removed"].append(str(d))
        if not dry_run:
            if db_path:
                reconcile_dead_worker(conn, db_path)
            if ids:
                qmarks = ",".join("?" for _ in ids)
                conn.execute(f"DELETE FROM jobs WHERE id IN ({qmarks})", ids)
            for d_str in summary["staging_dirs_removed"]:
                shutil.rmtree(d_str, ignore_errors=True)
            st = conn.execute("SELECT state FROM encode_status WHERE id = 1").fetchone()
            if st and st["state"] in ("dead", "running", "starting"):
                if not (db_path and encode_lock_held(Path(db_path).parent / "encode.lock")):
                    vddb.set_encode_status(
                        conn, pid=None, state="idle", job_id=None, current_path=None,
                        stage="idle", progress_pct=None, fps=None, speed=None, eta_sec=None,
                        message="Reset (stuck jobs cleared)",
                    )

    if do_all_jobs:
        summary["jobs_removed"] = int(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
        if staging_root.exists() and staging_root.is_dir() and not staging_root.is_symlink():
            numeric_dirs = []
            for child in sorted(staging_root.iterdir()):
                # Only numeric per-job directories that are real directories.
                if child.name.isdigit() and not child.is_symlink() and child.is_dir():
                    numeric_dirs.append(child)
            marker = staging_root / STAGING_MARKER
            has_marker = marker.is_file() and not marker.is_symlink()
            if not has_marker and not numeric_dirs:
                summary["staging_cleanup_skipped"] = (
                    "staging_dir has no .vd-staging marker and no numeric job directories; left untouched"
                )
            else:
                for child in numeric_dirs:
                    summary["staging_dirs_removed"].append(str(child))
        if not dry_run:
            if db_path:
                summary["worker_stopped"] = _stop_worker_if_running(Path(db_path), conn)
            conn.execute("DELETE FROM jobs")
            for p_str in summary["staging_dirs_removed"]:
                p = Path(p_str)
                if p.name.isdigit() and p.is_dir() and not p.is_symlink() and p.parent == staging_root:
                    shutil.rmtree(p, ignore_errors=True)
            vddb.set_encode_status(
                conn, pid=None, state="idle", job_id=None, current_path=None,
                stage="idle", progress_pct=None, fps=None, speed=None, eta_sec=None,
                message="Reset (all jobs cleared)",
            )

    if do_deleted:
        summary["deleted_purged"] = int(
            conn.execute("SELECT COUNT(*) FROM files WHERE deleted_at IS NOT NULL").fetchone()[0]
        )
        if not dry_run and summary["deleted_purged"] > 0:
            vddb.purge_deleted(conn, older_than_days=0)

    if do_errors:
        summary["errors_cleared"] = True
        if not dry_run:
            vddb.set_scan_status(
                conn, state="done", errors=0, last_error=None, message="Error banner cleared",
            )
            st = conn.execute("SELECT state FROM encode_status WHERE id = 1").fetchone()
            if st and st["state"] in ("dead", "paused_cap"):
                vddb.set_encode_status(
                    conn, pid=None, state="idle", job_id=None, current_path=None,
                    stage="idle", progress_pct=None, fps=None, speed=None, eta_sec=None,
                    message="Error state cleared",
                )

    if do_wipe_files:
        summary["files_wiped"] = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        if not dry_run:
            conn.execute("DELETE FROM decisions")
            conn.execute("DELETE FROM files")

    if not dry_run:
        vddb.add_event(conn, "maintenance_reset", "", json.dumps({
            "scope": scope,
            "jobs_removed": summary["jobs_removed"],
            "staging_removed": len(summary["staging_dirs_removed"]),
            "deleted_purged": summary["deleted_purged"],
            "errors_cleared": summary["errors_cleared"],
            "files_wiped": summary["files_wiped"],
        }))
        conn.commit()
    return summary




def _vmaf_log_name(log_path: Path) -> str:
    """Relative libvmaf log filename; ffmpeg runs with cwd=log_path.parent.

    Keeps staging_dir out of the filtergraph string entirely, so characters in
    the staging path (':', ',', '[', quotes, backslashes) cannot alter the graph.
    """
    name = Path(log_path).name
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name or ""):
        raise RuntimeError(f"unsafe VMAF log filename: {name!r}")
    return name


def _score_clip_vmaf(
    ffmpeg_bin: str,
    src_clip: Path,
    dst_clip: Path,
    fps: float,
    log_json: Path,
    stop_event: threading.Event | None = None,
) -> list[float]:
    """Score one short encoded clip against its extracted source clip with frame-indexed libvmaf."""
    fps_val = fps if (fps and 1.0 <= fps <= 120.0) else 24.0

    def _run_once(shift_dist: int = 0, shift_ref: int = 0) -> list[float]:
        if log_json.exists():
            try:
                log_json.unlink()
            except OSError:
                pass
        dist_f = f"[0:v]trim=start_frame={shift_dist},setpts=N/({fps_val:.6f}*TB)[dist]" if shift_dist > 0 else f"[0:v]setpts=N/({fps_val:.6f}*TB)[dist]"
        ref_f = f"[1:v]trim=start_frame={shift_ref},setpts=N/({fps_val:.6f}*TB)[ref]" if shift_ref > 0 else f"[1:v]setpts=N/({fps_val:.6f}*TB)[ref]"
        flt = f"{dist_f};{ref_f};[dist][ref]libvmaf=log_fmt=json:log_path={_vmaf_log_name(log_json)}:n_threads=4"
        cmd = [
            ffmpeg_bin, "-hide_banner", "-v", "error",
            "-i", os.path.abspath(dst_clip),
            "-i", os.path.abspath(src_clip),
            "-lavfi", flt,
            "-f", "null", "-",
        ]
        proc = _popen_media(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, cwd=os.path.abspath(Path(log_json).parent))
        t0 = time.time()
        while proc.poll() is None:
            if stop_event is not None and stop_event.is_set():
                _terminate_proc(proc)
                return []
            if time.time() - t0 > 180:
                _terminate_proc(proc)
                return []
            time.sleep(0.15)
        if proc.returncode != 0 or not log_json.exists():
            return []
        try:
            data = json.loads(log_json.read_text())
            vals = []
            for fr in data.get("frames", []) or []:
                m = fr.get("metrics", {}) or {}
                v = _float_or_none(m.get("vmaf"))
                if v is not None:
                    vals.append(v)
            return vals
        except Exception:
            return []

    best = _run_once(0, 0)
    best_mean = (sum(best) / len(best)) if best else -1.0
    # If open-GOP / B-frame reorder shifted clip by 1-2 frames, test small shifts.
    if best_mean < 85.0:
        for sd, sr in ((1, 0), (0, 1), (2, 0), (0, 2)):
            if stop_event is not None and stop_event.is_set():
                break
            cand = _run_once(sd, sr)
            if cand:
                cm = sum(cand) / len(cand)
                if cm > best_mean + 2.0:
                    best = cand
                    best_mean = cm
                    if best_mean >= 92.0:
                        break
    return best


def auto_hw_ladder(ffmpeg_bin: str) -> list[tuple[str, int, str]]:
    """Hardware steps of the auto pre-analysis ladder for this host.

    Returns [(preset, quality, label), ...]: a first try and a higher-quality retry,
    or [] when no usable hardware encoder exists.
    """
    caps = vdplat.detect_capabilities(ffmpeg_bin)
    if caps["os"] == "darwin" and (caps["has_vt_hevc"] or vdplat.probe_failed(ffmpeg_bin)):
        return [("vt_h265_10bit", 55, "vt_h265_10bit q=55"),
                ("vt_h265_10bit", 65, "vt_h265_10bit q=65")]
    if caps["has_nvenc_hevc"]:
        return [("nvenc_h265_10bit", 26, "nvenc_h265_10bit cq=26"),
                ("nvenc_h265_10bit", 22, "nvenc_h265_10bit cq=22")]
    return []


def analyze_file_for_encode(
    ffmpeg_bin: str,
    ffprobe_bin: str,
    src_path: str,
    orig_bytes: int,
    duration: float,
    fps: float,
    probe: dict,
    enc_cfg: dict,
    work_dir: Path,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
    job_audio_plan: dict | None = None,
) -> dict:
    """Stage 2 short-sample pre-analysis: extract 3x10s clips and test a fast preset ladder.

    Returns {algo_version, winner, trials, clips, est_video_bytes, non_video_bytes, elapsed_sec}.
    """
    t_start = time.time()
    algo_version = int(enc_cfg.get("algo_version", 1) or 1)
    min_mean = float(enc_cfg.get("vmaf_min_mean", 93.0))
    min_p5 = float(enc_cfg.get("vmaf_min_p5", 89.0))
    min_save_pct = float(enc_cfg.get("min_save_pct", 15.0))

    probe_dir = Path(work_dir) / "probe"
    probe_dir.mkdir(parents=True, exist_ok=True)

    def _prog(pct: float, msg: str):
        if progress_cb:
            try:
                progress_cb(pct, msg)
            except Exception:
                pass

    try:
        if duration >= 60.0:
            clip_sec = 10.0
            raw_ts = [duration * 0.20, duration * 0.50, duration * 0.80]
            positions = [max(0.0, min(t, duration - clip_sec - 2.0)) for t in raw_ts]
        else:
            clip_sec = min(10.0, max(2.0, duration * 0.5))
            positions = [max(0.0, duration * 0.25)]

        _prog(5.0, f"Extracting {len(positions)}x{int(round(clip_sec))}s sample clips")
        clips = []
        for idx, ts in enumerate(positions):
            if cancel_event is not None and cancel_event.is_set():
                return {"algo_version": algo_version, "winner": None, "trials": [], "canceled": True, "elapsed_sec": round(time.time() - t_start, 2)}
            src_clip = probe_dir / f"src_{idx}.mkv"
            ext_cmd = [
                ffmpeg_bin, "-hide_banner", "-y", "-v", "error",
                "-ss", f"{ts:.3f}",
                "-i", src_path,
                "-t", f"{clip_sec:.3f}",
                "-map", "0:v:0",
                "-c:v", "copy",
                "-an", "-sn", "-dn",
                "-avoid_negative_ts", "make_zero",
                str(src_clip),
            ]
            r = _run_media(ext_cmd, capture_output=True, text=True, timeout=60)
            if r.returncode != 0 or not src_clip.exists() or src_clip.stat().st_size <= 0:
                continue
            c_bytes = src_clip.stat().st_size
            c_dur = clip_sec
            try:
                cp = probe_media(ffprobe_bin, str(src_clip), timeout=20)
                if cp.get("duration") and cp["duration"] > 0.5:
                    c_dur = float(cp["duration"])
            except Exception:
                pass
            clips.append({"idx": idx, "ts": round(ts, 2), "path": src_clip, "bytes": c_bytes, "duration": c_dur})

        if not clips:
            raise RuntimeError("failed to extract any sample clips for pre-analysis")

        src_clip_bytes = sum(c["bytes"] for c in clips)
        src_clip_dur = sum(c["duration"] for c in clips)
        if duration > 0 and src_clip_dur > 0:
            est_video_bytes = min(float(orig_bytes), max(1.0, src_clip_bytes * (duration / src_clip_dur)))
        else:
            est_video_bytes = float(orig_bytes)
        non_video_bytes = max(0.0, float(orig_bytes) - est_video_bytes)
        audio_plan = plan_audio_sub_args(probe, enc_cfg, aac_encoder=detect_aac_encoder(ffmpeg_bin), audio_plan=job_audio_plan)
        if audio_plan.get("modified") and audio_plan.get("est_audio_saved_bytes", 0) > 0:
            est_non_video_after = max(
                float(audio_plan.get("est_audio_bytes") or 0),
                non_video_bytes - float(audio_plan["est_audio_saved_bytes"]),
            )
        else:
            est_non_video_after = non_video_bytes

        def _run_trial(cand_preset: str, cand_q: int, cand_speed: str | None, label: str, pct_base: float) -> dict:
            t0 = time.time()
            _prog(pct_base, f"Probing {label}…")
            dst_total_bytes = 0
            all_scores: list[float] = []
            for c in clips:
                if cancel_event is not None and cancel_event.is_set():
                    return {"preset": cand_preset, "quality": cand_q, "quality_label": label, "canceled": True}
                dst_clip = probe_dir / f"dst_{cand_preset}_{cand_q}_{c['idx']}.mkv"
                enc_cmd = build_ffmpeg_cmd(
                    ffmpeg_bin, str(c["path"]), str(dst_clip),
                    cand_preset, enc_cfg, "", probe,
                    quality_override=cand_q,
                    preset_speed_override=cand_speed,
                    video_only=True,
                )
                proc = _popen_media(enc_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                t_enc = time.time()
                while proc.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        _terminate_proc(proc)
                        return {"preset": cand_preset, "quality": cand_q, "quality_label": label, "canceled": True}
                    if time.time() - t_enc > 240:
                        _terminate_proc(proc)
                        break
                    time.sleep(0.15)
                if proc.returncode != 0 or not dst_clip.exists() or dst_clip.stat().st_size <= 0:
                    err_s = ""
                    try:
                        err_s = (proc.stderr.read() if proc.stderr else "")[-200:]
                    except Exception:
                        pass
                    return {
                        "preset": cand_preset,
                        "quality_override": cand_q,
                        "preset_speed_override": cand_speed,
                        "quality_label": label,
                        "ok": False,
                        "vmaf_mean": None,
                        "vmaf_p5": None,
                        "vmaf_min": None,
                        "predicted_save_pct": None,
                        "elapsed_sec": round(time.time() - t0, 2),
                        "reason": f"encode error (rc={proc.returncode}): {err_s.strip()}",
                    }
                dst_total_bytes += dst_clip.stat().st_size
                log_json = probe_dir / f"vmaf_{cand_preset}_{cand_q}_{c['idx']}.json"
                clip_scores = _score_clip_vmaf(ffmpeg_bin, c["path"], dst_clip, fps, log_json, stop_event=cancel_event)
                all_scores.extend(clip_scores)
                try:
                    dst_clip.unlink()
                except OSError:
                    pass
                try:
                    if log_json.exists():
                        log_json.unlink()
                except OSError:
                    pass

            if not all_scores:
                return {
                    "preset": cand_preset,
                    "quality_override": cand_q,
                    "preset_speed_override": cand_speed,
                    "quality_label": label,
                    "ok": False,
                    "vmaf_mean": None,
                    "vmaf_p5": None,
                    "vmaf_min": None,
                    "predicted_save_pct": None,
                    "elapsed_sec": round(time.time() - t0, 2),
                    "reason": "no VMAF scores produced",
                }

            all_scores.sort()
            v_mean = round(sum(all_scores) / len(all_scores), 2)
            v_p5 = round(_percentile(all_scores, 5.0), 2)
            v_min = round(all_scores[0], 2)
            video_ratio = dst_total_bytes / max(1, src_clip_bytes)
            pred_total = est_non_video_after + est_video_bytes * video_ratio
            pred_save = round(((orig_bytes - pred_total) / orig_bytes * 100.0) if orig_bytes > 0 else 0.0, 2)
            vmaf_ok = (v_mean >= min_mean) and (v_p5 >= min_p5)
            save_ok = pred_save >= min_save_pct
            reasons = []
            if not vmaf_ok:
                reasons.append(f"VMAF {v_mean}/{v_p5} < {min_mean}/{min_p5}")
            if not save_ok:
                reasons.append(f"save {pred_save:.1f}% < {min_save_pct:.1f}%")
            return {
                "preset": cand_preset,
                "quality_override": cand_q,
                "preset_speed_override": cand_speed,
                "quality_label": label,
                "ok": vmaf_ok and save_ok,
                "vmaf_ok": vmaf_ok,
                "save_ok": save_ok,
                "vmaf_mean": v_mean,
                "vmaf_p5": v_p5,
                "vmaf_min": v_min,
                "predicted_save_pct": pred_save,
                "frames": len(all_scores),
                "elapsed_sec": round(time.time() - t0, 2),
                "reason": "pass" if (vmaf_ok and save_ok) else "; ".join(reasons),
            }

        trials: list[dict] = []
        winner: dict | None = None

        # Ladder Steps 1-2: hardware H.265 10-bit (VideoToolbox q=55 -> q=65 on macOS,
        # NVENC cq=26 -> cq=22 elsewhere). The retry only runs if the first try failed VMAF.
        hw_steps = auto_hw_ladder(ffmpeg_bin)
        if hw_steps:
            p1, q1, l1 = hw_steps[0]
            t1 = _run_trial(p1, q1, None, l1, 20.0)
            if t1.get("canceled"):
                return {"algo_version": algo_version, "winner": None, "trials": trials, "canceled": True, "elapsed_sec": round(time.time() - t_start, 2)}
            trials.append(t1)
            if t1.get("ok"):
                winner = t1

            if winner is None and not t1.get("vmaf_ok"):
                p2, q2, l2 = hw_steps[1]
                t2 = _run_trial(p2, q2, None, l2, 45.0)
                if t2.get("canceled"):
                    return {"algo_version": algo_version, "winner": None, "trials": trials, "canceled": True, "elapsed_sec": round(time.time() - t_start, 2)}
                trials.append(t2)
                if t2.get("ok"):
                    winner = t2

        # Ladder Step 3: CPU x265_10bit crf=21 (medium) for grainy/concert or tough sources
        if winner is None:
            t3 = _run_trial("x265_10bit", 21, "medium", "x265_10bit crf=21", 65.0)
            if t3.get("canceled"):
                return {"algo_version": algo_version, "winner": None, "trials": trials, "canceled": True, "elapsed_sec": round(time.time() - t_start, 2)}
            trials.append(t3)
            if t3.get("ok"):
                winner = t3

        # Ladder Step 4: CPU x264 crf=21 (medium) final fallback
        if winner is None:
            t4 = _run_trial("x264", 21, "medium", "x264 crf=21", 85.0)
            if t4.get("canceled"):
                return {"algo_version": algo_version, "winner": None, "trials": trials, "canceled": True, "elapsed_sec": round(time.time() - t_start, 2)}
            trials.append(t4)
            if t4.get("ok"):
                winner = t4

        _prog(100.0, f"Pre-analysis complete: {winner['quality_label']}" if winner else "Pre-analysis: file is already optimal")
        return {
            "algo_version": algo_version,
            "winner": winner,
            "trials": trials,
            "clips": [{"ts": c["ts"], "duration": round(c["duration"], 2), "bytes": c["bytes"]} for c in clips],
            "est_video_bytes": int(round(est_video_bytes)),
            "non_video_bytes": int(round(non_video_bytes)),
            "elapsed_sec": round(time.time() - t_start, 2),
        }
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)


def process_job(
    conn: sqlite3.Connection,
    cfg: dict,
    job_id: int,
    stop_event: threading.Event,
    hw_sem: threading.Semaphore | None = None,
    cpu_sem: threading.Semaphore | None = None,
    vt_sem: threading.Semaphore | None = None,
) -> str:
    """Run encode -> structural checks -> decode check -> VMAF -> review/swap for one job."""
    if hw_sem is None:
        hw_sem = vt_sem  # legacy keyword
    enc_cfg = vdcfg.encode_config(cfg)
    ffmpeg_bin = vdplat.tool_from_config(cfg, "ffmpeg")
    ffprobe_bin = vdplat.tool_from_config(cfg, "ffprobe")
    _LAST_FFPROBE[0] = ffprobe_bin

    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise ValueError(f"job {job_id} not found")
    job = dict(row)
    src = job["path"]
    preset = job.get("preset") or enc_cfg["default_preset"]
    if preset not in vdcfg.SUPPORTED_PRESETS:
        preset = enc_cfg["default_preset"]
    tune = (job.get("tune") or "").strip()

    staging_root = Path(enc_cfg["staging_dir"])
    ensure_staging_marker(staging_root)
    work_dir = staging_root / str(job_id)
    work_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(src).stem
    dst = str(work_dir / f"{stem}.mkv")

    started_at = time.time()
    pid = os.getpid()

    _last_status = {"stage": None, "ts": 0.0}

    def _update_status(stage: str, pct: float | None = None, fps: float | None = None,
                       speed: float | None = None, eta: float | None = None, msg: str = ""):
        now_ts = time.time()
        if (
            stage == "encoding"
            and _last_status["stage"] == "encoding"
            and (now_ts - _last_status["ts"]) < 1.2
            and (pct is None or pct < 99.5)
        ):
            return
        _last_status["stage"] = stage
        _last_status["ts"] = now_ts
        pw = read_power_watts()

        def _do():
            conn.execute(
                """
                UPDATE jobs
                   SET stage = ?, progress_pct = COALESCE(?, progress_pct),
                       fps = COALESCE(?, fps), speed = COALESCE(?, speed), eta_sec = ?,
                       power_watts = COALESCE(?, power_watts), note = ?
                 WHERE id = ?
                """,
                (stage, pct, fps, speed, eta, pw, msg or None, job_id),
            )
            vddb.set_encode_status(
                conn, commit=False,
                pid=pid, state="running", job_id=job_id, current_path=src,
                stage=stage, progress_pct=pct, fps=fps, speed=speed,
                eta_sec=eta, power_watts=pw, started_at=started_at, message=msg,
            )

        vddb.run_write(conn, _do)

    def _fail_job(new_state: str, err_msg: str, checks: dict | None = None,
                  vmaf_res: dict | None = None, keep_staged: bool = False):
        # Keep a small 10s side-by-side preview around the worst frame so a failed
        # job can still be reviewed after its large staged encode is deleted.
        if not keep_staged and new_state == "failed_check":
            try:
                if os.path.exists(dst) and os.path.getsize(dst) > 0 and os.path.exists(src):
                    ts_prev = None
                    if vmaf_res and vmaf_res.get("worst_ts") is not None:
                        ts_prev = float(vmaf_res["worst_ts"])
                    if ts_prev is None:
                        ts_prev = float((src_probe or {}).get("duration") or 0.0) * 0.5
                    generate_preview_clip(
                        ffmpeg_bin, src, dst, ts_prev, work_dir, duration=10.0,
                        sync_offset_sec=(vmaf_res or {}).get("sync_offset_sec"),
                    )
            except Exception:
                pass
        if not keep_staged:
            try:
                if os.path.exists(dst):
                    os.unlink(dst)
            except OSError:
                pass
        now = time.time()
        params = (
            new_state, new_state, now, err_msg, err_msg,
            json.dumps(checks) if checks is not None else None,
            vmaf_res.get("mean") if vmaf_res else None,
            vmaf_res.get("p5") if vmaf_res else None,
            vmaf_res.get("min") if vmaf_res else None,
            vmaf_res.get("worst_ts") if vmaf_res else None,
            vmaf_res.get("worst_before_png") if vmaf_res else None,
            vmaf_res.get("worst_after_png") if vmaf_res else None,
            job_id,
        )

        def _do_fail():
            conn.execute(
                """
                UPDATE jobs
                   SET state = ?, stage = ?, finished_at = ?,
                       error = ?, failure_reason = ?,
                       checks_json = COALESCE(?, checks_json),
                       vmaf_mean = COALESCE(?, vmaf_mean),
                       vmaf_p5 = COALESCE(?, vmaf_p5),
                       vmaf_min = COALESCE(?, vmaf_min),
                       worst_ts = COALESCE(?, worst_ts),
                       worst_before_png = COALESCE(?, worst_before_png),
                       worst_after_png = COALESCE(?, worst_after_png)
                 WHERE id = ?
                """,
                params,
            )
            vddb.add_event(conn, f"encode_{new_state}", src, err_msg[:400])

        vddb.run_write(conn, _do_fail)

    if not os.path.exists(src):
        _fail_job("failed", f"source file not found: {src}")
        return "failed"

    try:
        src_probe = probe_media(ffprobe_bin, src)
    except Exception as e:
        _fail_job("failed", f"source ffprobe error: {e}")
        return "failed"

    orig_bytes = src_probe["size_bytes"]
    job_audio_plan = parse_audio_plan_json(job.get("audio_plan_json"))
    algo_version = int(enc_cfg.get("algo_version", 1) or 1)
    pre_analysis = None
    quality_override = None
    preset_speed_override = None
    eff_preset = preset

    if preset == "auto":
        def _init_auto():
            conn.execute(
                """
                UPDATE jobs
                   SET state = 'running', stage = 'analyzing', started_at = ?,
                       attempts = COALESCE(attempts, 0) + 1,
                       encoder = 'auto', preset = 'auto', tune = '',
                       bytes_before = ?, orig_bytes = ?,
                       progress_pct = 0.0, error = NULL, failure_reason = NULL
                 WHERE id = ?
                """,
                (started_at, orig_bytes, orig_bytes, job_id),
            )
            vddb.set_encode_status(
                conn, commit=False, pid=pid, state="running", job_id=job_id, current_path=src,
                stage="analyzing", progress_pct=0.0, fps=None, speed=None, eta_sec=None,
                power_watts=read_power_watts(), started_at=started_at,
                message="Running Stage 2 pre-analysis",
            )
        vddb.run_write(conn, _init_auto)
        try:
            pre_analysis = analyze_file_for_encode(
                ffmpeg_bin, ffprobe_bin, src, orig_bytes,
                src_probe["duration"], src_probe["fps"], src_probe,
                enc_cfg, work_dir,
                progress_cb=lambda pct, msg: _update_status("analyzing", pct, None, None, None, msg),
                cancel_event=stop_event,
                job_audio_plan=job_audio_plan,
            )
        except Exception as e:
            if stop_event.is_set():
                _fail_job("canceled", "canceled during pre-analysis")
                return "canceled"
            _fail_job("failed", f"pre-analysis error: {e}")
            return "failed"
        if stop_event.is_set() or pre_analysis.get("canceled"):
            _fail_job("canceled", "canceled during pre-analysis")
            return "canceled"
        winner = pre_analysis.get("winner")
        if not winner:
            trials = pre_analysis.get("trials") or []
            best_t = None
            scored = [t for t in trials if t.get("vmaf_mean") is not None and t.get("predicted_save_pct") is not None]
            if scored:
                best_t = max(scored, key=lambda t: (1 if t.get("vmaf_ok") else 0, t.get("predicted_save_pct") or -999.0))
            best_str = (
                f"best: {best_t['quality_label']} ({best_t['vmaf_mean']:.1f} VMAF, {best_t['predicted_save_pct']:.1f}% save)"
                if best_t else "no candidate succeeded"
            )
            msg = f"Skipped — already optimal: no preset met VMAF ≥{enc_cfg['vmaf_min_mean']:g} & ≥{enc_cfg['min_save_pct']:g}% savings ({best_str})"
            now = time.time()
            conn.execute(
                """
                UPDATE jobs
                   SET state = 'skipped_optimal', stage = 'skipped_optimal',
                       finished_at = ?, progress_pct = 100.0,
                       error = ?, failure_reason = ?,
                       checks_json = ?
                 WHERE id = ?
                """,
                (now, msg, msg, json.dumps({"algo_version": algo_version, "pre_analysis": pre_analysis}), job_id),
            )
            try:
                st_m = os.stat(src).st_mtime
            except OSError:
                st_m = now
            vddb.record_stamp(
                conn, src, orig_bytes, st_m,
                algo_version=algo_version,
                verdict="optimal",
                chosen_preset=best_t["preset"] if best_t else None,
                chosen_quality=best_t["quality_label"] if best_t else None,
                predicted_save_pct=best_t["predicted_save_pct"] if best_t else None,
                predicted_vmaf=best_t["vmaf_mean"] if best_t else None,
                detail=pre_analysis,
            )
            vddb.add_event(conn, "encode_skipped_optimal", src, msg[:400])
            conn.commit()
            shutil.rmtree(work_dir, ignore_errors=True)
            return "skipped_optimal"
        eff_preset = winner["preset"]
        quality_override = winner.get("quality_override")
        preset_speed_override = winner.get("preset_speed_override")

    audio_plan = plan_audio_sub_args(src_probe, enc_cfg, aac_encoder=detect_aac_encoder(ffmpeg_bin))
    cmd = build_ffmpeg_cmd(
        ffmpeg_bin, src, dst, eff_preset, enc_cfg, tune, src_probe,
        quality_override=quality_override,
        preset_speed_override=preset_speed_override,
        algo_version=algo_version,
        audio_plan=audio_plan,
    )
    cmd_str = shlex.join(cmd)

    active_sem: threading.Semaphore | None = None
    wait_stage = None
    wait_msg = None
    if vdplat.is_hw_preset(eff_preset) and hw_sem is not None:
        active_sem = hw_sem
        wait_stage = "waiting_hw"
        wait_msg = "Waiting for hardware encoder…"
    elif not vdplat.is_hw_preset(eff_preset) and eff_preset.startswith(("x265", "x264")) and cpu_sem is not None:
        active_sem = cpu_sem
        wait_stage = "waiting_cpu"
        wait_msg = "Waiting for CPU encode slot…"

    conn.execute(
        """
        UPDATE jobs
           SET state = 'running', stage = ?, started_at = COALESCE(started_at, ?),
               attempts = COALESCE(attempts, 0) + ?,
               encoder = ?, preset = ?, tune = ?,
               cmd = ?, command = ?, staged_path = ?,
               bytes_before = ?, orig_bytes = ?,
               progress_pct = 0.0, note = ?, error = NULL, failure_reason = NULL
         WHERE id = ?
        """,
        (
            wait_stage if active_sem is not None else "encoding",
            started_at,
            0 if preset == "auto" else 1,
            eff_preset, eff_preset, tune, cmd_str, cmd_str, dst, orig_bytes, orig_bytes,
            wait_msg if active_sem is not None else f"Encoding with {eff_preset}",
            job_id,
        ),
    )
    conn.commit()

    sem_acquired = False
    if active_sem is not None:
        sem_acquired = active_sem.acquire(blocking=False)
        if not sem_acquired:
            _update_status(wait_stage, 0.0, None, None, None, wait_msg)
            while not sem_acquired:
                if stop_event.is_set():
                    _fail_job("canceled", f"canceled while {wait_msg.lower()}")
                    return "canceled"
                sem_acquired = active_sem.acquire(timeout=0.5)

    try:
        enc_msg = f"Encoding with {eff_preset}" + (f" (q={quality_override})" if quality_override is not None else "")
        _update_status("encoding", 0.0, None, None, None, enc_msg)
        rc, err_tail = run_ffmpeg_encode(
            cmd,
            duration=src_probe["duration"],
            stall_timeout_sec=int(enc_cfg.get("stall_timeout_sec", 600)),
            on_progress=lambda p: _update_status(
                "encoding", p["progress_pct"], p["fps"], p["speed"], p["eta_sec"],
                enc_msg,
            ),
            stop_event=stop_event,
        )
    finally:
        if sem_acquired and active_sem is not None:
            active_sem.release()
    if stop_event.is_set() or rc == -15:
        _fail_job("canceled", "canceled by stop signal")
        return "canceled"
    if rc != 0 or not os.path.exists(dst):
        _fail_job("failed", f"ffmpeg failed (rc={rc}): {err_tail[-300:]}")
        return "failed"

    new_bytes = os.path.getsize(dst)
    save_bytes = orig_bytes - new_bytes
    save_pct = (save_bytes / orig_bytes * 100.0) if orig_bytes > 0 else 0.0

    conn.execute(
        """
        UPDATE jobs
           SET bytes_after = ?, new_bytes = ?, save_bytes = ?, save_pct = ?,
               progress_pct = 100.0
         WHERE id = ?
        """,
        (new_bytes, new_bytes, save_bytes, round(save_pct, 2), job_id),
    )
    conn.commit()

    _update_status("checking", 100.0, None, None, None, "Running structural & frame checks")
    try:
        dst_probe = probe_media(ffprobe_bin, dst)
    except Exception as e:
        _fail_job("failed_check", f"output ffprobe error: {e}")
        return "failed_check"

    src_fc, src_fc_src = probe_frame_count(ffprobe_bin, src, src_probe)
    dst_fc, dst_fc_src = probe_frame_count(ffprobe_bin, dst, dst_probe)
    src_probe["frame_count"] = src_fc
    src_probe["frame_count_source"] = src_fc_src
    dst_probe["frame_count"] = dst_fc
    dst_probe["frame_count_source"] = dst_fc_src

    _struct_ok, checks, failures = run_structural_checks(
        src_probe, dst_probe, orig_bytes, new_bytes, float(enc_cfg.get("min_save_pct", 15.0)),
        audio_plan=audio_plan,
    )

    _update_status("checking_decode", 100.0, None, None, None, "Running full decode check")
    dec_res = run_decode_check(ffmpeg_bin, dst, dst_probe["duration"], stop_event)
    checks["decode"] = dec_res
    checks["algo_version"] = algo_version
    if pre_analysis is not None:
        checks["pre_analysis"] = pre_analysis
    if not dec_res["ok"]:
        failures.append("decode errors: " + "; ".join(dec_res.get("errors", []))[:200])

    if stop_event.is_set():
        _fail_job("canceled", "canceled during checks")
        return "canceled"

    vmaf_res = None
    if checks["resolution"]["ok"] and checks["duration"]["ok"]:
        try:
            vmaf_res = run_vmaf_check(
                ffmpeg_bin, src, dst, src_probe["duration"], src_probe["fps"],
                enc_cfg, work_dir,
                on_sample=lambda i, n: _update_status(
                    "checking_vmaf", round((i - 1) / max(1, n) * 100.0, 1), None, None, None,
                    f"Measuring VMAF sample {i}/{n}",
                ),
                stop_event=stop_event,
            )
            checks["vmaf"] = {
                "ok": vmaf_res["ok"],
                "mean": vmaf_res["mean"],
                "p5": vmaf_res["p5"],
                "min": vmaf_res["min"],
                "worst_ts": vmaf_res["worst_ts"],
                "min_mean": vmaf_res["min_mean"],
                "min_p5": vmaf_res["min_p5"],
                "frames": vmaf_res["frames"],
                "sync_offset_sec": vmaf_res.get("sync_offset_sec"),
                "base_offset_sec": vmaf_res.get("base_offset_sec"),
            }
            band, band_reason = classify_vmaf_band(vmaf_res.get("mean"), vmaf_res.get("p5"), enc_cfg)
            checks["vmaf"]["band"] = band
            checks["vmaf"]["band_reason"] = band_reason
            if band == "fail":
                failures.append(band_reason)
        except Exception as e:
            if stop_event.is_set():
                _fail_job("canceled", "canceled during VMAF")
                return "canceled"
            checks["vmaf"] = {"ok": False, "error": str(e)}
            failures.append(f"VMAF error: {e}")

    if failures:
        # A full encode that passes every structural/decode check and the VMAF fail
        # floor, and only misses the minimum-savings bar, is not a failure: the
        # algorithm decided it is not worth replacing. Treat it like Stage 2 optimal.
        savings_chk = checks.get("savings") or {}
        vmaf_chk = checks.get("vmaf")
        only_low_savings = (
            not savings_chk.get("ok", True)
            and all(f.startswith("savings too low") for f in failures)
            and isinstance(vmaf_chk, dict)
            and not vmaf_chk.get("error")
            and vmaf_chk.get("band") != "fail"
        )
        if only_low_savings:
            min_save = float(savings_chk.get("min_save_pct", enc_cfg.get("min_save_pct", 15.0)))
            if save_pct < 0:
                msg = f"Skipped: output not smaller ({save_pct:.1f}% saved, < {min_save:.1f}% min)"
            else:
                msg = f"Skipped: saved {save_pct:.1f}% (< {min_save:.1f}% min)"
            try:
                if os.path.exists(dst):
                    os.unlink(dst)
            except OSError:
                pass
            now = time.time()
            try:
                st_m = os.stat(src).st_mtime
            except OSError:
                st_m = now

            def _do_skip():
                conn.execute(
                    """
                    UPDATE jobs
                       SET state = 'skipped_optimal', stage = 'skipped_optimal',
                           finished_at = ?, progress_pct = 100.0,
                           error = ?, failure_reason = ?, note = ?,
                           checks_json = ?,
                           vmaf_mean = COALESCE(?, vmaf_mean),
                           vmaf_p5 = COALESCE(?, vmaf_p5),
                           vmaf_min = COALESCE(?, vmaf_min)
                     WHERE id = ?
                    """,
                    (
                        now, msg, msg, msg, json.dumps(checks),
                        vmaf_res.get("mean") if vmaf_res else None,
                        vmaf_res.get("p5") if vmaf_res else None,
                        vmaf_res.get("min") if vmaf_res else None,
                        job_id,
                    ),
                )
                vddb.record_stamp(
                    conn, src, orig_bytes, st_m,
                    algo_version=algo_version,
                    verdict="optimal",
                    chosen_preset=job.get("preset"),
                    predicted_save_pct=round(save_pct, 2),
                    predicted_vmaf=(vmaf_res or {}).get("mean"),
                    detail={
                        "source": "full_encode_min_savings",
                        "reason": msg,
                        "job_id": job_id,
                        "save_pct": round(save_pct, 2),
                        "min_save_pct": min_save,
                        "orig_bytes": orig_bytes,
                        "new_bytes": new_bytes,
                    },
                )
                vddb.add_event(conn, "encode_skipped_min_savings", src, msg[:400])

            vddb.run_write(conn, _do_skip)
            shutil.rmtree(work_dir, ignore_errors=True)
            return "skipped_optimal"
        _fail_job("failed_check", "; ".join(failures), checks=checks, vmaf_res=vmaf_res)
        return "failed_check"

    # Extract 4 Before/After comparison PNG pairs (worst, p25, p50, p75)
    try:
        _update_status("extracting_frames", 100.0, None, None, None, "Extracting comparison frames")
        frame_slots = extract_comparison_frames(
            ffmpeg_bin, src, dst, src_probe["duration"],
            vmaf_res["worst_ts"] if vmaf_res else None,
            work_dir,
            sync_offset_sec=(vmaf_res or {}).get("sync_offset_sec"),
        )
        checks["frame_slots"] = frame_slots
    except Exception:
        pass

    now = time.time()
    conn.execute(
        """
        UPDATE jobs
           SET checks_json = ?,
               vmaf_mean = ?, vmaf_p5 = ?, vmaf_min = ?, worst_ts = ?,
               worst_before_png = ?, worst_after_png = ?,
               out_probe = ?,
               finished_at = ?
         WHERE id = ?
        """,
        (
            json.dumps(checks),
            vmaf_res["mean"] if vmaf_res else None,
            vmaf_res["p5"] if vmaf_res else None,
            vmaf_res["min"] if vmaf_res else None,
            vmaf_res["worst_ts"] if vmaf_res else None,
            vmaf_res["worst_before_png"] if vmaf_res else None,
            vmaf_res["worst_after_png"] if vmaf_res else None,
            json.dumps(dst_probe),
            now,
            job_id,
        ),
    )

    def _mark_awaiting_review(note: str | None, event_kind: str = "encode_awaiting_review"):
        conn.execute(
            "UPDATE jobs SET state = 'awaiting_review', stage = 'awaiting_review', progress_pct = 100.0, note = ? WHERE id = ?",
            (note, job_id),
        )
        vddb.add_event(
            conn, event_kind, src,
            json.dumps({"job_id": job_id, "save_pct": round(save_pct, 1),
                        "vmaf_mean": vmaf_res["mean"] if vmaf_res else None,
                        "vmaf_p5": vmaf_res["p5"] if vmaf_res else None,
                        "note": note}),
        )
        conn.commit()

    band = None
    band_reason = ""
    if vmaf_res is not None and vmaf_res.get("mean") is not None and vmaf_res.get("p5") is not None:
        band, band_reason = classify_vmaf_band(vmaf_res.get("mean"), vmaf_res.get("p5"), enc_cfg)

    if band == "auto_approve":
        src_dir = Path(src).parent
        dir_ok, perm_info = check_dir_writable(src_dir)
        originals_dir = src_dir / ".vd-originals"
        if dir_ok and originals_dir.exists():
            bak_ok, bak_info = check_dir_writable(originals_dir)
            if not bak_ok:
                dir_ok = False
                perm_info = f".vd-originals: {bak_info}"
        if not dir_ok:
            note = "Auto-approve skipped (folder read-only over NFS) — awaiting manual swap"
            _mark_awaiting_review(note, "encode_auto_approve_skipped")
            return "awaiting_review"
        _update_status("swapping", 100.0, None, None, None, band_reason or "Auto-approved — swapping onto NAS")
        try:
            swap_job(conn, job_id, allow_internal_states=True, staging_dir=enc_cfg["staging_dir"])
        except (PermissionError, OSError) as e:
            try:
                conn.rollback()
            except Exception:
                pass
            row_now = conn.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row_now and row_now["state"] == "completed":
                return "completed"
            if isinstance(e, PermissionError):
                note = "Auto-approve skipped (folder read-only over NFS) — awaiting manual swap"
            else:
                note = f"Auto-approve skipped ({e}) — awaiting manual swap"
            _mark_awaiting_review(note, "encode_auto_approve_skipped")
            return "awaiting_review"
        note = band_reason or "Auto-approved"
        conn.execute("UPDATE jobs SET note = ? WHERE id = ?", (note, job_id))
        vddb.add_event(
            conn, "encode_auto_approved", src,
            json.dumps({"job_id": job_id, "note": note,
                        "vmaf_mean": vmaf_res["mean"] if vmaf_res else None,
                        "vmaf_p5": vmaf_res["p5"] if vmaf_res else None}),
        )
        conn.commit()
        return "completed"

    note = band_reason or None
    _mark_awaiting_review(note)
    return "awaiting_review"


def next_queued_job_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute(
        "SELECT id FROM jobs WHERE state = 'queued' ORDER BY COALESCE(priority, 0) DESC, id ASC LIMIT 1"
    ).fetchone()
    return int(row["id"]) if row else None


# ---------------------------------------------------------------------------
# History delete / purge, .vd-originals cleanup, swap re-probe
# ---------------------------------------------------------------------------

ACTIVE_JOB_STATES = ("running", "encoding", "validating")
FAILED_HISTORY_STATES = ("failed", "failed_check", "rejected", "canceled", "skipped_optimal")
COMPLETED_HISTORY_STATES = ("completed", "done")
ORIGINALS_DIRNAME = ".vd-originals"


def _staging_root(cfg: dict) -> Path:
    enc_cfg = vdcfg.encode_config(cfg)
    root = Path(enc_cfg["staging_dir"]).resolve()
    if str(root).startswith(("/mnt", "/System/Volumes/Data/mnt", "/Volumes")):
        raise RuntimeError(f"refusing to clean staging_dir pointing at mounted volume: {root}")
    return root


def _remove_staging_dir(staging_root: Path, job_id: int) -> str | None:
    """Remove <staging_root>/<job_id>/ only. Never touches NAS media or .vd-originals/."""
    d = staging_root / str(int(job_id))
    try:
        if d.resolve().parent != staging_root:
            return None
    except OSError:
        return None
    if d.is_dir() and not d.is_symlink():
        shutil.rmtree(d, ignore_errors=True)
        return str(d)
    return None


def delete_history_job(conn: sqlite3.Connection, cfg: dict, job_id: int) -> dict:
    """Delete one job row from history and its local staging dir.

    Refuses jobs that are actively running/encoding/validating.
    Never touches NAS media files or .vd-originals/ backups.
    """
    row = conn.execute("SELECT id, state, path, orig_backup_path FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise ValueError(f"job {job_id} not found")
    if row["state"] in ACTIVE_JOB_STATES:
        raise RuntimeError(f"job {job_id} is {row['state']}; stop the worker before deleting it")
    staging_root = _staging_root(cfg)
    removed = _remove_staging_dir(staging_root, job_id)
    conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    kept_backup = bool(row["orig_backup_path"])
    vddb.add_event(conn, "history_job_deleted", row["path"], json.dumps({
        "job_id": job_id, "state": row["state"], "staging_removed": removed,
    }))
    conn.commit()
    msg = f"Deleted job #{job_id} from history"
    if kept_backup:
        msg += " (.vd-originals backup on the NAS was kept)"
    return {"ok": True, "job_id": job_id, "state": row["state"], "staging_removed": removed, "message": msg}


def purge_history_jobs(conn: sqlite3.Connection, cfg: dict, scope: str) -> dict:
    """Purge history rows by scope: 'failed' or 'completed'. Staging dirs only; backups kept."""
    if scope == "failed":
        states = FAILED_HISTORY_STATES
    elif scope == "completed":
        states = COMPLETED_HISTORY_STATES
    else:
        raise ValueError("scope must be 'failed' or 'completed'")
    qmarks = ",".join("?" for _ in states)
    rows = conn.execute(
        f"SELECT id, state, orig_backup_path FROM jobs WHERE state IN ({qmarks})", states
    ).fetchall()
    staging_root = _staging_root(cfg)
    ids = [int(r["id"]) for r in rows]
    removed_dirs = []
    for jid in ids:
        d = _remove_staging_dir(staging_root, jid)
        if d:
            removed_dirs.append(d)
    backups_kept = 0
    for r in rows:
        bp = r["orig_backup_path"]
        if bp and os.path.exists(bp):
            backups_kept += 1
    if ids:
        iq = ",".join("?" for _ in ids)
        conn.execute(f"DELETE FROM jobs WHERE id IN ({iq})", ids)
    vddb.add_event(conn, "history_purged", "", json.dumps({
        "scope": scope, "jobs_removed": len(ids), "staging_removed": len(removed_dirs),
        "original_backups_kept": backups_kept,
    }))
    conn.commit()
    msg = f"Purged {len(ids)} {scope} job(s) from history"
    if scope == "completed":
        msg += f"; {backups_kept} .vd-originals backup(s) on the NAS were kept"
    return {
        "ok": True, "scope": scope, "jobs_removed": len(ids), "job_ids": ids,
        "staging_removed": removed_dirs, "original_backups_kept": backups_kept, "message": msg,
    }


def is_original_backup_path(path: str | Path | None) -> bool:
    """True only if the file lives inside a directory named .vd-originals."""
    if not path:
        return False
    p = Path(str(path))
    if not p.is_absolute():
        return False
    if p.parent.name != ORIGINALS_DIRNAME:
        return False
    # Resolve symlinks in the parent so a symlinked .vd-originals cannot escape,
    # and make sure the resolved parent is still a .vd-originals directory.
    try:
        real_parent = p.parent.resolve()
    except OSError:
        return False
    if real_parent.name != ORIGINALS_DIRNAME:
        return False
    if p.is_symlink():
        return False
    return True


def _ensure_originals_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS originals_backups (
          backup_path  TEXT PRIMARY KEY,
          job_id       INTEGER,
          source_path  TEXT,
          recorded_at  REAL,
          removed_at   REAL,
          removed_reason TEXT
        )
        """
    )


def _record_original_backup(conn: sqlite3.Connection, backup_path: str, job_id: int | None, source_path: str) -> None:
    _ensure_originals_table(conn)
    conn.execute(
        """
        INSERT INTO originals_backups (backup_path, job_id, source_path, recorded_at, removed_at, removed_reason)
        VALUES (?, ?, ?, ?, NULL, NULL)
        ON CONFLICT(backup_path) DO UPDATE SET
          job_id=excluded.job_id, source_path=excluded.source_path,
          recorded_at=excluded.recorded_at, removed_at=NULL, removed_reason=NULL
        """,
        (str(backup_path), job_id, str(source_path), time.time()),
    )


def _mark_original_backup_removed(conn: sqlite3.Connection, backup_path: str, reason: str) -> None:
    _ensure_originals_table(conn)
    conn.execute(
        "UPDATE originals_backups SET removed_at = ?, removed_reason = ? WHERE backup_path = ?",
        (time.time(), reason, str(backup_path)),
    )


def _sync_originals_registry(conn: sqlite3.Connection) -> None:
    """Rebuild originals_backups from encode events + jobs rows, in time order.

    Needed because history resets/purges can delete job rows while the
    .vd-originals backup is still on the NAS. Replaying events in order means a
    revert, a later re-swap, or a deletion is reflected correctly.
    """
    _ensure_originals_table(conn)
    timeline: list[tuple[float, int, str, str | None, int | None, str | None]] = []
    seq = 0
    for ev in conn.execute(
        "SELECT id, ts, kind, path, detail FROM events "
        "WHERE kind IN ('encode_swapped', 'encode_reverted', 'encode_original_deleted') ORDER BY id"
    ).fetchall():
        try:
            d = json.loads(ev["detail"] or "{}")
        except ValueError:
            d = {}
        seq += 1
        timeline.append((float(ev["ts"] or 0), seq, ev["kind"], ev["path"], d.get("job_id"), d.get("backup")))
    for jr in conn.execute(
        "SELECT id, path, state, orig_backup_path, swapped_at FROM jobs WHERE orig_backup_path IS NOT NULL"
    ).fetchall():
        seq += 1
        kind = "job_reverted" if jr["state"] == "reverted" else "job_backup"
        timeline.append((float(jr["swapped_at"] or 0), seq, kind, jr["path"], jr["id"], jr["orig_backup_path"]))
    timeline.sort(key=lambda t: (t[0], t[1]))

    state: dict[str, dict] = {}
    for ts, _seq, kind, src, jid, bp in timeline:
        if kind == "encode_swapped":
            if bp and is_original_backup_path(bp):
                state[bp] = {"job_id": jid, "source_path": src, "recorded_at": ts, "removed_at": None, "reason": None}
        elif kind == "job_backup":
            if bp and is_original_backup_path(bp) and bp not in state:
                state[bp] = {"job_id": jid, "source_path": src, "recorded_at": ts, "removed_at": None, "reason": None}
            elif bp in state and state[bp]["removed_at"] is None and jid is not None:
                state[bp]["job_id"] = jid
        elif kind in ("encode_reverted", "job_reverted"):
            for k, v in state.items():
                if v["removed_at"] is None and (v["source_path"] == src or (bp and k == bp)):
                    if (v["recorded_at"] or 0) <= ts or kind == "job_reverted":
                        v["removed_at"] = ts
                        v["reason"] = "reverted"
        elif kind == "encode_original_deleted":
            if bp and bp in state and state[bp]["removed_at"] is None:
                state[bp]["removed_at"] = ts
                state[bp]["reason"] = "deleted"

    for bp, v in state.items():
        conn.execute(
            """
            INSERT INTO originals_backups (backup_path, job_id, source_path, recorded_at, removed_at, removed_reason)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(backup_path) DO UPDATE SET
              job_id=excluded.job_id, source_path=excluded.source_path,
              recorded_at=excluded.recorded_at, removed_at=excluded.removed_at,
              removed_reason=excluded.removed_reason
            """,
            (bp, v["job_id"], v["source_path"], v["recorded_at"], v["removed_at"], v["reason"]),
        )


def list_reclaimable_originals(conn: sqlite3.Connection) -> list[dict]:
    """Backups still on disk inside .vd-originals that can be deleted to reclaim space."""
    _sync_originals_registry(conn)
    out = []
    for r in conn.execute(
        "SELECT backup_path, job_id, source_path, recorded_at FROM originals_backups WHERE removed_at IS NULL ORDER BY recorded_at"
    ).fetchall():
        bp = r["backup_path"]
        if not is_original_backup_path(bp):
            continue
        p = Path(bp)
        if not p.is_file():
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        job_exists = False
        if r["job_id"] is not None:
            job_exists = conn.execute("SELECT 1 FROM jobs WHERE id = ?", (r["job_id"],)).fetchone() is not None
        out.append({
            "backup_path": bp,
            "job_id": r["job_id"],
            "job_exists": job_exists,
            "source_path": r["source_path"],
            "bytes": size,
        })
    return out


def reclaimable_originals_summary(conn: sqlite3.Connection) -> dict:
    items = list_reclaimable_originals(conn)
    return {
        "reclaimable_originals_count": len(items),
        "reclaimable_originals_bytes": sum(i["bytes"] for i in items),
        "reclaimable_originals": items,
    }


def _unlink_original_backup(backup_path: str) -> int:
    """Delete one backup file (guarded) and remove its .vd-originals dir if empty."""
    if not is_original_backup_path(backup_path):
        raise RuntimeError(f"refusing to delete path outside a .vd-originals directory: {backup_path}")
    p = Path(backup_path)
    size = p.stat().st_size
    p.unlink()
    try:
        p.parent.rmdir()
    except OSError:
        pass
    return size


def delete_job_original(conn: sqlite3.Connection, job_id: int) -> dict:
    """Permanently delete the .vd-originals backup of a completed (swapped) job."""
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        raise ValueError(f"job {job_id} not found")
    job = dict(row)
    if job["state"] not in COMPLETED_HISTORY_STATES:
        raise ValueError(f"job {job_id} is in state '{job['state']}', only completed jobs have a deletable original")
    bp = job.get("orig_backup_path")
    if not bp:
        raise FileNotFoundError(f"job {job_id} has no recorded .vd-originals backup (already deleted or undone?)")
    if not is_original_backup_path(bp):
        raise RuntimeError(f"refusing to delete path outside a .vd-originals directory: {bp}")
    if not Path(bp).is_file():
        conn.execute("UPDATE jobs SET orig_backup_path = NULL WHERE id = ?", (job_id,))
        _mark_original_backup_removed(conn, bp, "missing")
        conn.commit()
        raise FileNotFoundError(f"backup file missing: {bp}")
    freed = _unlink_original_backup(bp)
    conn.execute("UPDATE jobs SET orig_backup_path = NULL WHERE id = ?", (job_id,))
    _sync_originals_registry(conn)
    _mark_original_backup_removed(conn, bp, "deleted")
    vddb.add_event(conn, "encode_original_deleted", job["path"], json.dumps({
        "job_id": job_id, "backup": bp, "freed_bytes": freed,
    }))
    conn.commit()
    return {
        "ok": True, "job_id": job_id, "backup_path": bp, "freed_bytes": freed,
        "message": f"Deleted original backup for job #{job_id} ({freed / 2**30:.2f} GiB freed). Undo is no longer possible.",
    }


def purge_all_originals(conn: sqlite3.Connection, dry_run: bool = False) -> dict:
    """Delete every reclaimable .vd-originals backup (completed swaps), or preview if dry_run."""
    items = list_reclaimable_originals(conn)
    total = sum(i["bytes"] for i in items)
    result = {
        "ok": True, "dry_run": dry_run, "count": len(items), "bytes": total,
        "gib": round(total / 2**30, 3), "items": items, "deleted": [], "errors": [],
    }
    if dry_run:
        conn.commit()
        result["message"] = f"{len(items)} .vd-originals backup(s), {total / 2**30:.2f} GiB reclaimable"
        return result
    freed = 0
    for it in items:
        bp = it["backup_path"]
        try:
            n = _unlink_original_backup(bp)
        except Exception as e:
            result["errors"].append(f"{bp}: {e}")
            continue
        freed += n
        result["deleted"].append(bp)
        _mark_original_backup_removed(conn, bp, "purged")
        if it["job_id"] is not None:
            conn.execute(
                "UPDATE jobs SET orig_backup_path = NULL WHERE id = ? AND orig_backup_path = ?",
                (it["job_id"], bp),
            )
        conn.execute(
            "UPDATE jobs SET orig_backup_path = NULL WHERE orig_backup_path = ?", (bp,)
        )
        vddb.add_event(conn, "encode_original_deleted", it["source_path"] or "", json.dumps({
            "job_id": it["job_id"], "backup": bp, "freed_bytes": n, "bulk": True,
        }))
    conn.commit()
    result["freed_bytes"] = freed
    result["count_deleted"] = len(result["deleted"])
    result["message"] = f"Deleted {len(result['deleted'])} .vd-originals backup(s), {freed / 2**30:.2f} GiB freed"
    return result


_LAST_FFPROBE: list[str | None] = [None]


def _refresh_files_row_after_swap(
    conn: sqlite3.Connection, orig_path: Path, target_path: Path, staged_size: int, now: float,
) -> dict:
    """Re-probe the swapped-in file with the same probe vd-scan uses and update files."""
    try:
        cfg_probe = os.environ.get("VD_FFPROBE") or _LAST_FFPROBE[0]
        ffprobe_bin = vdplat.find_tool("ffprobe", cfg_probe)
        from vd.core import probe_file
        probe = probe_file(ffprobe_bin, str(target_path), timeout=60)
        new_mtime = target_path.stat().st_mtime
        root_row = conn.execute("SELECT root FROM files WHERE path = ?", (str(orig_path),)).fetchone()
        root = root_row["root"] if root_row else str(target_path.parent)
        if target_path != orig_path:
            conn.execute("UPDATE files SET deleted_at = ? WHERE path = ?", (now, str(orig_path)))
            conn.execute(
                "UPDATE decisions SET decision = 'deleted', reason = 'replaced by mkv encode', estimate_bytes = NULL, decided_at = ? WHERE path = ?",
                (now, str(orig_path)),
            )
        vddb.upsert_file(conn, probe, root, new_mtime)
        if target_path != orig_path:
            conn.execute(
                """
                INSERT INTO decisions (path, decision, reason, estimate_bytes, decided_at)
                VALUES (?, 'within', 'encoded by vd-encode', NULL, ?)
                ON CONFLICT(path) DO UPDATE SET
                    decision='within', reason='encoded by vd-encode',
                    estimate_bytes=NULL, decided_at=excluded.decided_at
                """,
                (str(target_path), now),
            )
        else:
            conn.execute(
                """
                INSERT INTO decisions (path, decision, reason, estimate_bytes, decided_at)
                VALUES (?, 'within', 'encoded by vd-encode', NULL, ?)
                ON CONFLICT(path) DO UPDATE SET
                    decision='within', reason='encoded by vd-encode',
                    estimate_bytes=NULL, decided_at=excluded.decided_at
                """,
                (str(orig_path), now),
            )
        return {"probed": True, "video_codec": probe.video_codec, "video_bitrate": probe.video_bitrate}
    except Exception as e:  # graceful fallback: size + mtime only
        try:
            new_mtime = target_path.stat().st_mtime
        except OSError:
            new_mtime = now
        if target_path == orig_path:
            conn.execute(
                "UPDATE files SET size_bytes = ?, mtime = ?, deleted_at = NULL WHERE path = ?",
                (staged_size, new_mtime, str(orig_path)),
            )
            conn.execute(
                """
                INSERT INTO decisions (path, decision, reason, estimate_bytes, decided_at)
                VALUES (?, 'within', 'encoded by vd-encode', NULL, ?)
                ON CONFLICT(path) DO UPDATE SET
                    decision='within', reason='encoded by vd-encode',
                    estimate_bytes=NULL, decided_at=excluded.decided_at
                """,
                (str(orig_path), now),
            )
        else:
            conn.execute("UPDATE files SET deleted_at = ? WHERE path = ?", (now, str(orig_path)))
            conn.execute(
                "UPDATE decisions SET decision = 'deleted', reason = 'replaced by mkv encode', estimate_bytes = NULL, decided_at = ? WHERE path = ?",
                (now, str(orig_path)),
            )
        return {"probed": False, "probe_error": f"{type(e).__name__}: {e}"[:300]}

