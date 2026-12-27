#!/usr/bin/env python3
"""Telemetry for vd-web: macOS sensors via smctemp/ioreg, Linux via hwmon and nvidia-smi."""
import glob
import os
import shutil
import subprocess
import re
import json
import sys
import time

SMCTEMP = "/opt/homebrew/bin/smctemp"

# Cache for smctemp -l output (it's slow, ~7 seconds)
_smc_cache = {}
_smc_cache_time = 0
_SMC_CACHE_TTL = 30  # seconds

# SMC keys worth showing on the dashboard, in display order.
# Values are float degrees Celsius.
SENSOR_KEYS = [
    ("TD00", "Die P0"), ("TD01", "Die P1"), ("TD02", "Die P2"),
    ("TD03", "Die P3"), ("TD04", "Die P4"),
    ("TD10", "Die E0"), ("TD11", "Die E1"), ("TD12", "Die E2"),
    ("TD13", "Die E3"), ("TD14", "Die E4"),
    ("TD20", "Die A0"), ("TD21", "Die A1"), ("TD22", "Die A2"),
    ("TD23", "Die A3"), ("TD24", "Die A4"),
    ("TDTC", "Die TC"), ("TDTP", "Die TP"), ("TDBP", "Die BP"),
    ("TCHP", "Chip"), ("TMVR", "VRM"),
    ("TB0T", "Battery 0"), ("TB1T", "Battery 1"), ("TB2T", "Battery 2"),
    ("TF2S", "Fan zone"),
]


def _run_smctemp_list():
    """Run smctemp -l and return parsed {key: value} dict. Cached for 30s."""
    global _smc_cache, _smc_cache_time
    now = time.time()
    if _smc_cache and (now - _smc_cache_time) < _SMC_CACHE_TTL:
        return _smc_cache
    try:
        result = subprocess.run([SMCTEMP, "-l"], capture_output=True, text=True, timeout=15)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return _smc_cache  # return stale cache on failure
    sensors = {}
    # Lines look like:   TD00  [flt ]  26.6 (bytes: A1 A4 D4 41)
    for line in result.stdout.splitlines():
        m = re.match(r"\s*(\S+)\s+\[\S+\s*\]\s+([\d.]+)", line)
        if m:
            try:
                sensors[m.group(1)] = float(m.group(2))
            except ValueError:
                pass
    _smc_cache = sensors
    _smc_cache_time = now
    return sensors


def get_cpu_gpu_temps():
    """Get CPU and GPU temps from smctemp -c / -g."""
    if sys.platform.startswith("linux"):
        lin = get_linux_telemetry()
        return {k: lin[k] for k in ("cpu", "gpu") if lin.get(k) is not None}
    temps = {}
    for flag, name in (("-c", "cpu"), ("-g", "gpu")):
        try:
            result = subprocess.run([SMCTEMP, flag], capture_output=True, text=True, timeout=10)
            if result.returncode == 0 and result.stdout.strip():
                temps[name] = float(result.stdout.strip())
        except (subprocess.TimeoutExpired, FileNotFoundError, ValueError):
            pass
    return temps


