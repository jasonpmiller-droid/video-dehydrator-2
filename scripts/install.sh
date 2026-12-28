#!/usr/bin/env bash
# Video Dehydrator 2 installer for macOS (Apple Silicon) and Linux.
#
# Checks prerequisites, writes config.toml from config.toml.example, and
# optionally sets up the three background services:
#   1. Run as current user (Requires login)                  -> ~/Library/LaunchAgents
#   2. Run as system service (Requires privileged installation) -> /Library/LaunchDaemons
#   3. Skip service setup (run manually in foreground)
# On Linux the same choices use systemd: ~/.config/systemd/user or /etc/systemd/system.
#
# Written for the bash 3.2 that ships with macOS (no associative arrays, no mapfile).
set -euo pipefail

VERSION="1.1"
LABEL_PREFIX="com.videodehydrator"
SERVICES="web scan encode"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
EXAMPLE_CONFIG="$REPO_DIR/config.toml.example"
CONFIG="$REPO_DIR/config.toml"
GEN_DIR="$REPO_DIR/launchd/generated"

DRY_RUN=0
FORCE=0
ASSUME_YES=0
OVERWRITE_CONFIG=0
MODE=""
ROOTS_ARG=""
STAGING_ARG=""
PORT_ARG=""
SCAN_TIME_ARG=""
RENDER_DIR_ARG=""

# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
  C_BOLD=$'\033[1m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_RED=$'\033[31m'; C_OFF=$'\033[0m'
else
  C_BOLD=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_OFF=""
fi

info()  { printf '%s\n' "$*"; }
step()  { printf '\n%s==> %s%s\n' "$C_BOLD" "$*" "$C_OFF"; }
ok()    { printf '  %s[ok]%s   %s\n' "$C_GREEN" "$C_OFF" "$*"; }
warn()  { printf '  %s[warn]%s %s\n' "$C_YELLOW" "$C_OFF" "$*"; }
fail()  { printf '  %s[fail]%s %s\n' "$C_RED" "$C_OFF" "$*"; }
die()   { printf '%serror:%s %s\n' "$C_RED" "$C_OFF" "$*" >&2; exit 1; }

# Print a command; run it unless --dry-run.
run() {
  printf '  + %s\n' "$*"
  if [ "$DRY_RUN" -eq 0 ]; then
    "$@"
  fi
}

usage() {
  cat <<EOF
Video Dehydrator 2 installer (macOS / Apple Silicon and Linux) v$VERSION

Usage: ./scripts/install.sh [options]

Options:
  -h, --help              Show this help and exit.
  -n, --dry-run           Show what would be done. Renders config and service files
                          into launchd/generated/ or systemd/generated/ (or --render-dir)
                          but never writes config.toml, never installs packages, and
                          never touches launchd/systemd or uses sudo.
      --mode MODE         Service mode: user | system | manual
                            user   = Run as current user (Requires login)
                            system = Run as system service (Requires privileged installation)
                            manual = Skip service setup (run manually in foreground)
      --roots PATHS       Media root folder(s), separated by commas or colons.
      --staging DIR       Staging directory (default: <repo>/work).
      --port PORT         Dashboard port (default: 8090).
      --scan-time HH:MM   Daily scan time, 24-hour (default: 03:00).
      --render-dir DIR    Where rendered service files/config previews go
                          (default: <repo>/launchd/generated or <repo>/systemd/generated).
      --overwrite-config  If config.toml exists, back it up to config.toml.bak
                          and replace it (otherwise you are asked; default: keep).
  -y, --yes               Non-interactive: accept defaults, do not install
                          Homebrew packages, and do not load services (rendered
                          plists and the exact commands are printed instead).
      --force             Continue even if prerequisites are missing.

Without options the installer is interactive and asks before changing anything.
EOF
}

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
need_arg() { [ $# -ge 2 ] || die "$1 requires a value (see --help)"; }

while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    -n|--dry-run) DRY_RUN=1 ;;
    --force) FORCE=1 ;;
    -y|--yes) ASSUME_YES=1 ;;
    --overwrite-config) OVERWRITE_CONFIG=1 ;;
    --mode) need_arg "$@"; MODE="$2"; shift ;;
    --mode=*) MODE="${1#--mode=}" ;;
    --roots) need_arg "$@"; ROOTS_ARG="$2"; shift ;;
    --roots=*) ROOTS_ARG="${1#--roots=}" ;;
    --staging) need_arg "$@"; STAGING_ARG="$2"; shift ;;
    --staging=*) STAGING_ARG="${1#--staging=}" ;;
    --port) need_arg "$@"; PORT_ARG="$2"; shift ;;
    --port=*) PORT_ARG="${1#--port=}" ;;
    --scan-time) need_arg "$@"; SCAN_TIME_ARG="$2"; shift ;;
    --scan-time=*) SCAN_TIME_ARG="${1#--scan-time=}" ;;
    --render-dir) need_arg "$@"; RENDER_DIR_ARG="$2"; shift ;;
    --render-dir=*) RENDER_DIR_ARG="${1#--render-dir=}" ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

case "$MODE" in
  ""|user|system|manual) ;;
  *) die "--mode must be one of: user, system, manual" ;;
esac

if [ -n "$RENDER_DIR_ARG" ]; then
  GEN_DIR="$RENDER_DIR_ARG"
fi

INTERACTIVE=1
if [ "$ASSUME_YES" -eq 1 ] || [ ! -t 0 ]; then
  INTERACTIVE=0
fi

# ask "Question" "default" -> prints answer (default when non-interactive or empty)
ask() {
  local prompt="$1" def="$2" ans=""
  if [ "$INTERACTIVE" -eq 0 ]; then
    printf '%s' "$def"
    return 0
  fi
  if [ -n "$def" ]; then
    printf '%s [%s]: ' "$prompt" "$def" >&2
  else
    printf '%s: ' "$prompt" >&2
  fi
  IFS= read -r ans || ans=""
  [ -n "$ans" ] || ans="$def"
  printf '%s' "$ans"
}

