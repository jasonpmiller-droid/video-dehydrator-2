"""vd — shared constants, budget model, probe, and decision ladder.

Ported from philipvern-dot/video-dehydrator v1.1.4 (app/Engine.ps1).
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path

# --- budget model constants (from Engine.ps1) ---
# These are the BASE numbers for 1080p. Other resolutions scale from here.
REFERENCE_PIXELS = 1920 * 1080
REFERENCE_KBPS = 3000          # target bitrate for 1080p (3 Mbps)
REFERENCE_BUDGET_GIBPH = 2.0   # budget for 1080p, non-efficient codecs (2 GiB/h)
REFERENCE_HEVC_GIBPH = 3.0     # budget for 1080p, already-efficient codecs (3 GiB/h)
MINIMUM_KBPS = 200

# Budget anchors: id -> (name, width, height)
BUDGET_ANCHORS = {
    "2160": ("2160p", 3840, 2160),
    "1080": ("1080p", 1920, 1080),
    "720": ("720p", 1280, 720),
    "480": ("480p", 720, 480),
}

# Budget pick factors: id -> (label, factor)
# These multiply the reference numbers for each anchor.
BUDGET_FACTOR_TABLE = {
    "half": ("Half", 0.5),
    "recommended": ("Recommended", 1.0),
    "plus": ("1.5 times", 1.5),
    "double": ("Double", 2.0),
}

# Video extensions scanned (from Engine.ps1)
VIDEO_EXTENSIONS = {
    ".avi", ".mpg", ".mpeg", ".mp4", ".mkv", ".m4v", ".wmv", ".mov",
    ".ts", ".vob", ".m2ts", ".webm", ".flv", ".divx",
}

# Audio copy mask (from Engine.ps1)
AUDIO_COPY_MASK = "aac,ac3,eac3,truehd,dts,dtshd,mp2,mp3,flac,opus"

# Directories to skip when walking
SKIP_DIRS = {".vd-originals", ".git", "node_modules", "@eaDir", "@tmp", "#recycle"}


# --- budget helpers ---

def picture_scale(width: int, height: int) -> float | None:
    if width <= 0 or height <= 0:
        return None
    return (width * height) / REFERENCE_PIXELS


def nearest_budget_anchor(width: int, height: int) -> str | None:
    """Return the anchor id whose pixel count is nearest to the file's."""
    if width <= 0 or height <= 0:
        return None
    pixels = float(width * height)
    best_id = None
    best_dist = float("inf")
    for aid, (_, aw, ah) in BUDGET_ANCHORS.items():
        dist = abs(pixels - (aw * ah))
        if dist < best_dist:
            best_dist = dist
            best_id = aid
    return best_id


def budget_pick_factor(width: int, height: int, picks: dict[str, str]) -> float:
    """Resolve the user's budget multiplier for this file's nearest anchor."""
    anchor = nearest_budget_anchor(width, height)
    pick = picks.get(anchor, "recommended") if anchor else "recommended"
    if pick not in BUDGET_FACTOR_TABLE:
        pick = "recommended"
    return BUDGET_FACTOR_TABLE[pick][1]


def resolve_budget_table(picks: dict[str, str], ref_kbps: int = REFERENCE_KBPS,
                         ref_budget: float = REFERENCE_BUDGET_GIBPH,
                         ref_hevc: float = REFERENCE_HEVC_GIBPH) -> list[dict]:
    """Resolve the full budget table for display.

    Returns a list of dicts, one per anchor, with:
      anchor, name, width, height, pick, factor, target_kbps, budget_gibph,
      budget_hevc_gibph
    """
    table = []
    for aid, (name, w, h) in BUDGET_ANCHORS.items():
        pick = picks.get(aid, "recommended")
        if pick not in BUDGET_FACTOR_TABLE:
            pick = "recommended"
        label, factor = BUDGET_FACTOR_TABLE[pick]
        scale = (w * h) / REFERENCE_PIXELS
        target = max(int(round(ref_kbps * scale * factor)), MINIMUM_KBPS)
        budget = ref_budget * scale * factor
        budget_hevc = ref_hevc * scale * factor
        table.append({
            "anchor": aid,
            "name": name,
            "width": w,
            "height": h,
            "pick": pick,
            "label": label,
            "factor": factor,
            "target_kbps": target,
            "budget_gibph": round(budget, 2),
            "budget_hevc_gibph": round(budget_hevc, 2),
        })
    return table


