"""Bounded-memory inference for the station's stock BirdNET 2.4 FP32 model."""
from importlib.util import find_spec
from collections import Counter
import logging
import os
from pathlib import Path
import time
import wave

from .storage import BirdCall, BirdCandidate

RATE = 48000
FRAME = 3 * RATE
LOGGER = logging.getLogger(__name__)


def extra_positions(winners, count):
    """Prioritize boundaries containing less frequent first-pass labels."""
    freq = Counter(winners)
    candidates = []
    for i, (left, right) in enumerate(zip(winners, winners[1:])):
        for shift in (1, 2):
            fraction = shift / 3
            priority = (1 - fraction) / freq[left] + fraction / freq[right]
            second = i * 3 + shift
            # Spread ties over the recording instead of favoring the beginning.
            candidates.append((-priority, (second * 74) % 101, second * RATE))
    for _, _, pos in sorted(candidates)[:count]:
        yield pos


def optional_headroom():
    try:
        temp = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
        ram = next(int(s.split()[1]) for s in Path("/proc/meminfo").read_text().splitlines()
                   if s.startswith("MemAvailable:"))
        return 0 < temp < 74 and ram >= 96 * 1024
    except (OSError, ValueError, StopIteration, IndexError):
        return False


def add_distinct(calls, extras):
    """Keep all baseline calls; don't count the same species twice in overlapping windows."""
    starts = {}
    for c in calls:
        starts.setdefault(c.top_candidate.species, []).append(c.start_seconds)
    for c in sorted(extras, key=lambda c: (-c.top_candidate.confidence, c.start_seconds)):
        seen = starts.setdefault(c.top_candidate.species, [])
        if all(abs(c.start_seconds - s) >= 3 for s in seen):
            calls.append(c)
            seen.append(c.start_seconds)


def frames(stream, step):
    if stream.getnchannels() != 1 or stream.getsampwidth() != 2 or stream.getframerate() != RATE:
        raise ValueError("Expected mono 48 kHz PCM16")
    if not 0 < step <= FRAME or stream.getnframes() < FRAME:
        raise ValueError("Invalid BirdNET window or incomplete clip")
    block = stream.readframes(FRAME)
    pos = 0
    while True:
        if len(block) != FRAME * 2:
            raise EOFError("Truncated BirdNET input")
        yield pos, block
        pos += step
        if pos + FRAME > stream.getnframes():
            return
        block = block[step * 2:] + stream.readframes(step)


class LiteBirdNet:
    def __init__(self, checkpoints=None):
        from ai_edge_litert.interpreter import Interpreter
        import numpy as np

        if checkpoints is None:
            checkpoints = Path(find_spec("birdnet_analyzer").origin).parent / "checkpoints/V2.4"
        self.labels = (checkpoints / "BirdNET_GLOBAL_6K_V2.4_Labels.txt").read_text(
            encoding="utf-8-sig").splitlines()
        self.model = Interpreter(model_path=str(checkpoints / "BirdNET_GLOBAL_6K_V2.4_Model_FP32.tflite"),
                                 num_threads=1)
        self.model.allocate_tensors()
        self.x, = self.model.get_input_details()
        self.y, = self.model.get_output_details()
        if (self.x["shape"].tolist() != [1, FRAME] or self.y["shape"].tolist() != [1, len(self.labels)]
                or self.x["dtype"] != np.float32 or self.y["dtype"] != np.float32):
            raise ValueError("Not the stock BirdNET 2.4 FP32 layout")

    def analyze(self, path, config, night, *, source=None):
        import numpy as np

        allowed = set(Path(config.species_list_path).read_text(encoding="utf-8-sig").splitlines())
        ids = np.array([i for i, name in enumerate(self.labels) if name in allowed], dtype=np.intp)
        if not len(ids) or len(ids) != len(allowed):
            raise ValueError("BirdNET labels and active list differ")
        names = [self.labels[i].partition("_")[2] for i in ids]
        overlap = config.overlap_night if night else config.overlap_day
        sensitivity = config.sensitivity_night if night else config.sensitivity_day
        step = round((3 - overlap) * RATE)
        started = time.monotonic()
        calls, winners = [], []

        def evaluate(pos, block, results):
            pcm = np.frombuffer(block, dtype="<i2").astype(np.float32)
            pcm *= 1 / 32768
            self.model.set_tensor(self.x["index"], pcm.reshape(1, FRAME))
            self.model.invoke()
            logits = self.model.get_tensor(self.y["index"])[0, ids]
            if not np.isfinite(logits).all():
                raise ValueError("Nonfinite scores")
            # BirdNET Analyzer transforms its sensitivity setting into a logit bias.
            scores = 1 / (1 + np.exp(-np.clip(logits + 10 * (sensitivity - 1), -20, 20)))
            winner = int(scores.argmax())
            if float(scores[winner]) >= config.min_confidence:
                candidates = [BirdCandidate(names[i], round(float(scores[i]), 4))
                              for i in np.flatnonzero(scores >= config.candidate_min_confidence)]
                candidates.sort(key=lambda c: (-c.confidence, c.species))
                if candidates and candidates[0].confidence >= config.min_confidence:
                    results.append(BirdCall(pos / RATE, (pos + FRAME) / RATE, tuple(candidates)))
            return winner

        with wave.open(str(path), "rb") as stream:
            for pos, block in frames(stream, step):
                winners.append(evaluate(pos, block, calls))
            setting = os.getenv("JUARA_EXTRA_WINDOWS", "")
            if step == FRAME and source and setting in ("24", "48", "96", "198"):
                extras = []
                before, done = len(calls), 0
                try:
                    recorded = Path(source).stat().st_mtime
                    for pos in extra_positions(winners, int(setting)):
                        if (not 0 <= time.time() - recorded < 245 or time.monotonic() - started >= 135
                                or not optional_headroom()):
                            break
                        stream.setpos(pos)
                        evaluate(pos, stream.readframes(FRAME), extras)
                        done += 1
                    merged = list(calls)
                    add_distinct(merged, extras)
                    added = merged[before:]
                    LOGGER.info("Lite extra file=%s base=%d shifts=%d hits=%d distinct_added=%d extra_suggestions=%s",
                                Path(source).name, before, done, len(extras), len(added),
                                [(c.start_seconds, c.top_candidate.species, c.top_candidate.confidence) for c in added])
                    if os.getenv("JUARA_USE_EXTRA") == "1":
                        calls = merged
                except Exception:
                    LOGGER.exception("Optional BirdNET scan failed; retaining baseline")
        return sorted(calls, key=lambda c: (-c.top_candidate.confidence, c.start_seconds))
