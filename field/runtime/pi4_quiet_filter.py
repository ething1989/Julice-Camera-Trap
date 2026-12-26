"""Conservative, streaming pre-YAMNet bypass for normalized mono float32 PCM.

Keep one QuietFilter per contiguous stream. True means bypass this group only;
False means run the normal classifier, including on audits and uncertain input.
This is a repeat detector, not a claim that quiet audio contains no calls.
"""
import math

import numpy as np


_SECOND = 16000
_PERIOD = 1600  # 100 ms: integer cycles of both 50 Hz and 60 Hz
_MAX_POWER = 10.0 ** (-72 / 10)  # mean square, relative to full scale 1
_MAX_PEAK = 10.0 ** (-68 / 20)
_LSB = 1.0 / 32768
_WARMUP = 3
_AUDIT = 10


def _tolerance(ref):
    """Set a sample-wise bound from the candidate's mean-square level."""
    power = float(np.einsum("i,i->", ref, ref, dtype=np.float64)) / _PERIOD
    if not power <= _MAX_POWER:
        return None
    low, high = float(ref.min()), float(ref.max())
    if low == high:
        # Digital silence or flat one-code bias: even a single changed sample matters.
        return 0.0 if abs(low) <= _LSB else None
    if max(abs(low), abs(high)) > _MAX_PEAK:
        return None
    # At the level ceiling, no more than -118 dBFS deviation per sample.
    return .005 * math.sqrt(power)


def _hum(ref):
    # Only after three seconds of repeats. No windowing: leakage is evidence
    # against an exactly repeating hum.
    spectrum = np.abs(np.fft.rfft(ref.astype(np.float64))) ** 2
    spectrum[1:-1] *= 2
    spectrum /= spectrum.sum()
    if spectrum[4:13].sum() < .999999:  # 40-120 Hz, including harmonics in band
        return False
    p = spectrum[spectrum > 0]
    entropy = -float(np.sum(p * np.log(p))) / math.log(spectrum.size)
    return entropy <= .16


class QuietFilter:
    """Call skip(parts) in time order on three consecutive 1 s, 16 kHz arrays."""

    def __init__(self):
        self._ref = None
        self._scratch = None
        self._run = 0

    def _reset(self):
        self._ref = None
        self._run = 0
        return False

    def skip(self, parts):
        """Bypass only a confirmed repeat. A mismatch resets the warmup."""
        if (not isinstance(parts, (list, tuple, np.ndarray))
                or (isinstance(parts, np.ndarray) and parts.ndim == 0)
                or len(parts) != 3 or any(
                    not isinstance(x, np.ndarray) or x.shape != (_SECOND,)
                    or x.dtype != np.float32 for x in parts)):
            return self._reset()

        if self._ref is None:
            ref = parts[0][:_PERIOD]
            tolerance = _tolerance(ref)
            if tolerance is None:
                return False
            self._ref = ref.copy()  # Caller may recycle its streaming buffers.
            self._tol = tolerance

        # One pass over all 30 periods, including YAMNet's unused 400-sample
        # tails. Never adapt the reference to a slowly emerging signal.
        if self._tol == 0.0:
            if not all(np.all(x == self._ref[0]) for x in parts):
                return self._reset()
        else:
            if self._scratch is None:
                self._scratch = np.empty((_SECOND // _PERIOD, _PERIOD), np.float32)
            for x in parts:
                np.subtract(x.reshape(self._scratch.shape), self._ref, out=self._scratch)
                if not (-self._tol <= self._scratch.min() and self._scratch.max() <= self._tol):
                    return self._reset()
            if self._run == 0 and not _hum(self._ref):
                return self._reset()

        self._run += 1
        return self._run > _WARMUP and (self._run - _WARMUP) % _AUDIT != 0
