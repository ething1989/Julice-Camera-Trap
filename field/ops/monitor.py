"""Read-only five-minute deployment check. No network access or microphone contention."""
from datetime import datetime
from pathlib import Path
import csv
import json
import os
import sqlite3

BASE=Path("/var/lib/juara-station")
STATE=BASE/"state"

def check():
    info={"time":datetime.now().astimezone().isoformat(timespec="seconds"),
          "boot":Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
          "version":Path("/opt/julice-current").resolve().name,
          "temp":int(Path("/sys/class/thermal/thermal_zone0/temp").read_text())/1000,
          "usb_mounted":os.path.ismount("/mnt/juara_usb")}
    for unit in ("juara-station","juara-ai-worker"):
        procs=Path("/sys/fs/cgroup/system.slice",unit+".service","cgroup.procs")
        info[unit]=procs.read_text().split() if procs.exists() else []
    try:
        marker=json.loads((STATE/"global5-probe.json").read_bytes())
        info["probe_ok"]=(str(marker["pid"]) in info["juara-ai-worker"] and marker["labels"]==9788 and
                          info["boot"]==marker["boot"] and len(marker["top5"])==5)
    except (KeyError,ValueError,OSError): info["probe_ok"]=False
    with sqlite3.connect(f"file:{STATE}/station.sqlite3?mode=ro",uri=True,timeout=4) as db:
        info["sensors"]=db.execute("""select max(sampled_at_utc),count(*),count(temperature_c),
          count(humidity_pct),count(pressure_mmhg),count(lux),count(co2_ppm) from sensor_samples
          where sampled_at_utc >= strftime('%Y-%m-%dT%H:%M:%S+00:00','now','-5 minutes')""").fetchone()
        info["audio"]=db.execute("select period_start_utc,status,ai_status from audio_events order by 1 desc limit 1").fetchone()
        info["pending"]=db.execute("select count(*) from audio_events where ai_status in ('pending','retry')").fetchone()[0]
        info["global"]=db.execute("select max(period_start_utc) from field_top5").fetchone()[0]
        info["usb"]=db.execute("select max(verified_utc) from field_usb").fetchone()[0]
    now=datetime.now()
    folder=BASE/"audio_recordings"/now.strftime("%Y-%m-%d")
    for f in sorted(folder.glob("*.wav"),reverse=True):
        try: info["wav"]=[f.name,f.stat().st_size]; break
        except FileNotFoundError: continue
    log=Path("/var/log/juara-gdrive-sync.log")
    if log.exists():
        with log.open("rb") as stream:
            stream.seek(max(0,log.stat().st_size-6000))
            lines=[x for x in stream.read().decode(errors="replace").splitlines()
                   if "CSV sync complete:" in x or "sync failed; retry next timer:" in x]
            if lines: info["drive"]=lines[-1][:190]
    return info

if __name__=="__main__":
    out=STATE/"julice-deployment-check.jsonl"
    if out.exists() and out.stat().st_size>4*1024**2:
        out.replace(out.with_suffix(".previous"))
    data=check()
    with out.open("a") as f:
        print(json.dumps(data,separators=(",",":")),file=f)
    print(data)
