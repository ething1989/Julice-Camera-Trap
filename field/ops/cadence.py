"""Reject duplicate launches when timers reload or a wall clock jumps."""
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import time

def allowed(now,previous):
    return now-previous >= 600

def delay(now,previous):
    # Timer activation precedes ExecCondition, sometimes by several seconds.
    remaining=600-(now-previous)
    if remaining>8:
        return None
    return max(0,remaining)

def admit(previous,clock=time.monotonic,sleep=time.sleep):
    now=clock()
    wait=delay(now,previous)
    if wait is None:
        return None
    if wait:
        sleep(wait)
        now=clock()
    return now if allowed(now,previous) else None

if __name__=="__main__":
    unit=sys.argv[1]
    if unit not in ("juara-safe-git-update","juara-gdrive-sync"):
        raise SystemExit(255)
    path=Path("/run/julice-"+unit+".attempt")
    saved=Path("/opt/julice-releases")/(unit+".last-attempt")
    with path.open("a+") as f:
        fcntl.flock(f,fcntl.LOCK_EX)
        f.seek(0)
        last=f.read().strip()
        if not last:
            value=subprocess.check_output(["systemctl","show",unit,"-p","ExecMainStartTimestampMonotonic","--value"],
                                         text=True,timeout=4).strip()
            last=float(value)/1e6 if value.isdigit() and int(value)>0 else -601
            if saved.exists() and Path("/run/systemd/timesync/synchronized").exists():
                try:
                    age=time.time()-float(saved.read_text())
                    if 0 <= age < 600:
                        last=max(last,time.monotonic()-age)
                except ValueError:
                    pass
        now=admit(float(last))
        if now is None:
            print("Previous network attempt under 10 minutes ago; deferred.")
            raise SystemExit(1)
        f.seek(0)
        f.truncate()
        f.write(str(now))
        temp=saved.with_suffix(".next")
        temp.write_text(str(time.time()))
        os.replace(temp,saved)
