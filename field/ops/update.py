"""Fast-forward a verified Julice field release, never an in-place git pull."""
import fcntl
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess as sp
import tarfile
import tempfile
import time

BASE=Path("/opt/julice-releases")
LINK=Path("/opt/julice-current")
LEGACY=Path("/opt/julice-field-1225")
STATE=Path("/var/lib/juara-station")
REPO=STATE/"git/Julice-Camera-Trap"
ORIGIN="https://github.com/ething1989/Julice-Camera-Trap.git"
MARK=BASE/"accepted"
PENDING=BASE/"in-progress"
USER="juara2026pi5"
PY="/opt/juara-wildlife-station/.venv/bin/python"
ROOT="field/runtime/"
STATION="juara-station"
AI="juara-ai-worker"
ASSETS=("head.json","birds.csv","probe.f32","probe.json","extra.f32")

def as_user(*args,timeout=15,cwd="/"):
    return sp.check_output(["runuser","-u",USER,"--","env","GIT_TERMINAL_PROMPT=0",
        "OPENBLAS_NUM_THREADS=1","OMP_NUM_THREADS=1",*args],timeout=timeout,cwd=cwd)

def git(*args,timeout=15):
    return as_user("git","-C",REPO,*args,timeout=timeout)

def syncdir(path):
    fd=os.open(path,os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)

