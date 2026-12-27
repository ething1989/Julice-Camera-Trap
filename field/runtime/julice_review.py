"""Short, encrypted review samples. No microphone, database, or plaintext temp files."""
from datetime import timezone
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import wave
import zipfile

CERT = b"""-----BEGIN CERTIFICATE-----
MIIDvDCCAiSgAwIBAgIUM4hGe8DHN8O0u+/tpC8IFqRIYEIwDQYJKoZIhvcNAQEL
BQAwGDEWMBQGA1UEAwwNSnVsaWNlIHJldmlldzAeFw0yNjEyMjYxODEwMDNaFw0z
NjEyMjQxODEwMDNaMBgxFjAUBgNVBAMMDUp1bGljZSByZXZpZXcwggGiMA0GCSqG
SIb3DQEBAQUAA4IBjwAwggGKAoIBgQC1cxQdcljooJGCttuUQrDgTbVvJ6brqFQi
ltYAp1+xI5nAKrMLZolPJPQcH8sdVQtjychVlTqzTpCLtfsyLj4Vl+QGQtXK3kLy
CTVOr3gFeNVJ7WARswchXI33ndxlPldhh4lNugG5klnFKK5NvoJ5eT6XiDuGcUbh
38VEsDAIaV95X52auPKQos+QHMnwcasOdvwSNSgSp8UPyEmKMpZWUyVZ2uc/IrlW
xSlQqu1dMAYH+Qfxb6/Hm1bu7lH2z/eyeYUcs5I3Qlaw5/zPRyO7Q14bkPKFdkNw
O7O4+TtNGH0go6bFM9/hx5gnSzY7v5B5cDBH5wIFVgFZDYB9bXRIbpoYGL40JvW0
cS/2fNYOhXiR9lGz8ABtPCVo7HlEmjGdrsvzEawdrjzzOoKgspoJ/k1Yh/7zR5Mr
QiC+X1Gw1PqQUvwTmJoWNA3gwy3R7uwAP4IPTxPgMwkFPFB0tGgS0ad1nXpereO5
upsDD2vkzbB7YzpX0ppF+g0F4Jccjf0CAwEAATANBgkqhkiG9w0BAQsFAAOCAYEA
feztfOFONlvJqVLOwt14FciW+rl3PgZIEUZmLumM0WatLdK5PSypSEUfxnvhYaZE
k1QvSoscQP6T+eNV6IKPoswjt3pAzhFBQo7WAwUiO7RlRMBmBbqOKNGZJJ+AlUWY
j+Hx6Vm3tSQPuFPI09byVH01zUr1Aph5R0pIF9hE61wA1l7c61eSEkZhuZsqwt4l
LwdGHzuk2/p2JhtUvDuebc5+j11SBSvc95KVvMgKJpGOl6ZlX9ud4RR6BIpbhPHJ
isjz2N1t/nQ1MFsKeBbx+3jVG26wpefSfAMz5X2kkCFmPGxMUCfey3Brb2b7thyt
QzE8gvg6Pa7HnpcHMH2TBXd7gDwQ5SJZn8wYpkPjfLhT/jIDlohRxivEsJt2lmht
4d+FUdarnHLdcKh32buQx+rgUeUqoBwYSgfUKaIsM3ZiHAzftf6BA1ESJYzIqXjb
0Qv21zI6G72QXqHTxInaDTtJQh3f5FvjpX96etf50x3HTc0r6UJ3fBKicf/afYk8
-----END CERTIFICATE-----
"""
ROOT = Path("/var/lib/juara-station/state/review")
CONFIG = Path("/etc/default/juara-gdrive-sync")
LIMIT = 64  # Bounded diagnostic sample, including already delivered bundles.
RATE = 48000


def select(windows, human):
    # One best example per name, prioritizing lower-ranked alternatives as well.
    peaks = {}
    if len(windows)!=len(human):
        return []
    for i, group in enumerate(windows):
        if not group or not float(human[i]) < .10:
            continue
        for rank,(name,p) in enumerate(group,1):
            if p>=.1 and (name not in peaks or peaks[name][0]<p):
                peaks[name]=(p,i,rank)
    order=sorted(peaks.values(),reverse=True)
    chosen=[]
    for pool in (order, sorted(order,key=lambda x:(x[2]==1,x[0])),order):
        for _,i,_ in pool:
            if i not in chosen:
                chosen.append(i)
                break
        if len(chosen)==2:
            break
    return sorted(chosen)


