"""Pi4-only offline benchmark. Never acknowledges, modifies or deletes audio jobs."""
import csv
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess as sp
import sys
import time
import wave

from pi4_standalone_audio import (ROOT, LABELS, DATA, EXPECTED, MODEL, current_recording,
                                  health, raw_frames, written)

LOG = ROOT / "quiet-20261223.jsonl"
USB = Path("/sys/bus/usb/devices/1-1.4/power/runtime_status")
STOP = dt.datetime.fromisoformat("2026-12-23T16:59:40-04:00").timestamp()


def record(kind, data):
    with LOG.open("a", encoding="ascii") as f:
        print(json.dumps([round(time.time(), 2), kind, data]), file=f)
        if kind in ("end", "stop"):
            f.flush()
            os.fsync(f.fileno())


def load_net():
    import numpy as np
    from ai_edge_litert.interpreter import Interpreter
    start = time.monotonic()
    net = Interpreter(model_path=str(MODEL), num_threads=1)
    x, = net.get_input_details()
    net.resize_tensor_input(x["index"], [1, 96000])
    net.allocate_tensors()
    y, = [o for o in net.get_output_details() if o["shape"][-1] == 3058]
    with (LABELS / "local.csv").open(encoding="utf-8-sig") as f:
        birds = [r[1] for r in csv.reader(f)]
    with (LABELS / "nonbird.csv").open(encoding="utf-8-sig") as f:
        records = list(csv.reader(f))
        other = [r[2] for r in records]
    if len(birds) != 1121 or len(other) != 1937:
        raise ValueError("Label count")
    groups = {}
    for i, (key, taxon, name) in enumerate(records):
        num = int(key)
        label = {5130:"human",11710:"chainsaw",11714:"engine",11718:"motor_vehicle"}.get(num, taxon)
        if 353 <= num <= 360:
            label = "howler"
        if 1963 <= num <= 1968:
            label = "capuchin"
        if num in (761, 762):
            label = "night_monkey"
        if 1677 <= num <= 1683 or num in (8596, 8597):
            label = "titi"
        groups.setdefault(label, []).append(i)
    for label in ("human", "capuchin", "howler", "night_monkey", "titi", "Amphibia", "Insecta"):
        if label not in groups:
            raise ValueError("Missing group: " + label)
    groups = {label: np.array(ids) for label, ids in groups.items()}
    record("loaded", [round(time.monotonic() - start, 2), health()])
    return net, x, y, birds, other, groups


def scan(model, decoded, deadline):
    import numpy as np
    net, x, y, birds, other, groups = model
    start = time.monotonic()
    peaks = {}
    times = []
    for n in range(100):
        while health()[0] >= 75.4:
            if time.monotonic() >= deadline:
                return
            time.sleep(.4)
        if time.monotonic() >= deadline:
            return
        frame = next(decoded)
        if len(frame) != 96000 * 4:
            raise ValueError("Short read")
        then = time.monotonic()
        net.set_tensor(x["index"], np.frombuffer(frame, "<f4")[None, :])
        net.invoke()
        values = net.get_tensor(y["index"])[0]
        times.append(time.monotonic() - then)
        if not np.isfinite(values).all() or values.min() < 0 or values.max() > 1:
            raise ValueError("Scores out of range")
        top = np.argsort(-values[:1121])[:3]
        k = int(values[1121:].argmax())
        for label, ids in groups.items():
            idx = ids[values[1121:][ids].argmax()]
            score = round(float(values[1121 + idx]), 6)
            if label not in peaks or score > peaks[label][0]:
                peaks[label] = (score, other[idx], n * 3)
        record("scores", [n * 3, round(times[-1], 3),
              [[birds[i], round(float(values[i]), 5)] for i in top],
              other[k], round(float(values[1121 + k]), 5)])
        if n % 10 == 9:
            record("progress", [n+1, round(time.monotonic()-start, 2), round(sum(times), 2), health(), peaks])