def target_kbps(width: int, height: int, picks: dict[str, str]) -> int | None:
    scale = picture_scale(width, height)
    if scale is None:
        return None
    factor = budget_pick_factor(width, height, picks)
    kbps = int(round(REFERENCE_KBPS * scale * factor))
    return max(kbps, MINIMUM_KBPS)


def budget_gibph(width: int, height: int, picks: dict[str, str], already_efficient: bool) -> float | None:
    scale = picture_scale(width, height)
    if scale is None:
        return None
    factor = budget_pick_factor(width, height, picks)
    base = REFERENCE_HEVC_GIBPH if already_efficient else REFERENCE_BUDGET_GIBPH
    return base * scale * factor


def gibph(size_bytes: int, duration_sec: float) -> float | None:
    if duration_sec <= 0:
        return None
    return (size_bytes / (1024 ** 3)) / (duration_sec / 3600.0)


def over_ratio(gibph_val: float | None, budget: float | None) -> float | None:
    if gibph_val is None or budget is None or budget <= 0:
        return None
    return gibph_val / budget


def estimated_bytes(probe: "Probe", target: int) -> int | None:
    """Estimate output size preserving non-video tracks (from Engine.ps1)."""
    if probe.duration_sec <= 0 or target <= 0:
        return None
    other = 0.0
    if probe.video_bitrate > 0 and probe.size_bytes > 0:
        file_bps = (probe.size_bytes * 8.0) / probe.duration_sec
        other = max(file_bps - probe.video_bitrate, 0.0)
    est = ((target * 1000.0) + other) * probe.duration_sec / 8.0
    return int(round(est)) if est > 0 else None


# --- probe ---

@dataclass
class Probe:
    path: str
    duration_sec: float = 0.0
    size_bytes: int = 0
    video_codec: str = ""
    width: int = 0
    height: int = 0
    pix_fmt: str = ""
    field_order: str = ""
    color_transfer: str = ""
    codec_tag: str = ""
    is_10bit: bool = False
    is_interlaced: bool = False
    is_dolby_vision: bool = False
    is_hdr10_plus: bool = False
    is_hdr10: bool = False
    is_hlg: bool = False
    audio_codecs: list[str] = field(default_factory=list)
    audio_count: int = 0
    sub_codecs: list[str] = field(default_factory=list)
    sub_count: int = 0
    side_data: str = ""
    already_efficient: bool = False
    video_bitrate: int = 0  # bps
    vd_algo_version: int | None = None
    vd_preset: str = ""


def _tagged_text(tags: dict, name: str) -> str:
    if not tags or not name:
        return ""
    direct = tags.get(name, "")
    if direct:
        return str(direct)
    prefix = name + "-"
    for k, v in tags.items():
        kl = str(k).lower()
        if (kl == name.lower() or kl.startswith(prefix.lower())) and v:
            return str(v)
    return ""


def parse_vd_algo_version(val: str | None) -> int | None:
    """Parse VD_ALGO tag like 'v1', 'V2', or '1' into an int version."""
    if not val:
        return None
    s = str(val).strip()
    if s.lower().startswith("v"):
        s = s[1:].strip()
    try:
        v = int(s)
        return v if v >= 1 else None
    except ValueError:
        return None


def _to_int64(text: str) -> int:
    try:
        return int(str(text).strip())
    except (ValueError, TypeError):
        return 0


def _stream_bitrate(stream: dict, duration_sec: float) -> int:
    bits = _to_int64(stream.get("bit_rate", ""))
    if bits > 0:
        return bits
    tags = stream.get("tags", {}) or {}
    tagged = _to_int64(_tagged_text(tags, "BPS"))
    if tagged > 0:
        return tagged
    if duration_sec > 0:
        nbytes = _to_int64(_tagged_text(tags, "NUMBER_OF_BYTES"))
        if nbytes > 0:
            return int(round((nbytes * 8.0) / duration_sec))
    return 0


