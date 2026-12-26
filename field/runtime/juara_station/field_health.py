"""Pi4 diagnostic samples. No sensor or microphone access; never mounts USB."""
from datetime import datetime, timezone
from pathlib import Path
import os
import json
import shutil
import sqlite3
import subprocess
import sys
import time

DB = Path("/var/lib/juara-station/state/station.sqlite3")
MIB = 1024 ** 2
HEALTH_COLUMNS = (
    "period_start_utc", "health_samples", "cpu_busy_pct_avg", "cpu_busy_pct_peak", "cpu_iowait_pct_avg",
    "cpu_load_1m_avg", "cpu_temp_c_peak", "cpu_mhz_min", "throttle_flags_or", "uptime_s_last",
    "ram_total_mib", "ram_available_mib_min", "swap_used_mib_peak", "sd_free_mib_min", "sd_total_mib",
    "usb_free_mib_last", "usb_total_mib_last", "usb_last_verified_utc", "usb_snapshot_age_s",
    "audio_pending_peak", "audio_started_utc", "audio_ended_utc", "audio_elapsed_s", "audio_overruns",
    "audio_bit_depth", "ai_done_utc", "ai_lag_s", "sensor_samples", "co2_samples", "pm25_samples",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS field_health (
    stamp TEXT PRIMARY KEY, boot_id TEXT, uptime_s REAL,
    ticks INTEGER, idle INTEGER, wait INTEGER,
    cpu_pct REAL, iowait_pct REAL, load_1 REAL, cpu_c REAL, cpu_mhz REAL, throttle INTEGER,
    ram_total_mib REAL, ram_available_mib REAL, swap_used_mib REAL, sd_free_mib REAL,
    sd_total_mib REAL, audio_pending INTEGER
);
CREATE TABLE IF NOT EXISTS field_usb (
    verified_utc TEXT PRIMARY KEY, free_mib REAL, total_mib REAL
);
"""


def number(path, scale=1):
    try:
        return float(Path(path).read_text()) / scale
    except (OSError, ValueError):
        return None


def counter_delta(old, boot, uptime, total, idle, wait):
    if not old or old[0] != boot or not 0 < uptime - old[1] <= 125:
        return None, None
    elapsed = total - old[2]
    busy = elapsed - (idle - old[3]) - (wait - old[4])
    waiting = wait - old[4]
    if elapsed <= 0 or not 0 <= busy <= elapsed or not 0 <= waiting <= elapsed:
        return None, None
    return 100 * busy / elapsed, 100 * waiting / elapsed


def read_flags():
    try:
        value = subprocess.check_output(["/usr/bin/vcgencmd", "get_throttled"],
                                        timeout=2, text=True, stderr=subprocess.DEVNULL)
        return int(value.split("=")[-1], 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _aggregate(samples):
    if not samples:
        return {}
    def values(key):
        return [s[key] for s in samples if s[key] is not None]

    def stat(key, fn):
        data = values(key)
        return round(fn(data), 3) if data else None

    def mean(data):
        return sum(data) / len(data)

    flags = 0
    for mask in values("throttle"):
        flags |= mask
    return dict(
        health_samples=len(samples), cpu_busy_pct_avg=stat("cpu_pct", mean),
        cpu_busy_pct_peak=stat("cpu_pct", max), cpu_iowait_pct_avg=stat("iowait_pct", mean),
        cpu_load_1m_avg=stat("load_1", mean), cpu_temp_c_peak=stat("cpu_c", max),
        cpu_mhz_min=stat("cpu_mhz", min), throttle_flags_or=hex(flags) if values("throttle") else None,
        uptime_s_last=round(samples[-1]["uptime_s"]), ram_total_mib=stat("ram_total_mib", max),
        ram_available_mib_min=stat("ram_available_mib", min), swap_used_mib_peak=stat("swap_used_mib", max),
        sd_free_mib_min=stat("sd_free_mib", min), sd_total_mib=stat("sd_total_mib", max),
        audio_pending_peak=stat("audio_pending", max),
    )


def interval_diagnostics(conn, rows, seconds):
    from datetime import timedelta

    first, last = rows[0]["period_start_utc"], rows[-1]["period_start_utc"]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    records = {row["period_start_utc"]: row for row in conn.execute(
        "SELECT * FROM audio_events WHERE period_start_utc BETWEEN ? AND ?", (first, last)
    )}
    result = {}
    for row in rows:
        start = row["period_start_utc"]
        end = datetime.fromisoformat(start) + timedelta(seconds=seconds)
        bounds = (start, end.isoformat(timespec="seconds"))
        info = result[start] = {"period_start_utc": start}
        counts = conn.execute("""SELECT count(*),count(co2_ppm),count(pm2_5_ug_m3) FROM sensor_samples
                               WHERE sampled_at_utc>=? AND sampled_at_utc<?""", bounds).fetchone()
        info.update(zip(("sensor_samples", "co2_samples", "pm25_samples"), counts))
        if "field_health" in tables:
            info.update(_aggregate(conn.execute(
                "SELECT * FROM field_health WHERE stamp>=? AND stamp<? ORDER BY stamp", bounds
            ).fetchall()))
        if "field_usb" in tables:
            usb = conn.execute("""SELECT * FROM field_usb WHERE verified_utc<?
                                  ORDER BY verified_utc DESC LIMIT 1""", (bounds[1],)).fetchone()
            if usb:
                age = (end - datetime.fromisoformat(usb["verified_utc"])).total_seconds()
                info.update(usb_free_mib_last=round(usb["free_mib"], 2),
                            usb_total_mib_last=round(usb["total_mib"], 2),
                            usb_last_verified_utc=usb["verified_utc"], usb_snapshot_age_s=int(age))
        audio = records.get(start)
        if not audio or audio["status"] != "recorded":
            continue
        begin, finish = audio["started_at_utc"], audio["ended_at_utc"]
        info.update(audio_started_utc=begin, audio_ended_utc=finish)
        if begin and finish:
            info["audio_elapsed_s"] = (datetime.fromisoformat(finish)-datetime.fromisoformat(begin)).total_seconds()
        if finish and audio["ai_status"] == "done":
            done = audio["updated_at_utc"]
            info.update(ai_done_utc=done, ai_lag_s=(datetime.fromisoformat(done)-datetime.fromisoformat(finish)).total_seconds())
        if audio["raw_json"]:
            try:
                raw = json.loads(audio["raw_json"])
            except (TypeError, ValueError):
                continue
            if isinstance(raw, dict):
                info.update(audio_overruns=raw.get("overruns"), audio_bit_depth=raw.get("bit_depth"))
    return result


def sample(db, stamp, state_dir):
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    uptime = time.clock_gettime(time.CLOCK_BOOTTIME)
    with open("/proc/stat") as f:
        # Guest time is already included in user/nice. I/O wait is not CPU work.
        ticks = [int(v) for v in f.readline().split()[1:9]]
    total, idle, wait = sum(ticks), ticks[3], ticks[4]
    old = db.execute("SELECT boot_id,uptime_s,ticks,idle,wait FROM field_health ORDER BY stamp DESC LIMIT 1").fetchone()
    busy, iowait = counter_delta(old, boot, uptime, total, idle, wait)
    mem = {key: int(value.split()[0]) / 1024
           for key, value in (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())}
    disk = shutil.disk_usage(state_dir)
    pending = db.execute("""SELECT count(*) FROM audio_events WHERE status='recorded'
                            AND ai_status IN ('pending','retry')""").fetchone()[0]
    db.execute("""INSERT OR IGNORE INTO field_health VALUES
                  (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (stamp, boot, uptime, total, idle, wait, busy, iowait, os.getloadavg()[0],
                number("/sys/class/thermal/thermal_zone0/temp", 1000),
                number("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", 1000), read_flags(),
                mem["MemTotal"], mem["MemAvailable"], mem["SwapTotal"] - mem["SwapFree"],
                disk.free / MIB, disk.total / MIB, pending))


def main():
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # mode=rw refuses to create an empty database if the real station path is missing.
    with sqlite3.connect(f"file:{DB}?mode=rw", uri=True, timeout=4) as db:
        db.executescript(SCHEMA)
        if sys.argv[1:2] == ["--usb"]:
            free, total = map(int, sys.argv[2:])
            if not 0 <= free <= total or total <= 0:
                raise ValueError("invalid USB capacity")
            db.execute("INSERT OR IGNORE INTO field_usb VALUES (?,?,?)", (stamp, free / MIB, total / MIB))
        else:
            sample(db, stamp, DB.parent)


if __name__ == "__main__":
    main()