def store(path,value):
    tmp=path.with_suffix(".next")
    with tmp.open("w") as stream:
        stream.write(value+"\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp,path)
    syncdir(path.parent)

def read_release(blob):
    result={}
    with tarfile.open(fileobj=io.BytesIO(blob),mode="r:") as archive:
        for entry in archive:
            if entry.isdir(): continue
            name=entry.name.removeprefix(ROOT)
            if (not entry.name.startswith(ROOT) or not entry.isreg() or
                not re.fullmatch(r"(?:juara_station/)?[A-Za-z0-9_]+\.py|juara_station/bn3_animals\.csv",name)
                or entry.size>2_000_000 or name in result):
                raise ValueError("Invalid release member")
            data=archive.extractfile(entry).read()
            if name.endswith(".py"): compile(data,name,"exec")
            result[name]=data
    for name in ("pi4_global5.py","pi4_bn3_field.py","pi4_field_gate.py","pi4_field5.py",
                 "juara_station/service.py","juara_station/sensors.py","juara_station/continuous.py"):
        if not result.get(name): raise ValueError("Incomplete release: "+name)
    return result

def stage(revision,files):
    dest=BASE/revision
    with tempfile.TemporaryDirectory(dir=BASE,prefix=".stage-") as work:
        tmp=Path(work)
        tmp.chmod(0o755)
        (tmp/"juara_station").mkdir()
        for name,data in files.items():
            with (tmp/name).open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        for name in ASSETS:
            (tmp/name).symlink_to(BASE/"assets"/name)
        for name in ("expanded.tflite","yamnet-pi4.tflite","nonbird.csv","local.csv","runtime"):
            (tmp/name).symlink_to(LEGACY/name)
        as_user("env",f"PYTHONPATH={tmp}:{tmp}/runtime",PY,"-B","-c","""
from pathlib import Path
from juara_station import cli,service,config,sensors,continuous,nonbird
from ai_edge_litert.interpreter import Interpreter
import pi4_global5,pi4_bn3_field,pi4_field5,pi4_field_gate,pi4_overnight
c=config.load_config('/etc/juara-station.toml')
assert Path(service.__file__).resolve().parent.parent==Path.cwd()
assert c.audio.day==c.audio.night and c.audio.day.sample_rate==48000
assert not c.storage.require_usb and not c.camera.enabled and not c.birdnet.run_in_station_service
assert c.schedule.interval_seconds==300 and len(pi4_field5.COLUMNS+pi4_global5.FIELDS)==248
assert pi4_global5.SIZE==9788 and Path('extra.f32').is_file()
""",timeout=35,cwd=tmp)
        syncdir(tmp/"juara_station")
        syncdir(tmp)
        if dest.exists():
            if any((dest/name).read_bytes()!=data for name,data in files.items()):
                raise RuntimeError("Existing release failed verification")
        else:
            tmp.rename(dest)
            syncdir(BASE)
    return dest

def switch(target):
    tmp=LINK.with_suffix(".next")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(target)
    os.replace(tmp,LINK)
    syncdir(LINK.parent)

def pid(name):
    # D-Bus can stall while a fresh worker faults model weights into memory.
    procs=Path("/sys/fs/cgroup/system.slice",name+".service","cgroup.procs")
    wanted=b"juara_station.cli" if name==STATION else b"/opt/julice-current/pi4_bn3_field.py"
    for proc in procs.read_text().split():
        try:
            cmd=Path("/proc",proc,"cmdline").read_bytes().split(b"\0")
            if wanted in cmd:
                return int(proc)
        except FileNotFoundError:
            continue
    return 0

def health():
    try:
        marker=json.loads((STATE/"state/global5-probe.json").read_bytes())
        return (marker["pid"]==pid(AI)>0 and marker["labels"]==9788 and
                marker["boot"]==Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                and len(marker["top5"])==5 and pid(STATION)>0)
    except (OSError,ValueError,KeyError): return False

def restart(recorder):
    sp.run(["systemctl","restart",*([STATION] if recorder else []),AI],check=True,timeout=65)
    until=time.monotonic()+105
    while time.monotonic()<until:
        if health():
            ids=pid(STATION),pid(AI)
            time.sleep(12)
            if health() and ids==(pid(STATION),pid(AI)): return
        time.sleep(3)
    raise RuntimeError("Live model probe did not pass")

def recover():
    if PENDING.exists():
        pending=json.loads(PENDING.read_bytes())
        if MARK.read_text().strip()!=pending["new"]:
            print("Restoring last accepted release",flush=True)
            switch(Path(pending["previous"]))
            restart(pending["recorder"])
        PENDING.unlink()
        syncdir(BASE)

def update():
    recover()
    old=MARK.read_text().strip()
    if git("remote","get-url","origin").decode().strip()!=ORIGIN: raise ValueError("Unexpected origin")
    # Read the destination ref only after a successful, atomic fetch. Never use stale FETCH_HEAD.
    git("-c","http.lowSpeedLimit=2048","-c","http.lowSpeedTime=10",
        "-c","fetch.fsckObjects=true","fetch","--atomic","--no-tags","--no-auto-gc","origin",
        "refs/heads/main:refs/remotes/origin/main",timeout=30)
    new=git("rev-parse","refs/remotes/origin/main").decode().strip()
    if not all(re.fullmatch("[0-9a-f]{40}",x) for x in (old,new)): raise ValueError("Invalid revision")
    if old==new:
        print("Already verified",old)
        return
    git("merge-base","--is-ancestor",old,new)
    if shutil.disk_usage(BASE).free<512*1024**2: raise ValueError("Insufficient SD space")
    files=read_release(git("archive",new,ROOT))
    dest=stage(new,files)
    previous=LINK.resolve(strict=True)
    modified={k for k,v in files.items() if not (previous/k).is_file() or (previous/k).read_bytes()!=v}
    modified.update(p.relative_to(previous).as_posix() for p in
        [*previous.glob("*.py"),*(previous/"juara_station").glob("*.py")] if p.relative_to(previous).as_posix() not in files)
    recorder=any(k.startswith("juara_station/") for k in modified)
    if not health(): raise RuntimeError("Defer activation until healthy")
    store(PENDING,json.dumps({"new":new,"previous":str(previous),"recorder":recorder}))
    try:
        switch(dest)
        if modified: restart(recorder)
        if not health(): raise RuntimeError("Failed startup")
        store(MARK,new)
    except Exception:
        recover()
        raise
    PENDING.unlink()
    syncdir(BASE)
    print("Verified",new,"changed:",sorted(modified),"recorder restarted:",recorder)

if __name__=="__main__":
    if socket.gethostname()!="julice-pi5" or os.getuid()!=0: raise SystemExit("Not Julice")
    os.umask(0o022)
    with open("/run/juara-station-update.lock","a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        update()