class NoVideoPicture(RuntimeError):
    """ffprobe read the file successfully, but it has no video picture
    (e.g. an audio-only .m4v). Distinct from I/O or ffprobe failures."""


def probe_file(ffprobe: str, path: str, timeout: float | None = 30.0) -> Probe:
    """Run ffprobe and build a Probe (from Engine.ps1 Get-MediaProbe).

    Raises NoVideoPicture when ffprobe succeeded but found no video stream.
    Raises RuntimeError for timeouts, unreadable files, or bad output.
    """
    try:
        run = subprocess.run(
            [ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe",
             "-show_format", "-show_streams",
             "-print_format", "json", "--", path],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"ffprobe timed out after {timeout:g}s on {path}")
    if not run.stdout or not run.stdout.strip():
        raise RuntimeError(f"ffprobe returned nothing for {path}: {run.stderr}")
    try:
        data = json.loads(run.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"ffprobe returned malformed JSON for {path}: {e}\n"
            f"stdout head: {run.stdout[:200]!r}\nstderr: {run.stderr[:200]!r}"
        )
    streams = data.get("streams", []) or []

    video = None
    for s in streams:
        if s.get("codec_type") != "video":
            continue
        disp = s.get("disposition", {}) or {}
        if str(disp.get("attached_pic", "")) == "1":
            continue
        w = int(s.get("width", 0) or 0)
        if w <= 0:
            continue
        video = s
        break
    if video is None:
        if run.returncode != 0 or not streams:
            raise RuntimeError(
                f"ffprobe could not read {path} (exit {run.returncode}): "
                f"{run.stderr.strip()[:300]}"
            )
        raise NoVideoPicture(f"No video picture in {path}")

    audio = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    fmt = data.get("format", {}) or {}

    duration = 0.0
    try:
        duration = float(fmt.get("duration", 0) or 0)
    except (ValueError, TypeError):
        duration = 0.0

    size = _to_int64(fmt.get("size", ""))
    if size <= 0:
        try:
            size = Path(path).stat().st_size
        except OSError:
            size = 0

    side_types = [sd.get("side_data_type", "") for sd in (video.get("side_data_list", []) or [])]
    side_blob = " | ".join(t for t in side_types if t)
    tag = str(video.get("codec_tag_string", "") or "")

    is_dovi = False
    if tag.lower() in ("dvhe", "dvh1", "dva1", "dvav"):
        is_dovi = True
    if "DOVI" in side_blob or "Dolby Vision" in side_blob or "dovi" in side_blob.lower():
        is_dovi = True
    if video.get("dovi_configuration") is not None:
        is_dovi = True

    transfer = str(video.get("color_transfer", "") or "")
    is_hdr10_plus = ("HDR10+" in side_blob or "SMPTE2094-40" in side_blob
                     or "SMPTE 2094" in side_blob)
    is_hdr10 = (transfer == "smpte2084"
                or "Mastering display" in side_blob
                or "Content light level" in side_blob)
    is_hlg = (transfer == "arib-std-b67")
    pix = str(video.get("pix_fmt", "") or "")
    field_order = str(video.get("field_order", "") or "")
    is_interlaced = bool(field_order) and field_order not in ("progressive", "unknown", "")
    codec = str(video.get("codec_name", "") or "")
    width = int(video.get("width", 0) or 0)
    height = int(video.get("height", 0) or 0)
    video_bitrate = _stream_bitrate(video, duration)

    return Probe(
        path=path,
        duration_sec=duration,
        size_bytes=size,
        video_codec=codec,
        width=width,
        height=height,
        pix_fmt=pix,
        field_order=field_order,
        color_transfer=transfer,
        codec_tag=tag,
        is_10bit=bool(pix and ("p10" in pix or "10le" in pix or "10be" in pix)),
        is_interlaced=is_interlaced,
        is_dolby_vision=is_dovi,
        is_hdr10_plus=is_hdr10_plus,
        is_hdr10=is_hdr10,
        is_hlg=is_hlg,
        audio_codecs=[str(a.get("codec_name", "")) for a in audio],
        audio_count=len(audio),
        sub_codecs=[s.get("codec_name", "") for s in subs],
        sub_count=len(subs),
        side_data=side_blob,
        already_efficient=(codec.lower() in ("hevc", "h265", "av1")),
        video_bitrate=video_bitrate,
        vd_algo_version=parse_vd_algo_version(_tagged_text(fmt.get("tags", {}) or {}, "VD_ALGO")),
        vd_preset=_tagged_text(fmt.get("tags", {}) or {}, "VD_PRESET"),
    )


