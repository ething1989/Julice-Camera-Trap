"""Snapshot immutable completed rows before USB or rclone reads the daily export."""
import csv
import fcntl
import io
import os
from pathlib import Path
import tempfile

def publish(base):
    csv.field_size_limit(4*1024*1024)
    for src in sorted((base/"state/environment-5min").glob("FIELD5*-????-??-??.csv"),reverse=True):
        prefix=src.name[:-14]
        if prefix not in ("FIELD5-", "FIELD5-global-"):
            continue
        dest=base/"local"/("Julice-"+src.name)
        if dest.exists() and src.stat().st_size==dest.stat().st_size and src.stat().st_mtime_ns<dest.stat().st_mtime_ns:
            continue
        with src.open("rb") as f:
            fcntl.flock(f,fcntl.LOCK_SH)
            data=f.read()
        data=data[:data.rfind(b"\n")+1]
        if not data:continue
        reader=csv.DictReader(io.StringIO(data.decode('utf8')),strict=True)
        expected=248 if prefix=="FIELD5-global-" else 240
        if len(reader.fieldnames)!=expected or "period_start_utc" not in reader.fieldnames:
            raise ValueError(src)
        keys=set()
        for row in reader:
            key=row["period_start_utc"]
            if not key or key in keys or None in row or None in row.values():
                raise ValueError(f"Bad row in {src} at {reader.line_num}")
            keys.add(key)
        if not keys:continue
        if dest.exists():
            old=dest.read_bytes()
            if data==old:continue
            if not data.startswith(old):
                raise ValueError(f"Refusing to lose history from {dest}")
        with tempfile.NamedTemporaryFile(dir=dest.parent,delete=False) as tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name,dest)
        fd=os.open(dest.parent,os.O_DIRECTORY)
        try: os.fsync(fd)
        finally: os.close(fd)
        print(dest,len(keys),max(keys))
if __name__=="__main__":
    publish(Path("/var/lib/juara-station"))
