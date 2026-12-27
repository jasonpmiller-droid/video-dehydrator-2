#!/usr/bin/env python3
"""Temperature module for vd-web. Reads macOS temperature sensors via smctemp."""
import subprocess
import re
import json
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


if __name__ == "__main__":
    print(json.dumps(get_thermal_sensors(), indent=2))