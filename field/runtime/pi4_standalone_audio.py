"""Bounded, isolated replay of one already-processed Pi4 file. No station writes."""
import csv
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess as sp
import sys
import time
import wave

ROOT = Path(__file__).resolve().parent
LABELS = Path("/var/tmp/juara-bn3.selRhV1n")
DATA = Path("/var/lib/juara-station")
MODEL = ROOT / "expanded.tflite"
UNIT = "juara-ai-worker.service"
EXPECTED = "feb5573c7a5b1373efdde66f83f630e5213cef890f98ad183695655efde142f1"
ATTEMPT = ROOT / "attempted-stream"
SWAP = Path("/proc/sys/vm/swappiness")


def health():
    v = {line.split(":")[0]: int(line.split()[1]) // 1024
         for line in Path("/proc/meminfo").read_text().splitlines()
         if line.startswith(("MemAvailable:", "SwapFree:"))}
    return (float(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000,
            v["MemAvailable"], v["SwapFree"])


def written():
    line = next(s for s in Path("/proc/vmstat").read_text().splitlines() if s.startswith("pswpout "))
    return int(line.split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576


def current_recording():
    for proc in Path("/proc").glob("[0-9]*/comm"):
        try:
            if proc.read_text().strip() == "arecord":
                fn = Path(os.fsdecode((proc.parent / "cmdline").read_bytes().rstrip(b"\x00").split(b"\x00")[-1]))
                if fn.resolve(strict=True).is_relative_to(DATA / "audio_recordings"):
                    return fn
        except OSError:
            continue
    raise RuntimeError("No live recording")


def idle(db):
    return db.execute("SELECT 1 FROM audio_events WHERE status='recorded' AND "
                      "ai_status IN ('pending','retry') LIMIT 1").fetchone() is None


def raw_frames(path):
    from pcm_stream import decoded_chunks
    chunk = bytearray()
    for part in decoded_chunks(path, 32000):
        chunk.extend(part)
        if len(chunk) >= 384000:
            yield bytes(chunk[:384000])
            del chunk[:384000]
    if chunk:
        raise ValueError("Unaligned audio")


def scan(decoded):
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
        groups.setdefault(label, []).append(i)
    for label in ("human", "capuchin", "howler", "Amphibia", "Insecta"):
        if label not in groups:
            raise ValueError("Missing group: " + label)
    groups = {label: np.array(ids) for label, ids in groups.items()}
    peaks = {}
    print("loaded", round(time.monotonic() - start, 2), health(), flush=True)
    times = []
    for n in range(100):
        while health()[0] >= 75.4:
            time.sleep(.4)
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
        print("scores", json.dumps([n * 3, round(times[-1], 3),
              [[birds[i], round(float(values[i]), 5)] for i in top],
              other[k], round(float(values[1121 + k]), 5)]), flush=True)
        if n == 0 or n % 5 == 4:
            print("progress", n + 1, round(time.monotonic() - start, 2),
                  round(float(np.median(times[-10:])), 3), health(), flush=True)
            print("groups", json.dumps(peaks), flush=True)


def check_output(*cmd):
    return sp.check_output(cmd, timeout=8, text=True).strip()


def eligible(db, min_ram=155):
    temp, ram, _ = health()
    return (idle(db) and temp < 71.5 and ram >= min_ram and
            check_output("vcgencmd", "get_throttled") == "throttled=0x0" and
            check_output("systemctl", "is-active", "juara-station") == "active")


def trial(db, source):
    if SWAP.read_text().strip() != "60" or not eligible(db):
        raise SystemExit("Memory policy changed or not ready")
    restore = "juara-swap-rescue-" + str(os.getpid())
    check_output("sudo", "-n", "systemd-run", "--unit=" + restore, "--on-active=495s",
                 "/usr/sbin/sysctl", "-q", "-w", "vm.swappiness=60")
    try:
        check_output("sudo", "-n", "/usr/sbin/sysctl", "-q", "-w", "vm.swappiness=1")
        if SWAP.read_text().strip() != "1":
            raise RuntimeError("Memory policy not applied")
        print("swap policy 1", health(), flush=True)
        isolated_trial(db, source)
    finally:
        if SWAP.read_text().strip() == "1":
            check_output("sudo", "-n", "/usr/sbin/sysctl", "-q", "-w", "vm.swappiness=60")
        print("restored", SWAP.read_text().strip(), flush=True)
        check_output("sudo", "-n", "systemctl", "stop", restore + ".timer")


def isolated_trial(db, source):
    if not eligible(db) or check_output("systemctl", "is-active", UNIT) != "active":
        raise SystemExit("Not idle or no headroom")
    # Arm recovery independent of this process and its SSH session.
    check_output("sudo", "-n", "systemd-run", "--unit=juara-sd-rescue-" + str(os.getpid()),
                 "--on-active=510s", "/usr/bin/systemctl", "start", UNIT)
    if not idle(db):
        raise SystemExit("New pending work")
    try:
        check_output("sudo", "-n", "systemctl", "stop", UNIT)
        if check_output("systemctl", "show", UNIT, "-p", "MainPID", "--value") != "0":
            raise SystemExit("Old worker still running")
        for _ in range(12):
            if not idle(db):
                raise SystemExit("Recording completed during handoff")
            if eligible(db, min_ram=210):
                break
            time.sleep(1)
        else:
            raise SystemExit("No headroom")
        deadline = time.monotonic() + 155
        print("cooling until next file", health(), flush=True)
        while idle(db):
            if time.monotonic() >= deadline:
                raise SystemExit("No fresh recording")
            time.sleep(.5)
        def pending():
            return db.execute("SELECT path FROM audio_events WHERE status='recorded' AND "
                              "ai_status IN ('pending','retry')").fetchall()
        queue = pending()
        if len(queue) != 1 or Path(queue[0][0]) != source:
            raise ValueError("Unexpected queue")
        for _ in range(20):
            try:
                recording = current_recording()
                if recording != source:
                    break
            except RuntimeError:
                pass
            time.sleep(.5)
        else:
            raise RuntimeError("Recorder did not start")
        if health()[1] < 210 or health()[0] > 72:
            raise SystemExit("No headroom for inference")
        with ATTEMPT.open("x") as flag:
            flag.write(str(time.time()))
        initial = health()
        size = recording.stat().st_size
        base = written()
        print("isolated", initial, recording.name, flush=True)
        start = time.monotonic()
        last_growth = start
        peak, floor = initial[:2]
        with source.open("rb") as wav:
            p = sp.Popen([sys.executable, "-u", __file__, "scan", str(source)], stdin=wav, start_new_session=True)
        try:
            while p.poll() is None:
                temp, ram, swap = health()
                peak, floor = max(temp, peak), min(ram, floor)
                elapsed = time.monotonic() - start
                new_size = recording.stat().st_size
                if new_size > size:
                    last_growth, size = time.monotonic(), new_size
                stalled = time.monotonic() - last_growth
                if (temp >= 78.5 or ram < 100 or swap < initial[2] - 40 or
                        written() - base >= 40 or stalled > 1.45 or
                        elapsed >= 287 or pending() != queue):
                    print("guard stopped", round(elapsed, 2), health(), "stall", round(stalled, 2),
                          "written", round(written()-base, 1), "same_queue", pending()==queue, flush=True)
                    break
                time.sleep(.15)
        finally:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
            p.wait(timeout=5)
            print("finished", p.returncode, "peak_C", peak, "lowest_MiB", floor,
                  "elapsed", round(time.monotonic() - start, 2), "swap_MiB", round(written()-base, 1), flush=True)
    finally:
        check_output("sudo", "-n", "systemctl", "start", UNIT)
        print("regular worker", check_output("systemctl", "is-active", UNIT), flush=True)
        check_output("sudo", "-n", "systemctl", "stop", "juara-sd-rescue-" + str(os.getpid()) + ".timer")


def main():
    if ATTEMPT.exists():
        raise SystemExit("Trial already ran")
    db = sqlite3.connect(f"file:{DATA}/state/station.sqlite3?mode=ro", uri=True, timeout=2)
    with MODEL.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != EXPECTED:
            raise ValueError("Wrong model")
    deadline = time.monotonic() + 370
    print("waiting for cool gap", flush=True)
    while time.monotonic() < deadline:
        if eligible(db):
            source = current_recording()
            size = source.stat().st_size
            if 160 * 96000 < size < 289 * 96000:
                return trial(db, source)
        time.sleep(3)
    raise SystemExit("Trial deferred")


if __name__ == "__main__":
    if os.uname().nodename != "juara2026pi4" or os.getuid() == 0:
        raise SystemExit("Pi4 station user only")
    if len(sys.argv) == 3 and sys.argv[1] == "scan" and not sys.stdin.isatty() and ATTEMPT.exists():
        from juara_station.acoustic_indices import calculate_acoustic_indices
        source = Path(sys.argv[2])
        with wave.open(str(source)) as wav:
            if (wav.getframerate(), wav.getnframes(), wav.getsampwidth(), wav.getnchannels()) != (48000,14400000,2,1):
                raise ValueError("Incomplete source")
        started = time.monotonic()
        a = calculate_acoustic_indices(source, batch_frames=128)
        print("indices", round(time.monotonic()-started, 2), a.acoustic_duration_s,
              a.acoustic_aci, a.acoustic_adi, a.acoustic_ndsi, a.acoustic_index_error, flush=True)
        if a.acoustic_index_error or a.acoustic_duration_s != 300:
            raise ValueError("Incomplete indices")
        chunks = raw_frames(source)
        scan(chunks)
        if next(chunks, None) is not None:
            raise ValueError("Unexpected trailing data")
    elif not sys.argv[1:]:
        main()
