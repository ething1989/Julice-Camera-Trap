"""One bounded Drive attempt. Files on SD, not an acknowledgement cursor, are the queue."""
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

CSV=re.compile(r"Julice-(?:FIELD5-(?:global-)?)?\d{4}-\d{2}-\d{2}\.csv")
FLAGS=["--retries","1","--low-level-retries","1","--contimeout","6s","--timeout","14s",
       "--tpslimit","1","--checkers","1","--transfers","1","--max-depth","1"]

def inventory(folder):
    result={}
    for file in folder.iterdir():
        if not CSV.fullmatch(file.name) or file.is_symlink() or not file.is_file():
            continue
        with file.open("rb") as f:
            if not f.readline().endswith(b"\n") or not f.readline().endswith(b"\n"):
                continue
            f.seek(-1,2)
            if f.read()!=b"\n":
                raise ValueError("Incomplete snapshot "+file.name)
            f.seek(0)
            result[file.name]=(file.stat().st_size,hashlib.file_digest(f,"md5").hexdigest())
    return result

def check(expected, listing):
    seen={}
    for item in listing:
        name=item["Path"]
        if name not in expected:
            continue
        if name in seen:
            raise ValueError("Duplicate Drive file "+name)
        seen[name]=(item["Size"],item.get("Hashes",{}).get("md5"))
    bad=[name for name,data in expected.items() if seen.get(name)!=data]
    if bad:
        raise ValueError("Unverified: "+", ".join(bad[:8]))

def sync(base,remote,runner=subprocess.run):
    # Exporters use atomic replace. A hard link preserves the version being read.
    deadline=time.monotonic()+78
    def run(*args):
        return runner(["rclone",*args,*FLAGS],timeout=max(1,deadline-time.monotonic()),
                      capture_output=True,check=True).stdout
    with tempfile.TemporaryDirectory(prefix=".julice-drive-",dir=base) as td:
        folder=Path(td)
        for file in base.glob("Julice-*.csv"):
            if CSV.fullmatch(file.name) and not file.is_symlink() and file.is_file():
                os.link(file,folder/file.name)
        expected=inventory(folder)
        if not expected:
            raise ValueError("No complete rows yet")
        for file in folder.iterdir():
            if file.name not in expected:
                file.unlink()
        run("copy",str(folder),remote,"--checksum","--max-duration","50s")
        listing=json.loads(run("lsjson",remote,"--files-only","--hash-type","MD5","--no-modtime","--no-mimetype"))
        check(expected,listing)
        return expected

def main():
    base=Path(os.environ.get("JUARA_LOCAL_ROOT","/var/lib/juara-station/local"))
    target=os.environ["JUARA_GDRIVE_REMOTE"]+":"+os.environ["JUARA_GDRIVE_DIR"]
    log=Path(os.environ.get("JUARA_GDRIVE_LOG","/var/log/juara-gdrive-sync.log"))
    def report(msg):
        print(msg,flush=True)
        with log.open("a") as f:
            print(datetime.now().astimezone().isoformat(timespec="seconds"),msg,file=f)
    with open("/run/julice-radio.lock") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            network=subprocess.check_output(["nmcli","-g","GENERAL.CONNECTION","dev","show","wlan0"],timeout=5,text=True).strip()
            if network not in ("JULICE","NetworkPi"):
                raise ValueError("No uplink profile")
            for stale in base.glob(".julice-drive-*"):
                if stale.is_dir() and not stale.is_symlink() and stale.stat().st_uid==os.getuid():
                    for file in stale.iterdir():
                        if CSV.fullmatch(file.name):
                            file.unlink()
                    stale.rmdir()
            expected=sync(base,target)
            names=sorted(k for k in expected if "global-" in k)
            last=names[-1] if names else ""
            report(f"CSV sync complete: {len(expected)} verified; latest global {last} {expected.get(last,'')}")
        except Exception as exc:
            reason=str(exc)
            if isinstance(exc,subprocess.CalledProcessError):
                reason=f"exit {exc.returncode}: "+",".join(s for s in
                    ("rateLimitExceeded","quota","timeout","invalid_grant","403","401","connection refused")
                    if s.lower() in str(exc.stderr).lower())
            report("sync failed; retry next timer: "+reason[:200])
            return 1
    return 0

if __name__=="__main__":
    sys.exit(main())