# --- decision ladder ---

@dataclass
class Decision:
    decision: str  # dv|nodur|nopicture|shrink|lean|within|bloated
    reason: str
    scale: float | None
    budget_gibph: float | None
    target_kbps: int | None
    gibph: float | None
    estimate_bytes: int | None
    estimate_rough: bool


def test_shrinkable_picture(probe: Probe, target: int, est: int | None) -> bool:
    """The 'can shrink' case (from Engine.ps1 Test-ShrinkablePicture)."""
    if target <= 0:
        return False
    if probe.video_bitrate <= 0 or probe.size_bytes <= 0 or probe.duration_sec <= 0:
        return False
    if est is None or est <= 0 or est >= probe.size_bytes:
        return False
    file_bps = (probe.size_bytes * 8.0) / probe.duration_sec
    if file_bps <= 0 or probe.video_bitrate < (file_bps * 0.4):
        return False
    return probe.video_bitrate > (target * 1000.0 * 1.05)


def bloat_decision(probe: Probe, picks: dict[str, str]) -> Decision:
    """Apply the decision ladder (from Engine.ps1 Get-BloatDecision)."""
    scale = picture_scale(probe.width, probe.height)
    target = target_kbps(probe.width, probe.height, picks)
    budget = budget_gibph(probe.width, probe.height, picks, probe.already_efficient)
    g = gibph(probe.size_bytes, probe.duration_sec)
    est = estimated_bytes(probe, target) if target else None

    if probe.is_dolby_vision:
        return Decision("dv", "Dolby Vision is left alone.", scale, budget, target, g, est, False)
    if probe.duration_sec <= 0:
        return Decision("nodur", "The duration could not be read.", scale, budget, target, g, est, False)
    if probe.width <= 0 or probe.height <= 0:
        return Decision("nopicture", "The picture size could not be read.", scale, budget, target, g, est, False)
    if g is None or budget is None:
        return Decision("nodur", "The size per hour could not be read.", scale, budget, target, g, est, False)

    if g < budget:
        if test_shrinkable_picture(probe, target, est):
            return Decision(
                "shrink",
                "The file is under the budget line. The picture is still above the target rate, so a new file should be smaller.",
                scale, budget, target, g, est, False,
            )
        return Decision("lean", "Under the budget for this picture size.", scale, budget, target, g, est, False)

    file_bps = (probe.size_bytes * 8.0) / probe.duration_sec
    target_bps = target * 1000.0
    video_known = (probe.video_bitrate > 0 and file_bps > 0
                   and probe.video_bitrate >= (file_bps * 0.4))
    if video_known and probe.video_bitrate <= (target_bps * 1.05):
        return Decision(
            "within",
            "The picture is already within the target bits per second. Extra size is audio or other tracks, which stay as they are.",
            scale, budget, target, g, est, False,
        )
    return Decision("bloated", "Over the budget for this picture size.", scale, budget, target, g, est, False)


def is_video_filename(name: str) -> bool:
    return Path(name).suffix.lower() in VIDEO_EXTENSIONS

# ---------- Audio & Language Policy Helpers ----------