# confirm "Question" "y|n" -> returns 0 for yes. Non-interactive returns the default.
confirm() {
  local prompt="$1" def="${2:-n}" ans
  if [ "$INTERACTIVE" -eq 0 ]; then
    [ "$def" = "y" ]
    return
  fi
  if [ "$def" = "y" ]; then
    printf '%s [Y/n]: ' "$prompt" >&2
  else
    printf '%s [y/N]: ' "$prompt" >&2
  fi
  IFS= read -r ans || ans=""
  [ -n "$ans" ] || ans="$def"
  case "$ans" in
    y|Y|yes|YES|Yes) return 0 ;;
    *) return 1 ;;
  esac
}

expand_home() {
  case "$1" in
    "~") printf '%s' "$HOME" ;;
    "~/"*) printf '%s/%s' "$HOME" "${1#\~/}" ;;
    *) printf '%s' "$1" ;;
  esac
}

# ---------------------------------------------------------------------------
# 1. Platform
# ---------------------------------------------------------------------------
step "Checking platform"
OS_NAME="$(uname -s)"
ARCH="$(uname -m)"
IS_MAC=1
IS_LINUX=0
if [ "$OS_NAME" = "Linux" ]; then
  IS_MAC=0
  IS_LINUX=1
  DISTRO="$( (. /etc/os-release 2>/dev/null && printf '%s' "${PRETTY_NAME:-}") || true)"
  ok "Linux${DISTRO:+ ($DISTRO)} $ARCH"
  if [ -z "$RENDER_DIR_ARG" ]; then
    GEN_DIR="$REPO_DIR/systemd/generated"
  fi
elif [ "$OS_NAME" != "Darwin" ]; then
  IS_MAC=0
  if [ "$FORCE" -eq 1 ] || [ "$DRY_RUN" -eq 1 ]; then
    warn "This is $OS_NAME, not macOS. Continuing only because --force/--dry-run was given (testing)."
    warn "launchd service installation is disabled on non-macOS hosts."
  else
    info "Video Dehydrator 2: this release targets macOS (Apple Silicon) and Linux."
    info "Windows support is on the roadmap. Nothing was changed."
    info "(Use --dry-run to preview the generated configuration on this host.)"
    exit 0
  fi
else
  ok "macOS $(sw_vers -productVersion 2>/dev/null || true)"
  if [ "$ARCH" = "arm64" ]; then
    ok "Apple Silicon ($ARCH)"
  else
    warn "CPU architecture is $ARCH, not arm64. This release targets Apple Silicon;"
    warn "VideoToolbox hardware encoding may be unavailable (CPU libx265/libx264 still work)."
  fi
fi

[ -f "$EXAMPLE_CONFIG" ] || die "config.toml.example not found in $REPO_DIR (run this from a checkout of the repository)"

# ---------------------------------------------------------------------------
# 2. Prerequisites
# ---------------------------------------------------------------------------
step "Checking prerequisites"

linux_pkg_hints() {
  info "    Debian/Ubuntu: sudo apt install python3 ffmpeg"
  info "    Fedora/RHEL:   sudo dnf install python3 ffmpeg"
  info "    Arch:          sudo pacman -S python ffmpeg"
}

linux_vmaf_hint() {
  info "    VMAF quality gating needs an ffmpeg built with libvmaf, which many distro packages omit."
  info "    Place a static ffmpeg build that includes libvmaf in this checkout's tools/ directory;"
  info "    it is detected automatically and leaves the system ffmpeg untouched:"
  info "      mkdir -p \"$REPO_DIR/tools\""
  info "      # copy the static build's ffmpeg and ffprobe binaries to:"
  info "      #   $REPO_DIR/tools/ffmpeg"
  info "      #   $REPO_DIR/tools/ffprobe"
  info "    One source of such builds is https://github.com/BtbN/FFmpeg-Builds/releases"
  info "    (the linux64-gpl archives). Then re-run ./scripts/install.sh."
}

linux_find_tool() {
  if [ -x "$REPO_DIR/tools/$1" ]; then
    printf '%s' "$REPO_DIR/tools/$1"
  else
    command -v "$1" 2>/dev/null || true
  fi
}

linux_prereqs() {
  PYTHON_BIN=""
  local cand
  for cand in python3 python3.14 python3.13 python3.12 python3.11; do
    if command -v "$cand" >/dev/null 2>&1 &&
       "$cand" -c 'import sys; assert sys.version_info >= (3, 11)' >/dev/null 2>&1; then
      PYTHON_BIN="$(command -v "$cand")"
      break
    fi
  done
  if [ -n "$PYTHON_BIN" ]; then
    ok "python $("$PYTHON_BIN" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])') ($PYTHON_BIN)"
  else
    fail "python3 >= 3.11 not found (needed for the standard-library tomllib module)"
    linux_pkg_hints
    die "python3 >= 3.11 is required."
  fi

  FFMPEG_BIN="$(linux_find_tool ffmpeg)"
  FFPROBE_BIN="$(linux_find_tool ffprobe)"
  if [ -n "$FFMPEG_BIN" ] && [ -n "$FFPROBE_BIN" ]; then
    ok "ffmpeg:  $FFMPEG_BIN"
    ok "ffprobe: $FFPROBE_BIN"
  else
    fail "ffmpeg and/or ffprobe not found in $REPO_DIR/tools or on PATH"
    linux_pkg_hints
    linux_vmaf_hint
    if [ "$DRY_RUN" -eq 1 ] || [ "$FORCE" -eq 1 ]; then
      warn "ffmpeg/ffprobe missing; continuing for testing only."
      FFMPEG_BIN="${FFMPEG_BIN:-ffmpeg}"
      FFPROBE_BIN="${FFPROBE_BIN:-ffprobe}"
      return 0
    fi
    die "ffmpeg and ffprobe are required."
  fi

  local filters encoders enc
  filters="$("$FFMPEG_BIN" -hide_banner -filters 2>/dev/null || true)"
  encoders="$("$FFMPEG_BIN" -hide_banner -encoders 2>/dev/null || true)"
  if printf '%s\n' "$filters" | grep -qw libvmaf; then
    ok "ffmpeg has the libvmaf filter (quality scoring)"
  else
    fail "ffmpeg does not list the libvmaf filter. VMAF quality checks will fail."
    linux_vmaf_hint
    if [ "$DRY_RUN" -eq 0 ] && [ "$FORCE" -eq 0 ]; then
      confirm "Continue anyway without libvmaf?" n || die "an ffmpeg with libvmaf is required (or pass --force)."
    fi
  fi

  local found=0
  if printf '%s\n' "$encoders" | grep -q " hevc_nvenc "; then
    if "$FFMPEG_BIN" -hide_banner -v error -nostdin -f lavfi -i color=c=black:s=256x256:r=25 \
         -frames:v 1 -c:v hevc_nvenc -pix_fmt p010le -f null - >/dev/null 2>&1; then
      ok "hevc_nvenc works (NVIDIA hardware 10-bit HEVC)"
      found=1
    else
      warn "hevc_nvenc is listed by ffmpeg but could not open an NVIDIA encoder on this host"
      warn "(no NVIDIA GPU, or a driver too old for this ffmpeg build). CPU encoders will be used."
    fi
  else
    info "  [--]   hevc_nvenc not available in this ffmpeg"
  fi
  for enc in hevc_vaapi hevc_qsv; do
    if printf '%s\n' "$encoders" | grep -q " $enc "; then
      info "  [--]   $enc is listed by ffmpeg (not used yet; NVENC or CPU encoders are used)"
    else
      info "  [--]   $enc not available in this ffmpeg"
    fi
  done
  for enc in libx265 libx264; do
    if printf '%s\n' "$encoders" | grep -q " $enc "; then
      ok "$enc CPU encoder"
      found=1
    else
      warn "ffmpeg does not list $enc (CPU encoder)."
    fi
  done
  if [ "$found" -eq 0 ]; then
    warn "No usable video encoder was found (hevc_nvenc, libx265, libx264)."
  fi
}

