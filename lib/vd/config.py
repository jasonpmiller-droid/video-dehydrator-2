"""Config loading for vd. Single source of truth: config.toml."""
from __future__ import annotations

import tomllib
from pathlib import Path

from vd.platform import find_tool, host_default_preset, is_hw_preset, tool_from_config  # noqa: F401

SUPPORTED_PRESETS = ("auto", "vt_h265_10bit", "vt_h264", "nvenc_h265_10bit", "nvenc_h264", "x265_10bit", "x264")
SUPPORTED_X265_TUNES = ("", "grain", "animation")
SUPPORTED_X264_TUNES = ("", "film", "animation", "grain", "fastdecode")

ENCODE_DEFAULTS = {
    "default_preset": "vt_h265_10bit",
    "algo_version": 1,
    "vt_h265_q": 65,
    "vt_h264_q": 65,
    "nvenc_hevc_cq": 24,
    "nvenc_h264_cq": 22,
    "x265_crf": 19,
    "x265_preset": "slow",
    "x265_tune": "",
    "x264_crf": 22,
    "x264_preset": "medium",
    "x264_tune": "",
    "review_before_swap": True,
    "auto_approve_enabled": True,
    "auto_start_worker": True,
    "vmaf_auto_mean": 96.0,
    "vmaf_auto_p5": 93.0,
    "min_save_pct": 15.0,
    "vmaf_samples": 6,
    "vmaf_sample_sec": 10,
    "vmaf_min_mean": 93.0,
    "vmaf_min_p5": 89.0,
    "staging_dir": str(Path.home() / "vd" / "work"),
    "staging_cap_gb": 500,
    "min_free_gb": 50,
    "stall_timeout_sec": 600,
    "max_workers": 2,
    "max_hw_encodes": 1,
    "max_vt_encodes": 1,  # legacy alias of max_hw_encodes
    "max_cpu_encodes": 1,
    "audio_warn_pct_sd": 25,
    "audio_warn_pct_720": 20,
    "audio_warn_pct_1080": 15,
    "audio_warn_pct_4k": 10,
    "audio_filter_languages": False,
    "sub_filter_languages": False,
    "keep_languages": "eng,spa,und",
    "audio_compress_heavy": False,
    "audio_heavy_kbps": 384,
    "audio_aac_stereo_kbps": 192,
    "audio_aac_surround_kbps": 384,
}


def load_config(path: str | Path) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def parse_picks(picks_str: str) -> dict[str, str]:
    """Parse '2160=recommended;1080=half' into a dict."""
    picks = {}
    if not picks_str:
        return picks
    for part in picks_str.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            picks[k.strip()] = v.strip()
    return picks


def get(cfg: dict, section: str, key: str, default=None):
    return cfg.get(section, {}).get(key, default)


def purge_deleted_days(cfg: dict) -> int:
    """scan.purge_deleted_days: days to keep soft-deleted rows (0 = manual purge only)."""
    try:
        v = int(get(cfg, "scan", "purge_deleted_days", 30) or 0)
    except (TypeError, ValueError):
        return 30
    return max(v, 0)