def get_battery_temps():
    """Get battery temperature from ioreg AppleSmartBattery."""
    try:
        result = subprocess.run(["ioreg", "-r", "-c", "AppleSmartBattery"],
                                capture_output=True, text=True, timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {}
    temps = {}
    # Temperature and VirtualTemperature are reported in centi-degrees Celsius
    matches = re.findall(r'"(Temperature|VirtualTemperature)" = (\d+)', result.stdout)
    for name, val in matches:
        temps[name] = int(val) / 100.0
    return temps


def get_fan_info():
    """Get fan count and min/max RPM from smctemp -l."""
    sensors = _run_smctemp_list()
    fans = {}
    # Count distinct fan indices (F0, F1, ...)
    fan_ids = set()
    for key in sensors:
        m = re.match(r"F(\d+)", key)
        if m:
            fan_ids.add(m.group(1))
    if fan_ids:
        fans["count"] = len(fan_ids)
    # Min/max RPM from F0Mn / F0Mx if present
    if "F0Mn" in sensors:
        fans["min_rpm"] = sensors["F0Mn"]
    if "F0Mx" in sensors:
        fans["max_rpm"] = sensors["F0Mx"]
    return fans


def get_thermal_sensors():
    """Get all available temperature sensors."""
    if sys.platform.startswith("linux"):
        lin = get_linux_telemetry()
        out = {"power_source": lin["power_source"]}
        cg = {k: lin[k] for k in ("cpu", "gpu") if lin.get(k) is not None}
        if cg:
            out["cpu_gpu"] = cg
        if lin["sensors"]:
            out["sensors"] = lin["sensors"]
        for k in ("gpu_watts", "battery_pct"):
            if lin.get(k) is not None:
                out[k] = lin[k]
        return out
    sensors = {}

    # Battery temps from ioreg
    battery = get_battery_temps()
    if battery:
        sensors["battery"] = battery

    # CPU/GPU temps from smctemp -c / -g
    cpu_gpu = get_cpu_gpu_temps()
    if cpu_gpu:
        sensors["cpu_gpu"] = cpu_gpu

    # Die/VRM/battery-zone temps from smctemp -l
    smc = _run_smctemp_list()
    die_temps = []
    for key, label in SENSOR_KEYS:
        if key in smc:
            die_temps.append({"key": key, "label": label, "temp": smc[key]})
    if die_temps:
        sensors["sensors"] = die_temps

    # Fan info
    fans = get_fan_info()
    if fans:
        sensors["fans"] = fans

    return sensors


# ---------------------------------------------------------------------------
# Linux (stdlib only)
# ---------------------------------------------------------------------------
HWMON_ROOT = "/sys/class/hwmon"
POWER_SUPPLY_ROOT = "/sys/class/power_supply"
# CPU sensor drivers in preference order.
CPU_HWMON = ("k10temp", "coretemp", "zenpower", "cpu_thermal", "cpu-thermal", "soc_thermal", "acpitz")
GPU_HWMON = ("amdgpu", "radeon", "nouveau", "i915", "xe")
_LINUX_CACHE: dict = {}
_LINUX_CACHE_TIME = 0.0
_LINUX_CACHE_TTL = 2.0


def _read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def _read_int(path):
    v = _read_text(path)
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def _hwmon_temps(hwmon_root=None):
    """Return {driver: [(label, celsius), ...]} from sysfs hwmon."""
    found = {}
    for d in sorted(glob.glob(os.path.join(hwmon_root or HWMON_ROOT, "hwmon*"))):
        name = _read_text(os.path.join(d, "name"))
        if not name:
            continue
        for inp in sorted(glob.glob(os.path.join(d, "temp*_input"))):
            milli = _read_int(inp)
            if milli is None or not (-40000 < milli < 150000):
                continue
            idx = os.path.basename(inp)[:-len("_input")]
            label = _read_text(os.path.join(d, idx + "_label")) or idx
            found.setdefault(name, []).append((label, round(milli / 1000.0, 1)))
    return found


def _pick_cpu(temps):
    for drv in CPU_HWMON:
        vals = temps.get(drv)
        if not vals:
            continue
        for want in ("Tctl", "Tdie", "Package id 0"):
            for label, c in vals:
                if label == want:
                    return drv, c
        return drv, max(c for _, c in vals)
    return None, None


def _nvidia_smi():
    """Return (max_temp_c, total_watts) across NVIDIA GPUs, or (None, None)."""
    smi = shutil.which("nvidia-smi")
    if not smi:
        return None, None
    try:
        r = subprocess.run([smi, "--query-gpu=temperature.gpu,power.draw",
                            "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None, None
    if r.returncode != 0:
        return None, None
    temps, watts = [], []
    for line in r.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        for raw, bucket in ((parts[0], temps), (parts[1], watts)):
            try:
                bucket.append(float(raw))
            except ValueError:
                pass
    return (max(temps) if temps else None), (round(sum(watts), 2) if watts else None)


def _linux_power(ps_root=None):
    """Return (power_source, battery_pct, external_connected)."""
    root = ps_root or POWER_SUPPLY_ROOT
    bats = sorted(glob.glob(os.path.join(root, "BAT*")))
    bats = [b for b in bats if (_read_text(os.path.join(b, "scope")) or "").lower() != "device"]
    if not bats:
        return "AC", None, True
    caps = [c for c in (_read_int(os.path.join(b, "capacity")) for b in bats) if c is not None]
    pct = round(sum(caps) / len(caps)) if caps else None
    ac = None
    for d in sorted(glob.glob(os.path.join(root, "*"))):
        if (_read_text(os.path.join(d, "type")) or "") in ("Mains", "USB"):
            online = _read_int(os.path.join(d, "online"))
            if online is not None:
                ac = bool(ac) or online == 1
    if ac is None:
        statuses = [(_read_text(os.path.join(b, "status")) or "").lower() for b in bats]
        ac = not any(s == "discharging" for s in statuses)
    return ("AC" if ac else "Battery"), pct, ac


def get_linux_telemetry():
    """CPU/GPU temps, GPU watts and power source on Linux. Briefly cached."""
    global _LINUX_CACHE, _LINUX_CACHE_TIME
    now = time.time()
    if _LINUX_CACHE and (now - _LINUX_CACHE_TIME) < _LINUX_CACHE_TTL:
        return dict(_LINUX_CACHE)
    temps = _hwmon_temps()
    cpu_drv, cpu = _pick_cpu(temps)
    gpu, gpu_watts = _nvidia_smi()
    if gpu is None:
        for drv in GPU_HWMON:
            if temps.get(drv):
                gpu = max(c for _, c in temps[drv])
                break
    source, pct, ac = _linux_power()
    sensors = []
    for drv in (cpu_drv, *GPU_HWMON):
        for label, c in temps.get(drv, []) if drv else []:
            sensors.append({"key": drv, "label": f"{drv} {label}", "temp": c})
    info = {
        "cpu": cpu,
        "cpu_sensor": cpu_drv,
        "gpu": gpu,
        "gpu_watts": gpu_watts,
        "power_source": source,
        "battery_pct": pct,
        "external_connected": ac,
        "sensors": sensors,
    }
    _LINUX_CACHE = info
    _LINUX_CACHE_TIME = now
    return dict(info)


if __name__ == "__main__":
    print(json.dumps(get_thermal_sensors(), indent=2))