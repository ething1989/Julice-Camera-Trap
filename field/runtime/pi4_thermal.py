"""Throttle the analysis process only, keeping the in-flight recording queued."""
import signal
import time

STOP_C = 72.0
RESUME_C = 68.0


def wait_ready(health):
    elapsed = 0.0
    peak, minimum = 0.0, 99999
    while True:
        c, ram, _ = health()
        peak, minimum = max(c, peak), min(ram, minimum)
        if ram < 80:
            raise RuntimeError(f"resource guard: {ram} MiB")
        if c < STOP_C and (not elapsed or c <= RESUME_C):
            return elapsed, peak, minimum
        if not elapsed:
            print(f"Pausing models at {c} C until {RESUME_C} C; SD recorder independent", flush=True)
        before = time.monotonic()
        time.sleep(1)
        credit = min(1.0, time.monotonic() - before)
        elapsed += credit
        # Credit only intentional thermal sleeps against the native-call watchdog.
        remaining, _ = signal.getitimer(signal.ITIMER_REAL)
        if remaining > 0:
            signal.setitimer(signal.ITIMER_REAL, remaining + credit)