if [ "$IS_LINUX" -eq 1 ]; then
linux_prereqs
else
HAVE_BREW=0
if command -v brew >/dev/null 2>&1; then
  HAVE_BREW=1
  ok "Homebrew: $(command -v brew)"
elif [ -x /opt/homebrew/bin/brew ]; then
  HAVE_BREW=1
  PATH="/opt/homebrew/bin:$PATH"
  ok "Homebrew: /opt/homebrew/bin/brew"
else
  warn "Homebrew not found. Install it from https://brew.sh if you need python or ffmpeg."
fi

python_ok() {
  command -v python3 >/dev/null 2>&1 &&
    python3 -c 'import sys; assert sys.version_info >= (3, 11)' >/dev/null 2>&1
}

NEED_PY=0
NEED_FF=0
if python_ok; then
  ok "python3 $(python3 -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])') ($(command -v python3))"
else
  NEED_PY=1
  if command -v python3 >/dev/null 2>&1; then
    fail "python3 is older than 3.11 (needed for the standard-library tomllib module)"
  else
    fail "python3 not found"
  fi
fi

if command -v ffmpeg >/dev/null 2>&1 && command -v ffprobe >/dev/null 2>&1; then
  ok "ffmpeg:  $(command -v ffmpeg)"
  ok "ffprobe: $(command -v ffprobe)"
else
  NEED_FF=1
  fail "ffmpeg and/or ffprobe not found on PATH"
fi

if [ "$NEED_PY" -eq 1 ] || [ "$NEED_FF" -eq 1 ]; then
  if [ "$HAVE_BREW" -eq 1 ] && [ "$IS_MAC" -eq 1 ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      info "  (dry run) would offer: brew install python ffmpeg"
    elif confirm "Install missing packages with: brew install python ffmpeg ?" y; then
      run brew install python ffmpeg
      hash -r 2>/dev/null || true
    fi
  fi
  if ! python_ok; then
    if [ "$DRY_RUN" -eq 1 ]; then
      warn "python3 >= 3.11 is required to generate config.toml; cannot continue."
    fi
    die "python3 >= 3.11 is required. Install it with: brew install python"
  fi
  if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
    if [ "$DRY_RUN" -eq 1 ] || [ "$FORCE" -eq 1 ]; then
      warn "ffmpeg/ffprobe missing; continuing for testing only."
    else
      die "ffmpeg and ffprobe are required. Install them with: brew install ffmpeg"
    fi
  fi
fi

if command -v ffmpeg >/dev/null 2>&1; then
  # Capture listings first: with pipefail, grep -q closing the pipe early makes ffmpeg exit 141.
  FF_FILTERS="$(ffmpeg -hide_banner -filters 2>/dev/null || true)"
  FF_ENCODERS="$(ffmpeg -hide_banner -encoders 2>/dev/null || true)"
  if printf '%s\n' "$FF_FILTERS" | grep -q libvmaf; then
    ok "ffmpeg has the libvmaf filter (quality scoring)"
  else
    warn "ffmpeg does not list the libvmaf filter. VMAF quality checks will fail."
    warn "Homebrew's ffmpeg includes libvmaf: brew install ffmpeg (or brew reinstall ffmpeg)."
  fi
  if printf '%s\n' "$FF_ENCODERS" | grep -q hevc_videotoolbox; then
    ok "ffmpeg has the hevc_videotoolbox encoder (Apple hardware HEVC)"
  else
    warn "ffmpeg does not list hevc_videotoolbox. That is fine if you use CPU encoders:"
    warn "set [encode] default_preset to \"x265_10bit\" or \"x264\" in config.toml."
  fi
  for enc in libx265 libx264; do
    if printf '%s\n' "$FF_ENCODERS" | grep -q " $enc "; then
      ok "ffmpeg has the $enc CPU encoder (fallback)"
    else
      warn "ffmpeg does not list $enc (CPU fallback encoder)."
    fi
  done
fi

PYTHON_BIN="$(command -v python3)"
FFMPEG_BIN="$(command -v ffmpeg 2>/dev/null || printf '/opt/homebrew/bin/ffmpeg')"
FFPROBE_BIN="$(command -v ffprobe 2>/dev/null || printf '/opt/homebrew/bin/ffprobe')"
fi
RUN_USER="${USER:-$(id -un)}"
RUN_HOME="${HOME:-}"
if [ -z "$RUN_HOME" ]; then
  # Look up the user's home without eval.
  if command -v getent >/dev/null 2>&1; then
    RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
  fi
  if [ -z "$RUN_HOME" ] && command -v dscl >/dev/null 2>&1; then
    RUN_HOME="$(dscl . -read "/Users/$RUN_USER" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
  fi
  [ -n "$RUN_HOME" ] || RUN_HOME="/home/$RUN_USER"
fi

# ---------------------------------------------------------------------------
# 3. Configuration
# ---------------------------------------------------------------------------
step "Configuration"

valid_port() { case "$1" in ''|*[!0-9]*) return 1 ;; esac; [ "$1" -ge 1 ] && [ "$1" -le 65535 ]; }
valid_time() {
  printf '%s' "$1" | grep -Eq '^([01]?[0-9]|2[0-3]):[0-5][0-9]$'
}

