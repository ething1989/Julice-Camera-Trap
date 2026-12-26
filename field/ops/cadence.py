"""Reject duplicate launches when timers reload or a wall clock jumps."""
import fcntl
from pathlib import Path
import subprocess
import sys
import time

def allowed(now,previous):
    return now-previous >= 600

if __name__=="__main__":
    unit=sys.argv[1]
    if unit not in ("juara-safe-git-update","juara-gdrive-sync"):
        raise SystemExit(255)
    path=Path("/run/julice-"+unit+".attempt")
    with path.open("a+") as f:
        fcntl.flock(f,fcntl.LOCK_EX)
        f.seek(0)
        last=f.read().strip()
        if not last:
            value=subprocess.check_output(["systemctl","show",unit,"-p","ExecMainStartTimestampMonotonic","--value"],
                                         text=True,timeout=4).strip()
            last=float(value)/1e6 if value.isdigit() and int(value)>0 else -601
        now=time.monotonic()
        if not allowed(now,float(last)):
            print("Previous network attempt under 10 minutes ago; deferred.")
            raise SystemExit(1)
        f.seek(0)
        f.truncate()
        f.write(str(now))