def pack(stream, layout, stamp, windows, human):
    chosen=select(windows,human)
    if not chosen:
        return None
    out=io.BytesIO()
    meta={"start_utc":stamp,"clips":[]}
    with zipfile.ZipFile(out,"w") as z:
        for i in chosen:
            # Stay inside the same screened 3-second window.
            stream.seek(layout.offset+i*3*RATE*2)
            raw=stream.read(3*RATE*2)
            if len(raw)!=3*RATE*2:
                raise ValueError("Incomplete excerpt")
            wav=io.BytesIO()
            with wave.open(wav,"wb") as f:
                f.setparams((1,2,RATE,0,"NONE","not compressed"))
                f.writeframes(raw)
            z.writestr(f"{3*i}.wav",wav.getvalue())
            meta["clips"].append(dict(offset_s=3*i,ranked=windows[i]))
        z.writestr("review.json",json.dumps(meta,allow_nan=False))
    return out.getvalue()


def seal(payload, openssl="/usr/bin/openssl"):
    with tempfile.TemporaryDirectory() as d:
        cert=Path(d)/"recipient.pem"
        cert.write_bytes(CERT)
        sealed=subprocess.run([openssl,"cms","-encrypt","-binary","-outform","DER",
            "-aes-256-gcm","-recip",str(cert),"-keyopt","rsa_padding_mode:oaep",
            "-keyopt","rsa_oaep_md:sha256"],input=payload,capture_output=True,
            check=True,timeout=8).stdout
    if not len(payload)<len(sealed)<700000:
        raise ValueError("Encryption failed")
    return sealed


def save(path, period, windows, human):
    from pi4_partial_resilience import inspect_pcm
    if socket.gethostname()!="julice-pi5" or human is None or not windows:
        return
    ROOT.mkdir(mode=0o700,exist_ok=True)
    stamp=period.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest=ROOT/("J5-"+stamp+".cms")
    if (dest.exists() or dest.with_suffix(".ok").exists() or
            sum(p.suffix in (".ok",".cms") for p in ROOT.iterdir())>=LIMIT or
            shutil.disk_usage(ROOT).free<4*1024**3):
        return
    with path.open("rb") as stream:
        layout=inspect_pcm(stream,os.fstat(stream.fileno()).st_size)
        if layout.windows!=len(windows):
            return
        payload=pack(stream,layout,stamp,windows,human)
    if payload:
        tmp=dest.with_suffix(".part")
        with tmp.open("wb") as f:
            f.write(seal(payload))
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(dest)


def target():
    config={}
    for line in CONFIG.read_text().splitlines():
        k,_,v=line.partition("=")
        if k in ("JUARA_GDRIVE_REMOTE","JUARA_GDRIVE_DIR"):
            config[k]=v.strip().strip(chr(34)+chr(39))
    remote=config["JUARA_GDRIVE_REMOTE"]
    folder=config["JUARA_GDRIVE_DIR"].strip("/")
    if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]*",remote) or not folder or
            ":" in folder or ".." in folder.split("/")):
        raise ValueError("Invalid Drive settings")
    return remote+":"+folder+"/Julice encrypted review"


def sync(folder, remote, run=subprocess.run):
    limit=time.monotonic()+42
    def command(*args):
        return run(["rclone",*args,"--retries","1","--low-level-retries","1",
                    "--contimeout","5s","--timeout","10s","--tpslimit","1",
                    "--transfers","1","--checkers","1"],capture_output=True,check=True,
                   timeout=max(1,limit-time.monotonic())).stdout
    with tempfile.TemporaryDirectory(dir=folder) as d:
        expected={}
        for path in sorted(folder.glob("J5-*.cms")):
            if (not re.fullmatch(r"J5-\d{8}T\d{6}Z\.cms",path.name)
                    or path.is_symlink() or not path.is_file()):
                continue
            os.link(path,Path(d)/path.name)
            data=path.read_bytes()
            expected[path.name]=(len(data),hashlib.md5(data).hexdigest())
            if len(expected)>=3:
                break
        if not expected:
            return
        command("copy",d,remote,"--checksum","--max-duration","29s")
        listing=json.loads(command("lsjson",remote,"--files-only","--hash-type","MD5",
                                   "--no-modtime","--no-mimetype"))
        for name,want in expected.items():
            found=[(r["Size"],r.get("Hashes",{}).get("md5")) for r in listing if r["Path"]==name]
            if found==[want]:
                p=folder/name
                p.with_suffix(".ok").write_text(want[1])
                p.unlink()


def loop(release):
    import fcntl
    from julice_report_retry import ACCEPTED, route
    time.sleep(60)
    while True:
        delay=30
        try:
            if (390<=time.monotonic()%600<=520 and ACCEPTED.read_text().strip()==release
                    and route() and any(ROOT.glob("J5-*.cms"))):
                with open("/run/julice-radio.lock") as lock:
                    fcntl.flock(lock,fcntl.LOCK_SH|fcntl.LOCK_NB)
                    delay=600
                    sync(ROOT,target())
        except BlockingIOError:
            pass
        except Exception as e:
            logging.warning("Encrypted review deferred: %s",type(e).__name__)
            delay=600
        time.sleep(delay)


def start(release):
    if socket.gethostname()=="julice-pi5" and os.geteuid()!=0:
        threading.Thread(target=loop,args=(release,),daemon=True,name="review-sync").start()
