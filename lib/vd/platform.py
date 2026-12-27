"""Host platform helpers: tool discovery and cached ffmpeg capability probing."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / "tools"

HW_PRESET_PREFIXES = ("vt_", "nvenc_", "vaapi_", "qsv_")

# preset -> capability key that must be true for the preset to run here
PRESET_CAPABILITIES = {
    "vt_h265_10bit": "has_vt_hevc",
    "vt_h264": "has_vt_h264",
    "nvenc_h265_10bit": "has_nvenc_hevc",
    "nvenc_h264": "has_nvenc_h264",
    "x265_10bit": "has_x265",
    "x264": "has_x264",
}

_CAPS_CACHE: dict[str, dict] = {}
_PROBE_FAILED: set[str] = set()
_CAPS_LOCK = threading.Lock()


def os_name() -> str:
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("win"):
        return "windows"
    return "linux"


def _is_exe(path: str | os.PathLike) -> bool:
    try:
        return os.path.isfile(path) and os.access(path, os.X_OK)
    except (OSError, ValueError):
        return False


def find_tool(name: str, configured: str | os.PathLike | None = None) -> str:
    """Locate an external tool (ffmpeg, ffprobe, ...).

    Order: configured path if executable, <repo>/tools/<name>, PATH lookup,
    /opt/homebrew/bin/<name>, and finally the bare name.
    """
    if configured:
        cfg_path = os.path.expanduser(str(configured).strip())
        if cfg_path and _is_exe(cfg_path):
            return cfg_path
    exe = name + ".exe" if os_name() == "windows" and not name.endswith(".exe") else name
    local = TOOLS_DIR / exe
    if _is_exe(local):
        return str(local)
    found = shutil.which(name)
    if found:
        return found
    brew = f"/opt/homebrew/bin/{name}"
    if _is_exe(brew):
        return brew
    return name


def tool_from_config(cfg: dict, name: str) -> str:
    """find_tool() using the [paths] entry of a loaded config."""
    paths = cfg.get("paths", {}) or {}
    return find_tool(name, paths.get(name))


def is_hw_preset(preset: str | None) -> bool:
    return str(preset or "").startswith(HW_PRESET_PREFIXES)


def _run(cmd: list[str], timeout: float = 10) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _listing(ffmpeg_bin: str, flag: str) -> set[str] | None:
    r = _run([ffmpeg_bin, "-hide_banner", flag])
    if r is None or r.returncode != 0:
        return None
    names = set()
    for line in (r.stdout or "").splitlines():
        m = re.match(r"\s*\S+\s+(\S+)\s", line)
        if m:
            names.add(m.group(1))
    return names


def _nvidia_present() -> bool:
    if os.path.exists("/dev/nvidia0"):
        return True
    smi = shutil.which("nvidia-smi")
    if not smi:
        return False
    r = _run([smi, "-L"], timeout=5)
    return bool(r is not None and r.returncode == 0 and "GPU" in (r.stdout or ""))


def _encoder_works(ffmpeg_bin: str, encoder: str, pix_fmt: str) -> bool:
    """Encode a single synthetic frame to confirm the encoder actually opens."""
    r = _run([ffmpeg_bin, "-hide_banner", "-v", "error", "-nostdin",
              "-f", "lavfi", "-i", "color=c=black:s=256x256:r=25",
              "-frames:v", "1", "-c:v", encoder, "-pix_fmt", pix_fmt,
              "-f", "null", "-"], timeout=20)
    return bool(r is not None and r.returncode == 0)


def detect_capabilities(ffmpeg_bin: str | None = None) -> dict:
    """Return cached encoder/filter capabilities for one ffmpeg binary."""
    key = str(ffmpeg_bin or find_tool("ffmpeg"))
    with _CAPS_LOCK:
        cached = _CAPS_CACHE.get(key)
        if cached is not None:
            return dict(cached)
        encs = _listing(key, "-encoders")
        filters = _listing(key, "-filters") if encs is not None else None
        if encs is None:
            _PROBE_FAILED.add(key)
        e = encs or set()
        f = filters or set()
        nv_hevc = nv_h264 = False
        if ("hevc_nvenc" in e or "h264_nvenc" in e) and _nvidia_present():
            # Listed NVENC encoders still fail with an incompatible driver.
            nv_hevc = "hevc_nvenc" in e and _encoder_works(key, "hevc_nvenc", "p010le")
            nv_h264 = "h264_nvenc" in e and _encoder_works(key, "h264_nvenc", "yuv420p")
        caps = {
            "os": os_name(),
            "has_vt_hevc": "hevc_videotoolbox" in e,
            "has_vt_h264": "h264_videotoolbox" in e,
            "has_nvenc_hevc": nv_hevc,
            "has_nvenc_h264": nv_h264,
            "has_vaapi_hevc": "hevc_vaapi" in e,
            "has_qsv_hevc": "hevc_qsv" in e,
            "has_x265": "libx265" in e,
            "has_x264": "libx264" in e,
            "has_aac_at": "aac_at" in e,
            "has_libfdk_aac": "libfdk_aac" in e,
            "has_libvmaf": "libvmaf" in f,
        }
        _CAPS_CACHE[key] = caps
        return dict(caps)


def probe_failed(ffmpeg_bin: str) -> bool:
    return str(ffmpeg_bin) in _PROBE_FAILED


def default_preset_for_host(caps: dict) -> str:
    """vt_h265_10bit on macOS with VideoToolbox; otherwise the auto ladder."""
    if caps.get("os") == "darwin" and caps.get("has_vt_hevc"):
        return "vt_h265_10bit"
    return "auto"


def available_presets(caps: dict) -> list[str]:
    """Presets this host can run, in display order."""
    out = ["auto"]
    for preset, cap in PRESET_CAPABILITIES.items():
        if caps.get(cap):
            out.append(preset)
    return out


def host_default_preset(cfg: dict | None = None) -> str:
    """Default preset for this host using the configured ffmpeg."""
    if sys.platform != "darwin":
        return "auto"
    ffmpeg_bin = tool_from_config(cfg or {}, "ffmpeg")
    caps = detect_capabilities(ffmpeg_bin)
    if probe_failed(ffmpeg_bin):
        return "vt_h265_10bit"
    return default_preset_for_host(caps)