# Existing values (used as defaults when re-running).
existing_value() {
  # existing_value <section> <key>
  [ -f "$CONFIG" ] || return 0
  "$PYTHON_BIN" - "$CONFIG" "$1" "$2" <<'PY' 2>/dev/null || true
import sys, tomllib
try:
    with open(sys.argv[1], "rb") as f:
        cfg = tomllib.load(f)
except Exception:
    sys.exit(0)
v = cfg.get(sys.argv[2], {}).get(sys.argv[3])
if isinstance(v, list):
    print(",".join(str(x) for x in v))
elif v is not None:
    print(v)
PY
}

WRITE_CONFIG=1
if [ -f "$CONFIG" ]; then
  info "An existing config.toml was found: $CONFIG"
  if [ "$OVERWRITE_CONFIG" -eq 1 ]; then
    info "  --overwrite-config given: it will be backed up to config.toml.bak and replaced."
  elif [ "$DRY_RUN" -eq 1 ]; then
    info "  (dry run) it will be left untouched; a preview is written to the render directory."
    WRITE_CONFIG=0
  elif confirm "Replace it? (a backup is saved as config.toml.bak first; default: keep it)" n; then
    :
  else
    WRITE_CONFIG=0
    info "  Keeping the existing config.toml."
  fi
fi