_LANG_ALIASES: dict[str, str] = {
    "": "und",
    "und": "und",
    "unknown": "und",
    "none": "und",
    "en": "eng",
    "eng": "eng",
    "es": "spa",
    "spa": "spa",
    "fr": "fra",
    "fre": "fra",
    "fra": "fra",
    "de": "deu",
    "ger": "deu",
    "deu": "deu",
    "it": "ita",
    "ita": "ita",
    "pt": "por",
    "por": "por",
    "ja": "jpn",
    "jpn": "jpn",
    "ko": "kor",
    "kor": "kor",
    "zh": "zho",
    "chi": "zho",
    "zho": "zho",
    "ru": "rus",
    "rus": "rus",
    "nl": "nld",
    "dut": "nld",
    "nld": "nld",
    "sv": "swe",
    "swe": "swe",
    "no": "nor",
    "nor": "nor",
    "da": "dan",
    "dan": "dan",
    "fi": "fin",
    "fin": "fin",
    "pl": "pol",
    "pol": "pol",
    "cs": "ces",
    "cze": "ces",
    "ces": "ces",
    "hu": "hun",
    "hun": "hun",
    "tr": "tur",
    "tur": "tur",
    "ar": "ara",
    "ara": "ara",
    "he": "heb",
    "heb": "heb",
    "hi": "hin",
    "hin": "hin",
    "th": "tha",
    "tha": "tha",
    "vi": "vie",
    "vie": "vie",
    "el": "ell",
    "gre": "ell",
    "ell": "ell",
    "ro": "ron",
    "rum": "ron",
    "ron": "ron",
    "uk": "ukr",
    "ukr": "ukr",
    "id": "ind",
    "ind": "ind",
}


def normalize_lang_code(code: str | None) -> str:
    """Normalize ISO 639-1/2 language tags to canonical 3-letter codes (empty/unknown -> 'und')."""
    s = str(code or "").strip().lower()
    if not s:
        return "und"
    base = s.split("-", 1)[0].split("_", 1)[0]
    return _LANG_ALIASES.get(base, base)


def parse_keep_languages(keep_languages: str | list[str] | tuple[str, ...] | None) -> set[str]:
    """Parse comma-separated or list keep_languages into normalized 3-letter codes."""
    if isinstance(keep_languages, (list, tuple, set)):
        parts = [str(x) for x in keep_languages]
    else:
        parts = str(keep_languages or "").split(",")
    out = {normalize_lang_code(p) for p in parts if str(p).strip()}
    return out or {"eng", "spa", "und"}


def is_heavy_audio_codec(codec: str | None) -> bool:
    """True for lossless or high-bitrate legacy codecs (PCM, FLAC, TrueHD, MLP, DTS)."""
    c = str(codec or "").strip().lower()
    if not c:
        return False
    return c.startswith("pcm") or c in ("flac", "truehd", "mlp", "dts") or c.startswith("dts")


def short_audio_codec_label(codec: str | None) -> str:
    c = str(codec or "").strip().lower()
    if c.startswith("pcm"):
        return "PCM"
    if c == "truehd":
        return "TrueHD"
    if c == "mlp":
        return "MLP"
    if c == "flac":
        return "FLAC"
    if c.startswith("dts"):
        return "DTS"
    return c.upper() if c else "AUDIO"


def _parse_audio_codecs_list(audio_codecs) -> list[str]:
    if audio_codecs is None:
        return []
    if isinstance(audio_codecs, (list, tuple)):
        return [str(x).strip().lower() for x in audio_codecs if str(x).strip()]
    s = str(audio_codecs).strip()
    if not s:
        return []
    if s.startswith("["):
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                return [str(x).strip().lower() for x in arr if str(x).strip()]
        except ValueError:
            pass
    return [p.strip().lower() for p in s.split(",") if p.strip()]


