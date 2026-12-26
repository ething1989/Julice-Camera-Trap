"""Pi4 23 Dec overnight comparison. Run only as the non-root AI worker."""
import datetime as dt
import hashlib
import json
import logging
import os
from pathlib import Path
import signal
import sys
import time
import wave
from dataclasses import replace

ROOT = Path(__file__).resolve().parent
JULICE = ROOT.name == "julice-bn3-1223"
CLI = "/opt/juara-wildlife-station/.venv/bin/juara-station"
CONFIG = "/etc/juara-station.toml"
UNTIL = dt.datetime.fromisoformat("2026-12-24T12:00:00-04:00").timestamp()
OUT = Path("/var/lib/juara-station/state/bn3-overnight-1223.jsonl")
STOP = ROOT / "use-stock"


def report(event, **data):
    with OUT.open("a", encoding="utf8") as f:
        print(json.dumps(dict(utc=dt.datetime.now(dt.timezone.utc).isoformat(),
                              event=event, **data)), file=f)
        f.flush()
        os.fsync(f.fileno())


def fallback(reason):
    print("Switching to stock BirdNET Lite:", reason, flush=True)
    try:
        STOP.touch()
        report("stock", reason=reason)
    finally:
        os.execv(CLI, [CLI, "--config", CONFIG, "ai-worker", "--sleep-seconds", "10"])


def infer(model, frames, expected, duration=None, *, mask=None):
    import numpy as np
    from juara_station.nonbird import MIN_SCORE
    from juara_station.storage import BirdCall, BirdCandidate
    from pi4_standalone_audio import health
    net, x, y, names, other, groups = model
    if mask is not None and len(mask) != expected:
        raise ValueError("Invalid coverage plan")
    start = time.monotonic()
    cool = os.getenv("JUARA_DUSK_COOL") == "1"
    cooling = 0.0
    global5 = len(names) == 9788
    calls, peaks, ranked = [], {}, [None] * expected
    events = {}
    group_for = {int(i): group for group, ids in groups.items() for i in ids}
    high, low = 0, 999
    def collect(n, values):
        if not np.isfinite(values).all() or values.min() < 0 or values.max() > 1:
            raise ValueError("Invalid model scores")
        birds = values[:len(names)]
        if global5:
            # Stable global label order for ties, without sorting all 9,788.
            floor = np.partition(birds,-5)[-5]
            ids = np.flatnonzero(birds>=floor)
            best = ids[np.argsort(-birds[ids],kind="stable")[:5]]
        else:
            best = np.argsort(-birds)[:3]
        ranked[n] = [(names[i], round(float(values[i]), 6)) for i in best]
        if values[best[0]] >= .10:
            calls.append(BirdCall(n*3, min(n*3+3, duration or expected*3), tuple(
                BirdCandidate(names[i], round(float(values[i]), 5))
                for i in best if values[i] >= .05)))
        scores = values[len(names):]
        for k in np.flatnonzero(scores >= MIN_SCORE):
            events.setdefault(group_for[k], []).append((round(float(scores[k]), 6), other[k], n*3))
        for group, ids in groups.items():
            k = ids[scores[ids].argmax()]
            if group not in peaks or scores[k] > peaks[group][0]:
                peaks[group] = (round(float(scores[k]), 6), other[k], n*3)

    batch = []
    def flush():
        if batch:
            scores = net.score([pair for _,pair in batch])
            for (i,_), values in zip(batch, scores, strict=True):
                collect(i, values)
            batch.clear()

    count = 0
    for n, frame in enumerate(frames):
        if n >= expected or len(frame) != 384000:
            raise ValueError("Unexpected audio length")
        count += 1
        if mask is not None and not mask[n]:
            continue
        if os.getenv("JUARA_FIELD_THERMAL") == "1":
            from pi4_thermal import wait_ready
            delay, peak, minimum = wait_ready(health)
            cooling += delay
            high, low = max(high, peak), min(low, minimum)
            elapsed = time.monotonic() - start
            temp = peak
            if elapsed - cooling > 375:
                raise RuntimeError("BN3 active processing guard")
        else:
            elapsed = None
        while elapsed is None:
            temp, ram, _ = health()
            high, low = max(high, temp), min(low, ram)
            elapsed = time.monotonic() - start
            if temp >= 78.5 or ram < 80 or elapsed - cooling > 375 or elapsed > 900:
                raise RuntimeError(f"resource guard: {n} windows, {temp} C, {ram} MiB, {elapsed:.1f}s including {cooling:.1f}s cooling")
            # The station's cooldown counter starts at 75 C. Give each
            # inference enough headroom without changing any hard stop.
            if temp < (72.0 if cool else 75.4):
                break
            before_sleep = time.monotonic()
            time.sleep(.5)
            if cool:
                # Only credit deliberate idle time, never a slow or hung inference.
                credit = min(.5, time.monotonic() - before_sleep)
                cooling += credit
                remaining, _ = signal.getitimer(signal.ITIMER_REAL)
                if remaining > 0:
                    signal.setitimer(signal.ITIMER_REAL, remaining + credit)
            elapsed = None
        if cool and n in (5, 25, 50, 75):
            print(f"BN3 {n}/{expected}, {elapsed:.1f}s incl {cooling:.1f}s cooling, {temp} C", flush=True)
        net.set_tensor(x["index"], np.frombuffer(frame, "<f4")[None, :])
        net.invoke()
        if global5 and hasattr(net, "capture"):
            batch.append((n, net.capture(y["index"])))
            if len(batch) == 16:
                flush()
        else:
            collect(n, net.get_tensor(y["index"])[0])
    if count != expected:
        raise ValueError(f"Only {count} windows")
    flush()
    coverage = {} if mask is None else dict(
        screened_offsets_s=[i*3 for i, keep in enumerate(mask) if not keep],
        inferred_windows=int(sum(mask)))
    if not peaks and mask is not None and not any(mask):
        high,low=None,None
    coverage["top5" if global5 else "top3"] = ranked
    return calls, dict(nonbird_peaks=peaks, nonbird_events=events, **coverage,
                       nonbird_min_score=MIN_SCORE, peak_c=high, min_mib=low,
                       cooling_s=round(cooling, 2), active_s=round(time.monotonic()-start-cooling, 2),
                       seconds=round(time.monotonic()-start, 2), windows=len(ranked))