def encode_config(cfg: dict) -> dict:
    """Return normalized [encode] settings with defaults."""
    raw = cfg.get("encode", {}) or {}
    out = dict(ENCODE_DEFAULTS)
    preset = str(raw.get("default_preset") or "")
    out["default_preset"] = preset if preset in SUPPORTED_PRESETS else host_default_preset(cfg)
    for k in ("algo_version", "vt_h265_q", "vt_h264_q", "x265_crf", "x264_crf", "vmaf_samples", "vmaf_sample_sec",
              "staging_cap_gb", "min_free_gb", "stall_timeout_sec"):
        try:
            out[k] = int(raw.get(k, out[k]))
        except (TypeError, ValueError):
            pass
    try:
        out["min_save_pct"] = float(raw.get("min_save_pct", out["min_save_pct"]))
    except (TypeError, ValueError):
        pass

    def _clamp_float(key, lo, hi):
        try:
            v = float(raw.get(key, out[key]))
        except (TypeError, ValueError):
            v = float(out[key])
        return max(lo, min(hi, v))

    out["vmaf_auto_mean"] = _clamp_float("vmaf_auto_mean", 70.0, 100.0)
    out["vmaf_auto_p5"] = _clamp_float("vmaf_auto_p5", 60.0, 100.0)
    out["vmaf_min_mean"] = _clamp_float("vmaf_min_mean", 50.0, 99.5)
    out["vmaf_min_p5"] = _clamp_float("vmaf_min_p5", 40.0, 99.5)
    out["x265_preset"] = str(raw.get("x265_preset", out["x265_preset"]) or "slow")
    tune = str(raw.get("x265_tune", out["x265_tune"]) or "").strip()
    out["x265_tune"] = tune if tune in SUPPORTED_X265_TUNES else ""
    out["x264_preset"] = str(raw.get("x264_preset", out["x264_preset"]) or "medium")
    tune264 = str(raw.get("x264_tune", out["x264_tune"]) or "").strip()
    out["x264_tune"] = tune264 if tune264 in SUPPORTED_X264_TUNES else ""
    def _as_bool(v, default):
        if isinstance(v, bool):
            return v
        if v is None:
            return default
        return str(v).strip().lower() in ("1", "true", "yes", "on")

    rbs = raw.get("review_before_swap", out["review_before_swap"])
    out["review_before_swap"] = _as_bool(rbs, True)
    if "auto_approve_enabled" in raw:
        out["auto_approve_enabled"] = _as_bool(raw.get("auto_approve_enabled"), True)
    else:
        # Older configs only had review_before_swap: true meant always manual review.
        out["auto_approve_enabled"] = not out["review_before_swap"]
    out["auto_start_worker"] = _as_bool(raw.get("auto_start_worker", out["auto_start_worker"]), True)
    # Auto-approve thresholds must sit at or above the fail floor.
    if out["vmaf_auto_mean"] < out["vmaf_min_mean"]:
        out["vmaf_auto_mean"] = out["vmaf_min_mean"]
    if out["vmaf_auto_p5"] < out["vmaf_min_p5"]:
        out["vmaf_auto_p5"] = out["vmaf_min_p5"]
    out["staging_dir"] = str(raw.get("staging_dir", out["staging_dir"]) or str(Path.home() / "vd" / "work"))
    out["algo_version"] = max(1, int(out.get("algo_version", 1) or 1))
    for k in ("nvenc_hevc_cq", "nvenc_h264_cq"):
        try:
            v = int(raw.get(k, out[k]))
        except (TypeError, ValueError):
            v = out[k]
        out[k] = max(1, min(51, v))
    # max_hw_encodes wins; legacy max_vt_encodes still works for older configs.
    hw_key = "max_hw_encodes" if raw.get("max_hw_encodes") is not None else "max_vt_encodes"
    try:
        hw = int(raw.get(hw_key, out["max_hw_encodes"]))
    except (TypeError, ValueError):
        hw = out["max_hw_encodes"]
    out["max_hw_encodes"] = out["max_vt_encodes"] = max(1, min(4, hw))
    for k in ("max_workers", "max_cpu_encodes"):
        try:
            v = int(raw.get(k, out[k]))
        except (TypeError, ValueError):
            v = out[k]
        out[k] = max(1, min(4, v))
    for k in ("audio_warn_pct_sd", "audio_warn_pct_720", "audio_warn_pct_1080", "audio_warn_pct_4k"):
        try:
            v = int(raw.get(k, out[k]))
        except (TypeError, ValueError):
            v = out[k]
        out[k] = max(5, min(80, v))
    for k in ("audio_filter_languages", "sub_filter_languages", "audio_compress_heavy"):
        bv = raw.get(k, out[k])
        out[k] = bool(bv) if isinstance(bv, bool) else str(bv).lower() in ("1", "true", "yes")
    kl = str(raw.get("keep_languages", out["keep_languages"]) or "").strip()
    kl_parts = [p.strip().lower() for p in kl.split(",") if p.strip()]
    out["keep_languages"] = ",".join(kl_parts) if kl_parts else "eng,spa,und"
    for k, lo, hi in (
        ("audio_heavy_kbps", 192, 2000),
        ("audio_aac_stereo_kbps", 96, 320),
        ("audio_aac_surround_kbps", 192, 640),
    ):
        try:
            v = int(raw.get(k, out[k]))
        except (TypeError, ValueError):
            v = out[k]
        out[k] = max(lo, min(hi, v))
    return out


AUTO_QUEUE_DEFAULTS = {
    "enabled": False,
    "verdicts": ["bloated", "shrink"],
    "min_pct": 30.0,
    "min_gb": 0.0,
    "max_queued": 5,
    "max_pending_review": 10,
    "min_free_gb": 50.0,
    "settle_minutes": 15.0,
    "skip_hdr": True,
    "roots": [],
    "preset": "",
}

AUTO_QUEUE_VERDICTS = ("bloated", "shrink")


def _aq_bool(v, default):
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def parse_auto_queue_list(v) -> list[str]:
    """Accept a TOML list or a comma/newline separated string."""
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        parts = [str(x) for x in v]
    else:
        parts = str(v).replace("\n", ",").split(",")
    return [p.strip() for p in parts if p.strip()]


def auto_queue_config(cfg: dict) -> dict:
    """Return normalized [auto_queue] settings with defaults (enabled defaults to False)."""
    raw = cfg.get("auto_queue", {}) or {}
    d = AUTO_QUEUE_DEFAULTS
    out = dict(d)
    out["enabled"] = _aq_bool(raw.get("enabled", d["enabled"]), False)
    out["skip_hdr"] = _aq_bool(raw.get("skip_hdr", d["skip_hdr"]), True)
    verdicts = [v.lower() for v in parse_auto_queue_list(raw.get("verdicts", d["verdicts"]))]
    verdicts = [v for v in verdicts if v in AUTO_QUEUE_VERDICTS]
    out["verdicts"] = verdicts or list(d["verdicts"])
    for k, lo, hi in (("min_pct", 0.0, 99.0), ("min_gb", 0.0, 10000.0),
                      ("min_free_gb", 0.0, 100000.0), ("settle_minutes", 0.0, 100000.0)):
        try:
            v = float(raw.get(k, d[k]))
        except (TypeError, ValueError):
            v = float(d[k])
        out[k] = max(lo, min(hi, v))
    for k, lo, hi in (("max_queued", 1, 1000), ("max_pending_review", 0, 100000)):
        try:
            v = int(raw.get(k, d[k]))
        except (TypeError, ValueError):
            v = int(d[k])
        out[k] = max(lo, min(hi, v))
    out["roots"] = [r.rstrip("/") or "/" for r in parse_auto_queue_list(raw.get("roots", []))
                    if r.startswith("/")]
    preset = str(raw.get("preset", "") or "").strip()
    out["preset"] = preset if preset in SUPPORTED_PRESETS else ""
    return out