def inference():
    import numpy as np
    model = load_net()
    for line in sys.stdin:
        path = Path(line.strip())
        if path.is_symlink() or not path.resolve().is_relative_to(DATA / "audio_recordings"):
            raise ValueError("Bad audio path")
        with wave.open(str(path), "rb") as f:
            if (f.getframerate(), f.getnframes(), f.getsampwidth(), f.getnchannels()) != (48000,14400000,2,1):
                raise ValueError("Not five minutes of mono S16")
        record("start", [path.name, health()])
        scan(model, raw_frames(path), time.monotonic() + min(287, STOP-time.time()-3))
        record("end", [path.name, health()])
        print("done", flush=True)


def read(p):
    try:
        return Path(p).read_text().strip()
    except OSError:
        return "unknown"


def monitor():
    import select
    if LOG.exists() or not 60 < STOP - time.time() < 1900:
        raise RuntimeError("Not the trial window")
    with MODEL.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != EXPECTED:
            raise ValueError("Model mismatch")
    db = sqlite3.connect(f"file:{DATA}/state/station.sqlite3?mode=ro", uri=True, timeout=2)
    seen = set()
    start = time.monotonic()
    base = written()
    next_sample = 0
    recording = current_recording()
    size = recording.stat().st_size
    last_growth = time.monotonic()
    busy = False
    reason = "deadline"
    record("initial", [health(), base, recording.name])
    if health()[1] < 205 or health()[0] >= 73:
        raise RuntimeError("Not enough headroom")
    p = sp.Popen([sys.executable, "-u", __file__, "infer"], stdin=sp.PIPE, stdout=sp.PIPE, text=True)
    try:
        while time.time() < STOP and time.monotonic()-start < 1800:
            now = time.monotonic()
            temp, ram, swap = health()
            if temp >= 78.5 or ram < 100 or written()-base >= 80:
                reason = "resource limit"
                break
            if p.poll() is not None:
                reason = "worker exited"
                break
            newsize = recording.stat().st_size if recording.exists() else 0
            if newsize > size:
                last_growth, size = now, newsize
            if size >= 28800000 or now-last_growth > 1.45:
                try:
                    current = current_recording()
                    if current != recording:
                        recording = current
                        size = current.stat().st_size
                        last_growth = now
                except RuntimeError:
                    pass
                if now-last_growth > (12 if size >= 28800000 else 1.45):
                    reason = "recording stalled"
                    break
            if now >= next_sample:
                last = db.execute("select sampled_at_utc,temperature_c from sensor_samples order by sampled_at_utc desc limit 1").fetchone()
                record("telemetry", [temp, ram, swap, round(written()-base,2), read(USB),
                                    read("/sys/class/rfkill/rfkill0/soft"),
                                    read("/sys/class/hwmon/hwmon1/temp1_input"),
                                    read("/sys/class/hwmon/hwmon2/in0_lcrit_alarm"), last,
                                    recording.name, size, sp.check_output(["vcgencmd","get_throttled"],timeout=5,text=True).strip()])
                next_sample = now + 10
            if busy and select.select([p.stdout], [], [], 0)[0]:
                if p.stdout.readline().strip() != "done":
                    reason = "worker error"
                    break
                busy = False
            if not busy and STOP - time.time() > 42:
                rows = db.execute("select path from audio_events where ai_status='pending' and status='recorded' and julianday(ended_at_utc)>julianday('now','-40 minutes') order by ended_at_utc").fetchall()
                for path, in rows:
                    if path not in seen and Path(path) != recording:
                        seen.add(path)
                        record("source", path)
                        p.stdin.write(path + "\n")
                        p.stdin.flush()
                        busy = True
                        break
            time.sleep(.3 if busy else .6)
    finally:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except sp.TimeoutExpired:
                p.kill()
                p.wait()
        record("stop", [reason, health(), written()-base, round(time.monotonic()-start,2)])
        print("finished", reason, flush=True)


if __name__ == "__main__":
    if os.uname().nodename != "juara2026pi4" or os.getuid() == 0:
        raise SystemExit("Wrong host or user")
    if sys.argv[1:] == ["infer"]:
        inference()
    elif not sys.argv[1:]:
        monitor()