def assess_heavy_audio(
    size_bytes: int | float | None,
    duration_sec: float | None,
    height: int | None,
    video_bitrate: int | float | None,
    audio_codecs,
    cfg: dict | None = None,
) -> dict:
    """Assess whether a file has heavy/bloated audio using a resolution-based sliding scale."""
    enc = (cfg.get("encode") if isinstance(cfg, dict) and isinstance(cfg.get("encode"), dict) else cfg) or {}
    h = int(height or 0)
    if h <= 576:
        threshold_pct = int(enc.get("audio_warn_pct_sd", 25))
        tier = "SD"
    elif h <= 720:
        threshold_pct = int(enc.get("audio_warn_pct_720", 20))
        tier = "720p"
    elif h <= 1440:
        threshold_pct = int(enc.get("audio_warn_pct_1080", 15))
        tier = "1080p"
    else:
        threshold_pct = int(enc.get("audio_warn_pct_4k", 10))
        tier = "4K"

    codecs = _parse_audio_codecs_list(audio_codecs)
    heavy_codecs = [c for c in codecs if is_heavy_audio_codec(c)]
    track_count = len(codecs)

    non_video_pct: float | None = None
    try:
        sb = float(size_bytes or 0)
        dur = float(duration_sec or 0)
        vb = float(video_bitrate or 0)
        if sb > 0 and dur > 0 and vb > 0:
            video_bytes = (vb / 8.0) * dur
            raw_pct = (sb - video_bytes) / sb * 100.0
            non_video_pct = round(max(0.0, min(100.0, raw_pct)), 1)
    except (TypeError, ValueError):
        non_video_pct = None

    pct_over = non_video_pct is not None and non_video_pct >= threshold_pct
    is_heavy = bool(heavy_codecs) or track_count >= 3 or pct_over

    reasons: list[str] = []
    heavy_labels: list[str] = []
    for c in heavy_codecs:
        lbl = short_audio_codec_label(c)
        if lbl not in heavy_labels:
            heavy_labels.append(lbl)
    if heavy_labels:
        reasons.append("/".join(heavy_labels))
    if track_count >= 3:
        reasons.append(f"{track_count} tracks")
    if pct_over and non_video_pct is not None:
        reasons.append(f"~{non_video_pct:.0f}% audio (≥{threshold_pct}% {tier} limit)")
    elif is_heavy and non_video_pct is not None and non_video_pct >= 5.0:
        reasons.append(f"~{non_video_pct:.0f}% audio")

    if not is_heavy:
        label = ""
    elif pct_over and non_video_pct is not None:
        label = f"Heavy Audio (~{non_video_pct:.0f}%)"
    else:
        parts = []
        if heavy_labels:
            parts.append("/".join(heavy_labels))
        if track_count >= 3:
            parts.append(f"{track_count} tracks")
        label = f"Heavy Audio ({' · '.join(parts)})" if parts else "Heavy Audio"

    return {
        "is_heavy": is_heavy,
        "label": label,
        "tooltip": " · ".join(reasons) if is_heavy else "",
        "non_video_pct": non_video_pct,
        "threshold_pct": threshold_pct,
        "tier": tier,
        "track_count": track_count,
        "heavy_codecs": heavy_codecs,
        "reasons": reasons,
    }


def check_dir_writable(dir_path: str | Path) -> tuple[bool, str]:
    '''Probe whether dir_path is actually writable over NFS by creating and
    immediately unlinking a 0-byte hidden temp file.

    Avoids os.access(..., os.W_OK) because macOS NFS with Synology Map all users to admin
    checks local UID (501) against remote UID (1024). Never touches any media file.
    '''
    p = Path(dir_path)
    try:
        st = os.stat(p)
    except OSError as exc:
        return False, f"stat failed: {exc.strerror or exc}"

    perm_info = (
        f"uid={st.st_uid} gid={st.st_gid} "
        f"mode={oct(st.st_mode & 0o7777)[2:].zfill(4)}"
    )
    probe_name = f".vd-write-test.{os.getpid()}.{threading.get_ident()}"
    probe_path = os.path.join(str(p), probe_name)
    created = False
    try:
        fd = os.open(probe_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        created = True
        os.close(fd)
        return True, perm_info
    except OSError as exc:
        return False, f"{perm_info} ({exc.strerror or exc})"
    finally:
        if created:
            try:
                os.unlink(probe_path)
            except OSError:
                pass