ROOTS=()
add_roots() {
  # split on commas, colons, or newlines
  local IFS=',:'
  local r
  for r in $1; do
    r="$(printf '%s' "$r" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
    [ -n "$r" ] || continue
    r="$(expand_home "$r")"
    case "$r" in
      /*) ;;
      *) r="$(pwd)/$r" ;;
    esac
    # strip trailing slash (except root)
    while [ "${#r}" -gt 1 ] && [ "${r%/}" != "$r" ]; do r="${r%/}"; done
    ROOTS+=("$r")
  done
}

if [ "$WRITE_CONFIG" -eq 1 ] || [ "$DRY_RUN" -eq 1 ]; then
  if [ -n "$ROOTS_ARG" ]; then
    add_roots "$ROOTS_ARG"
  else
    DEF_ROOTS="$(existing_value scan roots)"
    if [ "$INTERACTIVE" -eq 1 ]; then
      info "Media root folders: the folders to scan (local disks or mounted network shares)."
      while :; do
        ans="$(ask "  Media root folder" "")"
        if [ -z "$ans" ]; then
          if [ "${#ROOTS[@]}" -gt 0 ]; then break; fi
          if [ -n "$DEF_ROOTS" ]; then add_roots "$DEF_ROOTS"; break; fi
          warn "Please enter at least one folder."
          continue
        fi
        add_roots "$ans"
        confirm "  Add another media root?" n || break
      done
    elif [ -n "$DEF_ROOTS" ]; then
      add_roots "$DEF_ROOTS"
    elif [ "$DRY_RUN" -eq 1 ]; then
      warn "No --roots given; dry run uses the example roots from config.toml.example."
      add_roots "/mnt/media/Movies,/mnt/media/TV"
    else
      die "no media roots given. Re-run interactively or pass --roots /path/one,/path/two"
    fi
  fi
  [ "${#ROOTS[@]}" -gt 0 ] || die "at least one media root is required"

  for r in "${ROOTS[@]}"; do
    if [ -d "$r" ]; then
      ok "media root: $r"
    else
      warn "media root does not exist (yet?): $r"
    fi
  done

  DEF_STAGING="$(existing_value encode staging_dir)"
  [ -n "$DEF_STAGING" ] || DEF_STAGING="$REPO_DIR/work"
  if [ -n "$STAGING_ARG" ]; then
    STAGING="$(expand_home "$STAGING_ARG")"
  else
    STAGING="$(expand_home "$(ask "Staging directory (local disk, not a network share)" "$DEF_STAGING")")"
  fi
  case "$STAGING" in /*) ;; *) STAGING="$REPO_DIR/$STAGING" ;; esac

  DEF_PORT="$(existing_value web port)"
  valid_port "${DEF_PORT:-x}" || DEF_PORT=8090
  if [ -n "$PORT_ARG" ]; then PORT="$PORT_ARG"; else PORT="$(ask "Dashboard port" "$DEF_PORT")"; fi
  valid_port "$PORT" || die "invalid port: $PORT (must be 1-65535)"

  if [ -n "$SCAN_TIME_ARG" ]; then SCAN_TIME="$SCAN_TIME_ARG"; else SCAN_TIME="$(ask "Daily scan time (24-hour HH:MM)" "03:00")"; fi
  valid_time "$SCAN_TIME" || die "invalid scan time: $SCAN_TIME (use HH:MM, e.g. 03:00)"
  SCAN_HOUR="${SCAN_TIME%%:*}"
  SCAN_MIN="${SCAN_TIME##*:}"
  SCAN_HOUR=$((10#$SCAN_HOUR))
  SCAN_MIN=$((10#$SCAN_MIN))
else
  # Keep existing config; read port from it for the summary.
  PORT="$(existing_value web port)"
  valid_port "${PORT:-x}" || PORT=8090
  STAGING="$(existing_value encode staging_dir)"
  SCAN_HOUR=3
  SCAN_MIN=0
  if [ -n "$SCAN_TIME_ARG" ]; then
    valid_time "$SCAN_TIME_ARG" || die "invalid scan time: $SCAN_TIME_ARG"
    SCAN_HOUR=$((10#${SCAN_TIME_ARG%%:*}))
    SCAN_MIN=$((10#${SCAN_TIME_ARG##*:}))
  fi
fi

# generate_config <output-path>
generate_config() {
  VD_DB="$REPO_DIR/vd.db" VD_FFMPEG="$FFMPEG_BIN" VD_FFPROBE="$FFPROBE_BIN" \
  VD_STAGING="$STAGING" VD_PORT="$PORT" \
  "$PYTHON_BIN" - "$EXAMPLE_CONFIG" "$1" "${ROOTS[@]}" <<'PY'
import json, os, re, sys

src, dst, roots = sys.argv[1], sys.argv[2], sys.argv[3:]
with open(src, encoding="utf-8") as f:
    lines = f.read().splitlines(keepends=True)

def tstr(s):
    # JSON string escaping is valid for TOML basic strings.
    return json.dumps(s, ensure_ascii=False)

section = None
out = []
i = 0
replaced = set()
while i < len(lines):
    line = lines[i]
    m = re.match(r"\s*\[([^\]]+)\]", line)
    if m:
        section = m.group(1).strip()
        out.append(line)
        i += 1
        continue
    key = None
    km = re.match(r"\s*([A-Za-z0-9_]+)\s*=", line)
    if km:
        key = km.group(1)
    if section == "scan" and key == "roots":
        # Replace the whole (possibly multi-line) array.
        depth = line.count("[") - line.count("]") - (1 if line.lstrip().startswith("[") else 0)
        while depth > 0 and i + 1 < len(lines):
            i += 1
            depth += lines[i].count("[") - lines[i].count("]")
        out.append("roots = [\n")
        for r in roots:
            out.append("  %s,\n" % tstr(r))
        out.append("]\n")
        replaced.add("roots")
        i += 1
        continue
    simple = {
        ("paths", "db"): os.environ["VD_DB"],
        ("paths", "ffmpeg"): os.environ["VD_FFMPEG"],
        ("paths", "ffprobe"): os.environ["VD_FFPROBE"],
        ("encode", "staging_dir"): os.environ["VD_STAGING"],
    }
    if (section, key) in simple and key is not None:
        # Keep any trailing inline comment.
        comment = ""
        cm = re.search(r'\s+(#.*)$', line.rstrip("\n"))
        if cm:
            comment = "  " + cm.group(1)
        out.append("%s = %s%s\n" % (key, tstr(simple[(section, key)]), comment))
        replaced.add(key)
        i += 1
        continue
    if section == "web" and key == "port":
        comment = ""
        cm = re.search(r'\s+(#.*)$', line.rstrip("\n"))
        if cm:
            comment = "  " + cm.group(1)
        out.append("port = %d%s\n" % (int(os.environ["VD_PORT"]), comment))
        replaced.add("port")
        i += 1
        continue
    out.append(line)
    i += 1

missing = {"roots", "db", "ffmpeg", "ffprobe", "staging_dir", "port"} - replaced
if missing:
    sys.exit("config.toml.example is missing expected keys: " + ", ".join(sorted(missing)))

text = "".join(out)
import tomllib
cfg = tomllib.loads(text)
assert cfg["scan"]["roots"] == roots, "roots mismatch"
with open(dst, "w", encoding="utf-8") as f:
    f.write(text)
PY
}

mkdir -p "$GEN_DIR"
PREVIEW_CONFIG="$GEN_DIR/config.toml.preview"

if [ "$WRITE_CONFIG" -eq 1 ] || [ "$DRY_RUN" -eq 1 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    generate_config "$PREVIEW_CONFIG"
    ok "(dry run) config preview written to $PREVIEW_CONFIG (config.toml not touched)"
  else
    TMP_CFG="$(mktemp "$REPO_DIR/.config.toml.new.XXXXXX")"
    generate_config "$TMP_CFG"
    if [ -f "$CONFIG" ]; then
      cp -p "$CONFIG" "$CONFIG.bak"
      ok "backed up existing config to $CONFIG.bak"
    fi
    chmod 644 "$TMP_CFG"
    mv "$TMP_CFG" "$CONFIG"
    ok "wrote $CONFIG"
  fi
  info "  media roots: ${ROOTS[*]}"
  info "  staging dir: $STAGING"
  info "  dashboard:   port $PORT"
  if [ "$IS_LINUX" -eq 1 ]; then
    printf '  daily scan:  %02d:%02d (set in vd-scan.timer)\n' "$SCAN_HOUR" "$SCAN_MIN"
  else
    printf '  daily scan:  %02d:%02d (set in the scan service plist)\n' "$SCAN_HOUR" "$SCAN_MIN"
  fi
  if [ "$DRY_RUN" -eq 0 ] && [ -n "$STAGING" ]; then
    mkdir -p "$STAGING"
  fi
fi

# ---------------------------------------------------------------------------
# 4. Render launchd plists
# ---------------------------------------------------------------------------
xml_escape() {
  printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'
}

# Quote a path for use inside the /bin/zsh -c command string.
sh_quote() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

# render_plist <service> <user|system> <output-file>
render_plist() {
  local svc="$1" kind="$2" out="$3"
  local label="$LABEL_PREFIX.vd-$svc"
  local args daemon_flag="" username_block="" lifecycle="" schedule=""
  [ "$svc" = "encode" ] && daemon_flag=" --daemon"
  args="$(xml_escape "$(sh_quote "$PYTHON_BIN") -u $(sh_quote "$REPO_DIR/bin/vd-$svc") --config $(sh_quote "$CONFIG")$daemon_flag")"
  if [ "$kind" = "system" ]; then
    username_block="    <key>UserName</key>
    <string>$(xml_escape "$RUN_USER")</string>
"
  fi
  if [ "$svc" = "scan" ]; then
    schedule="    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>$SCAN_HOUR</integer>
        <key>Minute</key>
        <integer>$SCAN_MIN</integer>
    </dict>
"
  else
    lifecycle="    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
"
  fi
  cat > "$out" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$label</string>
$username_block    <key>ProgramArguments</key>
    <array>
        <string>/bin/zsh</string>
        <string>-c</string>
        <string>$args</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>HOME</key>
        <string>$(xml_escape "$RUN_HOME")</string>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    </dict>
    <key>WorkingDirectory</key>
    <string>$(xml_escape "$REPO_DIR")</string>
$lifecycle$schedule    <key>StandardOutPath</key>
    <string>$(xml_escape "$REPO_DIR/$svc.log")</string>
    <key>StandardErrorPath</key>
    <string>$(xml_escape "$REPO_DIR/$svc.err")</string>
    <key>ProcessType</key>
    <string>Background</string>
</dict>
</plist>
EOF
  if command -v plutil >/dev/null 2>&1; then
    plutil -lint "$out" >/dev/null || die "rendered plist failed plutil -lint: $out"
  elif command -v xmllint >/dev/null 2>&1; then
    xmllint --noout "$out" || die "rendered plist is not well-formed XML: $out"
  fi
}

render_mode() {
  local kind="$1" svc
  mkdir -p "$GEN_DIR/$kind"
  for svc in $SERVICES; do
    render_plist "$svc" "$kind" "$GEN_DIR/$kind/$LABEL_PREFIX.vd-$svc.plist"
  done
  ok "rendered $kind plists in $GEN_DIR/$kind/"
}

# ---------------------------------------------------------------------------
# 5. Background service setup
# ---------------------------------------------------------------------------
step "Background services"

print_manual() {
  info "Run these in separate terminals (or with nohup) from $REPO_DIR:"
  info ""
  info "  bin/vd-scan --config config.toml"
  info "  bin/vd-web --config config.toml"
  info "  bin/vd-encode --config config.toml --daemon"
}

SYSTEMD_UNITS="vd-web.service vd-encode.service vd-scan.service vd-scan.timer"
SYSTEMD_ENABLE="vd-web vd-encode vd-scan.timer"

# Escape a value for a systemd unit file (% is a specifier).
sd_escape() { printf '%s' "$1" | sed -e 's/%/%%/g'; }
# Quote one ExecStart argument.
sd_arg() { printf '"%s"' "$(printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/%/%%/g' -e 's/\$/$$/g')"; }

render_systemd_unit() {
  local unit="$1" kind="$2" out="$3"
  local svc type="simple" extra="" lifecycle="" install="" user_line="" wanted="default.target"
  local repo path_env log_lines=""
  repo="$(sd_escape "$REPO_DIR")"
  if [ "$unit" = "vd-scan.timer" ]; then
    cat > "$out" <<EOF
[Unit]
Description=Video Dehydrator 2 daily library scan

[Timer]
OnCalendar=*-*-* $(printf '%02d:%02d:00' "$SCAN_HOUR" "$SCAN_MIN")
Persistent=true
Unit=vd-scan.service

[Install]
WantedBy=timers.target
EOF
    return 0
  fi
  svc="${unit#vd-}"
  svc="${svc%.service}"
  # System units run as root before dropping privileges, so let them log to the
  # journal instead of opening files in a user-writable folder. User units keep files.
  if [ "$kind" != "system" ]; then
    log_lines="StandardOutput=append:$repo/$svc.log
StandardError=append:$repo/$svc.err
"
  fi
  if [ "$kind" = "system" ]; then
    user_line="User=$RUN_USER
"
    wanted="multi-user.target"
  fi
  case "$svc" in
    scan)
      type="oneshot"
      lifecycle="Nice=10"
      ;;
    encode)
      extra=" --daemon"
      lifecycle="Restart=always
RestartSec=10
KillMode=mixed
TimeoutStopSec=60"
      ;;
    *)
      lifecycle="Restart=always
RestartSec=10"
      ;;
  esac
  if [ "$svc" != "scan" ]; then
    install="
[Install]
WantedBy=$wanted
"
  fi
  local d seen=":"
  path_env=""
  for d in "$REPO_DIR/tools" "$(dirname "$PYTHON_BIN")" "$(dirname "$FFMPEG_BIN")" "$RUN_HOME/.local/bin" /usr/local/bin /usr/bin /bin; do
    case "$d" in /*) ;; *) continue ;; esac
    case "$seen" in *":$d:"*) continue ;; esac
    seen="$seen$d:"
    path_env="${path_env:+$path_env:}$d"
  done
  path_env="$(sd_escape "$path_env")"
  cat > "$out" <<EOF
[Unit]
Description=Video Dehydrator 2 $svc
After=network-online.target remote-fs.target
Wants=network-online.target

[Service]
Type=$type
${user_line}WorkingDirectory=$repo
Environment="PATH=$path_env"
Environment=PYTHONUNBUFFERED=1
ExecStart=$(sd_arg "$PYTHON_BIN") -u $(sd_arg "$REPO_DIR/bin/vd-$svc") --config $(sd_arg "$CONFIG")$extra
${log_lines}NoNewPrivileges=true
PrivateTmp=true
$lifecycle
$install
EOF
}

render_systemd_mode() {
  local kind="$1" unit
  mkdir -p "$GEN_DIR/$kind"
  for unit in $SYSTEMD_UNITS; do
    render_systemd_unit "$unit" "$kind" "$GEN_DIR/$kind/$unit"
  done
  ok "rendered $kind systemd units in $GEN_DIR/$kind/"
  if command -v systemd-analyze >/dev/null 2>&1; then
    local vout vflag="--system"
    [ "$kind" = "user" ] && vflag="--user"
    if vout="$(cd "$GEN_DIR/$kind" && systemd-analyze "$vflag" verify ./vd-web.service ./vd-encode.service ./vd-scan.service ./vd-scan.timer 2>&1)"; then
      ok "systemd-analyze verify passed for the $kind units"
    else
      warn "systemd-analyze verify reported: $vout"
    fi
  fi
}

linux_services() {
  local user_dir="${XDG_CONFIG_HOME:-$RUN_HOME/.config}/systemd/user"
  local unit choice linger cmds=""
  if ! command -v systemctl >/dev/null 2>&1 && [ "$DRY_RUN" -eq 0 ]; then
    warn "systemd (systemctl) was not found on this host. Skipping service setup."
    print_manual
    return 0
  fi
  if [ -z "$MODE" ]; then
    if [ "$INTERACTIVE" -eq 1 ]; then
      info "How should Video Dehydrator run in the background?"
      info ""
      info "  1) Run as current user (Requires login / systemd linger)"
      info "     systemd user units in ~/.config/systemd/user. No sudo. Runs while you are logged in,"
      info "     or always if systemd linger is enabled for your user."
      info "  2) Run as system service (Requires privileged installation)"
      info "     systemd system units in /etc/systemd/system, running as $RUN_USER. Uses sudo. Starts at boot."
      info "  3) Skip service setup (run manually in foreground)"
      info ""
      while :; do
        choice="$(ask "Choose 1, 2, or 3" "3")"
        case "$choice" in
          1) MODE=user; break ;;
          2) MODE=system; break ;;
          3) MODE=manual; break ;;
          *) warn "Please enter 1, 2, or 3." ;;
        esac
      done
    elif [ "$DRY_RUN" -eq 1 ]; then
      MODE=both
    else
      MODE=manual
      info "No --mode given and not running interactively: skipping service setup."
    fi
  fi

  case "$MODE" in
    both)
      render_systemd_mode user
      render_systemd_mode system
      info "(dry run) rendered both service modes; nothing was installed or enabled."
      ;;
    manual)
      info "Skip service setup (run manually in foreground)"
      print_manual
      ;;
    user)
      info "Run as current user (Requires login / systemd linger)"
      render_systemd_mode user
      linger=""
      if command -v loginctl >/dev/null 2>&1; then
        linger="$(loginctl show-user "$RUN_USER" --property=Linger --value 2>/dev/null || true)"
      fi
      if [ "$linger" = "yes" ]; then
        ok "systemd linger is enabled for $RUN_USER; user services keep running after logout."
      else
        warn "systemd linger is not enabled for $RUN_USER; user services stop when you log out."
        info "    To keep them running without a login: sudo loginctl enable-linger $RUN_USER"
      fi
      if [ "$DRY_RUN" -eq 1 ]; then
        info "(dry run) would install into $user_dir and offer:"
        info "  systemctl --user daemon-reload"
        info "  systemctl --user enable --now $SYSTEMD_ENABLE"
        return 0
      fi
      mkdir -p "$user_dir"
      for unit in $SYSTEMD_UNITS; do
        if [ -f "$user_dir/$unit" ] && ! cmp -s "$GEN_DIR/user/$unit" "$user_dir/$unit"; then
          cp -p "$user_dir/$unit" "$user_dir/$unit.bak"
          warn "backed up existing $user_dir/$unit to $unit.bak"
        fi
        run install -m 644 "$GEN_DIR/user/$unit" "$user_dir/$unit"
      done
      if [ "$INTERACTIVE" -eq 1 ] && confirm "Enable and start the user services now (systemctl --user enable --now $SYSTEMD_ENABLE)?" y; then
        run systemctl --user daemon-reload
        run systemctl --user enable --now $SYSTEMD_ENABLE
        ok "systemd user services enabled."
      else
        info "Units are in $user_dir but were not started. To start them:"
        info "  systemctl --user daemon-reload"
        info "  systemctl --user enable --now $SYSTEMD_ENABLE"
      fi
      ;;
    system)
      info "Run as system service (Requires privileged installation)"
      render_systemd_mode system
      for unit in $SYSTEMD_UNITS; do
        cmds="${cmds}  sudo install -m 644 -o root -g root \"$GEN_DIR/system/$unit\" /etc/systemd/system/$unit
"
      done
      cmds="${cmds}  sudo systemctl daemon-reload
  sudo systemctl enable --now $SYSTEMD_ENABLE
"
      if [ "$DRY_RUN" -eq 1 ]; then
        info "(dry run) would offer to install into /etc/systemd/system with sudo:"
        printf '%s' "$cmds"
      elif [ "$INTERACTIVE" -eq 1 ] && confirm "Install into /etc/systemd/system and start now (runs sudo)?" n; then
        for unit in $SYSTEMD_UNITS; do
          run sudo install -m 644 -o root -g root "$GEN_DIR/system/$unit" "/etc/systemd/system/$unit"
        done
        run sudo systemctl daemon-reload
        run sudo systemctl enable --now $SYSTEMD_ENABLE
        ok "systemd system services enabled. They start at boot without a login."
      else
        info "Not installed. To install, run these commands yourself:"
        printf '%s' "$cmds"
      fi
      ;;
  esac
}

if [ "$IS_LINUX" -eq 1 ]; then
linux_services
else
if [ -z "$MODE" ]; then
  if [ "$INTERACTIVE" -eq 1 ]; then
    info "How should Video Dehydrator run in the background?"
    info ""
    info "  1) Run as current user (Requires login)"
    info "     LaunchAgents in ~/Library/LaunchAgents. No sudo. Runs only while you are logged in."
    info "  2) Run as system service (Requires privileged installation)"
    info "     LaunchDaemons in /Library/LaunchDaemons. Uses sudo. Starts at boot, even with no login"
    info "     (good for a headless Mac or a Mac with the lid closed)."
    info "  3) Skip service setup (run manually in foreground)"
    info ""
    while :; do
      choice="$(ask "Choose 1, 2, or 3" "3")"
      case "$choice" in
        1) MODE=user; break ;;
        2) MODE=system; break ;;
        3) MODE=manual; break ;;
        *) warn "Please enter 1, 2, or 3." ;;
      esac
    done
  elif [ "$DRY_RUN" -eq 1 ]; then
    MODE=both
  else
    MODE=manual
    info "No --mode given and not running interactively: skipping service setup."
  fi
fi

UID_NUM="$(id -u)"
if [ "$DRY_RUN" -eq 1 ]; then skip_note="(dry run)"; else skip_note="(non-macOS)"; fi
AGENTS_DIR="$RUN_HOME/Library/LaunchAgents"

case "$MODE" in
  both)
    render_mode user
    render_mode system
    info "(dry run) rendered both service modes; nothing was installed or loaded."
    ;;
  manual)
    info "Skip service setup (run manually in foreground)"
    print_manual
    ;;
  user)
    info "Run as current user (Requires login)"
    render_mode user
    if [ "$DRY_RUN" -eq 1 ] || [ "$IS_MAC" -eq 0 ]; then
      info "${skip_note} would install into $AGENTS_DIR and load with:"
      for svc in $SERVICES; do
        info "  launchctl bootstrap gui/$UID_NUM $AGENTS_DIR/$LABEL_PREFIX.vd-$svc.plist"
      done
    elif [ "$INTERACTIVE" -eq 1 ] && confirm "Install into $AGENTS_DIR and start the services now?" y; then
      mkdir -p "$AGENTS_DIR"
      for svc in $SERVICES; do
        label="$LABEL_PREFIX.vd-$svc"
        dest="$AGENTS_DIR/$label.plist"
        if launchctl print "gui/$UID_NUM/$label" >/dev/null 2>&1; then
          run launchctl bootout "gui/$UID_NUM/$label" || true
        fi
        run install -m 644 "$GEN_DIR/user/$label.plist" "$dest"
        run launchctl bootstrap "gui/$UID_NUM" "$dest"
      done
      ok "LaunchAgents installed. They start automatically each time you log in."
    else
      info "Not installed. To install later:"
      info "  mkdir -p \"$AGENTS_DIR\""
      for svc in $SERVICES; do
        label="$LABEL_PREFIX.vd-$svc"
        info "  install -m 644 \"$GEN_DIR/user/$label.plist\" \"$AGENTS_DIR/$label.plist\""
        info "  launchctl bootstrap gui/$UID_NUM \"$AGENTS_DIR/$label.plist\""
      done
    fi
    ;;
  system)
    info "Run as system service (Requires privileged installation)"
    render_mode system
    SYS_CMDS=""
    for svc in $SERVICES; do
      label="$LABEL_PREFIX.vd-$svc"
      SYS_CMDS="${SYS_CMDS}  sudo launchctl bootout system/$label 2>/dev/null || true
  sudo install -m 644 -o root -g wheel \"$GEN_DIR/system/$label.plist\" /Library/LaunchDaemons/$label.plist
  sudo launchctl bootstrap system /Library/LaunchDaemons/$label.plist
"
    done
    if [ "$DRY_RUN" -eq 1 ] || [ "$IS_MAC" -eq 0 ]; then
      info "${skip_note} would offer to install into /Library/LaunchDaemons with sudo:"
      printf '%s' "$SYS_CMDS"
    elif [ "$INTERACTIVE" -eq 1 ] && confirm "Install into /Library/LaunchDaemons and start now (runs sudo)?" n; then
      for svc in $SERVICES; do
        label="$LABEL_PREFIX.vd-$svc"
        if sudo launchctl print "system/$label" >/dev/null 2>&1; then
          run sudo launchctl bootout "system/$label" || true
        fi
        run sudo install -m 644 -o root -g wheel "$GEN_DIR/system/$label.plist" "/Library/LaunchDaemons/$label.plist"
        run sudo launchctl bootstrap system "/Library/LaunchDaemons/$label.plist"
      done
      ok "LaunchDaemons installed. They start at boot without a login."
    else
      info "Not installed. To install, run these commands yourself:"
      printf '%s' "$SYS_CMDS"
    fi
    ;;
esac
fi

# ---------------------------------------------------------------------------
# 6. Post-install verification
# ---------------------------------------------------------------------------
step "Verification"

CHECK_CONFIG="$CONFIG"
if [ "$DRY_RUN" -eq 1 ] && [ -f "$PREVIEW_CONFIG" ]; then
  CHECK_CONFIG="$PREVIEW_CONFIG"
fi
if [ -f "$CHECK_CONFIG" ]; then
  if (cd "$REPO_DIR" && "$PYTHON_BIN" - "$CHECK_CONFIG" <<'PY'
import sys
sys.path.insert(0, "lib")
from vd.config import load_config, encode_config
cfg = load_config(sys.argv[1])
enc = encode_config(cfg)
roots = cfg.get("scan", {}).get("roots", [])
print("roots=%s staging=%s port=%s" % (roots, enc.get("staging_dir"), cfg.get("web", {}).get("port")))
PY
  ) > "$GEN_DIR/.verify.out" 2>&1; then
    ok "$(basename "$CHECK_CONFIG") parses via lib/vd/config.py: $(cat "$GEN_DIR/.verify.out")"
  else
    fail "$(basename "$CHECK_CONFIG") did not parse: $(cat "$GEN_DIR/.verify.out")"
  fi
  rm -f "$GEN_DIR/.verify.out"
else
  warn "no config.toml found to verify"
fi

for svc in $SERVICES; do
  if [ -x "$REPO_DIR/bin/vd-$svc" ]; then
    ok "bin/vd-$svc is executable"
  else
    warn "bin/vd-$svc is not executable; fix with: chmod +x bin/vd-$svc"
  fi
done

step "Next steps"
if [ "$IS_LINUX" -eq 1 ]; then
  info "  * Make sure $RUN_USER can read (and, for swaps, write) the media roots, and that network"
  info "    shares are mounted before the services start. See docs/OPERATIONS.md."
else
  info "  * If your media is on a network share or in a protected folder, grant Full Disk Access to"
  info "    /bin/zsh and the Python interpreter used by the services (System Settings > Privacy &"
  info "    Security > Full Disk Access). See docs/OPERATIONS.md."
fi
info "  * Try a first scan:  bin/vd-scan --config config.toml"
info "  * Leave rolling auto-queue off until you have checked Preview Auto-Queue in Settings."
info ""
info "  Dashboard: http://localhost:$PORT"
if [ "$DRY_RUN" -eq 1 ]; then
  info ""
  info "(dry run complete: nothing outside $GEN_DIR was changed)"
fi