def clock_bin_frames(path):
    """Julice ends at wall-clock boundaries. Pad only the last, short window."""
    from pcm_stream import decoded_chunks
    buf = bytearray()
    for part in decoded_chunks(path, 32000):
        buf.extend(part)
        while len(buf) >= 384000:
            yield bytes(buf[:384000])
            del buf[:384000]
    if buf:
        yield bytes(buf).ljust(384000, b"\0")


def run():
    from juara_station.service import StationService, calculate_acoustic_indices
    from juara_station.nonbird import save_result
    from juara_station.config import load_config
    from juara_station.paths import resolve_paths
    from pi4_standalone_audio import MODEL, EXPECTED, raw_frames, current_recording, health
    import pi4_quiet_test as trial
    import itertools
    if JULICE:
        sys.path.insert(0, str(ROOT / "runtime"))
        trial.LABELS = ROOT
        from streaming_indices import calculate_acoustic_indices, ACOUSTIC_INDEX_COLUMNS
        from juara_station.acoustic_indices import ACOUSTIC_INDEX_COLUMNS as fields
        if fields != ACOUSTIC_INDEX_COLUMNS:
            raise RuntimeError("Acoustic index columns differ")
    cfg = load_config(CONFIG)
    cfg = replace(cfg, yamnet=replace(cfg.yamnet, enabled=False))
    if cfg.audio.day.sample_rate != 48000 or cfg.audio.night != cfg.audio.day:
        raise RuntimeError("Audio configuration mismatch")
    with MODEL.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != EXPECTED:
            raise RuntimeError("Wrong model")
    trial.record = lambda *args: None
    model = trial.load_net()

    class Overnight(StationService):
        def _save_acoustic_indices(self, period_start, audio_path):
            try:
                indices = calculate_acoustic_indices(audio_path, batch_frames=128)
                self.store.save_acoustic_indices(period_start, indices)
            except Exception as e:
                fallback("indices: " + repr(e))

        def run_ai_worker_once(self, *args, **kwargs):
            if STOP.exists() or time.time() >= UNTIL:
                fallback("trial finished")
            try:
                pending = self.store.pending_audio_events()
                if len(pending) > 2:
                    fallback("three unprocessed recordings")
                if pending:
                    signal.alarm(455)
                return super().run_ai_worker_once(*args, **kwargs)
            except Exception as e:
                fallback("cycle: " + repr(e))
            finally:
                signal.alarm(0)

    def analyze(jobs, output_dir, week, night):
        try:
            results = {}
            for job in jobs:
                with wave.open(str(job.audio_path), "rb") as f:
                    samples = f.getnframes()
                    if f.getframerate() != 48000 or not 1 <= samples <= 14400000:
                        raise ValueError("Use stock for nonstandard file")
                    if not JULICE and samples != 14400000:
                        raise ValueError("Use stock for partial recording")
                print("BN3 start", job.audio_path, health(), flush=True)
                frames = clock_bin_frames if JULICE else raw_frames
                count = (samples + 143999) // 144000
                calls, data = infer(model, frames(job.audio_path), count, samples/48000)
                with worker.store.connect() as conn:
                    if not save_result(conn, job.period_start, job.audio_path.name, data):
                        raise ValueError("Nonbird interval did not match the recording")
                report("bn3", period=job.period_start.isoformat(), file=job.audio_path.name,
                       accepted=len(calls), **data)
                print("BN3 complete", len(calls), data["seconds"], health(), flush=True)
                results[job.period_start] = calls
            return results
        except Exception as e:
            fallback("inference: " + repr(e))

    worker = Overnight(cfg, resolve_paths(cfg.storage), mock=False, ai_only=True)
    worker.birdnet.analyze_audio_batch = analyze
    if "--probe" in sys.argv:
        path = current_recording()
        calls, data = infer(model, itertools.islice(raw_frames(path), 3), 3)
        print("Live probe", path.name, len(calls), data["top3"][0], data["seconds"], health())
        return
    signal.signal(signal.SIGALRM, lambda *_: fallback("cycle timeout"))
    report("started", model="3.0.1", health=health())
    print("BN3 ready", health(), flush=True)
    worker.run_ai_worker_forever(sleep_seconds=5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if "--probe" in sys.argv:
        run()
    else:
        if STOP.exists() or time.time() >= UNTIL:
            fallback("stock selected")
        try:
            run()
        except Exception as exc:
            fallback("startup: " + repr(exc))
