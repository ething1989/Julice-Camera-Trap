"""Offline candidate for the *Pi4* pi4_overnight.py AI worker, not Julice.

Integration patch in run(), immediately after model = trial.load_net():

    Base = StationService
    if not JULICE:
        from pi4_partial_resilience import resilient_service
        from juara_station.pcm_stream import convert
        from juara_station.acoustic_indices import AcousticIndexResult
        Base = resilient_service(
            StationService, model=model, infer=infer, convert=convert,
            indices=calculate_acoustic_indices, index_error=AcousticIndexResult.from_error,
            save_result=save_result, report=report)

    class Overnight(Base):   # instead of class Overnight(StationService)
        ...                  # retain the existing methods and outer fallback guards

Keep the original analyze hook for Julice. On Pi4 this replaces only the AI
backlog path, not capture, probe or deployment scripts. It calls the original
guarded infer directly, never returns an incomplete batch map (the station
would turn missing keys into successful empty results). Use with the reviewed
StationService and pcm_stream.convert(src, rate) API (if deployed separately
beside the overnight script, import convert from pcm_stream instead). The dated trial deadline
and launcher still apply; this module neither starts nor extends the trial.

Only finalized recorded/pending or recorded/retry rows are handled. Leave
unregistered orphan recovery and explicit reboot cleanup to the station.
Regular pending-row recovery must not delete short recordings before analysis.
No repair files: drop <3 s tails, preserve true durations, and suppress indices
on physical truncation. Skipped rows do not acquire detections or coverage.
Existing retention may later remove terminal rows' files. This assumes the
station's single AI worker, not concurrent writers to a finalized recording.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import stat
import struct


RATE = 48_000
WINDOW = RATE * 3
MAX_SAMPLES = RATE * 300
FRAME_BYTES = 32_000 * 3 * 4
HEADER_LIMIT = 64 * 1024


class BadRecording(Exception):
    """Only evidence of a file-local input fault may cause a terminal skip."""


class ChangedRecording(Exception):
    """The file changed under us. Leave it pending, including its original path."""


@dataclass(frozen=True)
class Layout:
    offset: int
    declared: int
    available: int

    @property
    def windows(self):
        return self.available // WINDOW

    @property
    def truncated(self):
        return self.available < self.declared


def inspect_pcm(f, size):
    """Bound header traversal and take the intersection of RIFF, data and EOF."""
    def read(n):
        data = f.read(n)
        if len(data) != n:
            raise BadRecording("short WAV header")
        return data

    if size > MAX_SAMPLES * 2 + HEADER_LIMIT:
        raise BadRecording("oversized recording")
    f.seek(0)
    magic, length, kind = struct.unpack("<4sI4s", read(12))
    if magic != b"RIFF" or kind != b"WAVE":
        raise BadRecording("not a RIFF WAV")
    end = min(size, 8 + length)
    fmt = False
    while f.tell() + 8 <= min(HEADER_LIMIT, end):
        tag, n = struct.unpack("<4sI", read(8))
        pos = f.tell()
        if tag == b"data":
            if not fmt or n > MAX_SAMPLES * 2 or n % 2:
                raise BadRecording("missing format, odd or oversized data chunk")
            available = min(end - pos, n) // 2
            if available < WINDOW:
                raise BadRecording("less than one complete 3 s window")
            return Layout(pos, n // 2, available)
        if pos + n > min(HEADER_LIMIT, end):
            raise BadRecording("bad WAV chunk boundary")
        if tag == b"fmt ":
            if fmt or n < 16 or struct.unpack("<HHIIHH", read(16)) != (
                    1, 1, RATE, 2 * RATE, 2, 16):
                raise BadRecording("expected mono 48 kHz PCM16")
            fmt = True
        f.seek(pos + n + n % 2)
    raise BadRecording("no bounded WAV data chunk")


def _has_signal(f, layout):
    """Reject digital blanks before invoking the model, including a blank usable prefix."""
    f.seek(layout.offset)
    remaining = layout.windows * WINDOW * 2
    while remaining:
        block = f.read(min(65536, remaining))
        if not block:
            raise BadRecording("short PCM read")
        if block.count(0) != len(block):
            return True
        remaining -= len(block)
    return False


class Prefix:
    """The subset of Wave_read used by the station's streaming resampler."""
    def __init__(self, f, layout):
        f.seek(layout.offset)
        self.file = f
        self.total = self.remaining = layout.windows * WINDOW

    def getframerate(self):
        return RATE

    def getnchannels(self):
        return 1

    def getsampwidth(self):
        return 2

    def getnframes(self):
        return self.total

    def readframes(self, count):
        count = min(count, self.remaining, 8192)
        if count < 0:
            raise ValueError("invalid decoder request")
        block = self.file.read(count * 2)
        if len(block) != count * 2:
            raise BadRecording("short PCM read")
        self.remaining -= count
        return block


def frames(source, convert):
    """Never pad or discard unexpected output from an otherwise valid decoder."""
    buf = bytearray()
    left = source.total // WINDOW
    for part in convert(source, 32000):
        if not part or len(part) % 4 or len(part) > 8192 * 4:
            raise RuntimeError("invalid resampler block")
        buf.extend(part)
        if len(buf) >= FRAME_BYTES:
            if not left:
                raise RuntimeError("extra resampler window")
            left -= 1
            yield bytes(buf[:FRAME_BYTES])
            del buf[:FRAME_BYTES]
    if source.remaining or buf or left:
        raise RuntimeError("resampler did not consume an integral prefix")


def _identity(s):
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def _stable(path, before):
    try:
        current = path.stat()
    except FileNotFoundError as e:
        raise ChangedRecording("source disappeared") from e
    if _identity(current) != _identity(before):
        raise ChangedRecording("source changed during analysis")


def _skip(store, row, reason):
    # save_bird_calls([]) marks the event done and erases prior results.
    # Match the pending recording explicitly; never resurrect a replaced row.
    with store.connect() as conn:
        updated = conn.execute(
            """UPDATE audio_events SET ai_status='skipped', error=?, updated_at_utc=?
               WHERE period_start_utc=? AND path IS ? AND status='recorded'
               AND ai_status IN ('pending','retry')""",
            (reason, datetime.now(timezone.utc).isoformat(timespec="seconds"),
             row["period_start_utc"], row["path"]))
        if updated.rowcount != 1:
            raise ChangedRecording("pending row changed")


def resilient_service(base, *, model, infer, convert, indices, index_error, save_result, report):
    """Build the Pi4 base class; non-input errors escape to Overnight's fallback."""
    class Resilient(base):
        def _recover_interrupted_audio_events(self, now, interrupted_status="interrupted_power_loss",
                                              force_current_files=False, system_event=None):
            if force_current_files or system_event is not None:
                return super()._recover_interrupted_audio_events(
                    now, interrupted_status, force_current_files, system_event)
            return set()

        def process_audio_backlog_rows(self, rows):
            changed = set()
            if len(rows) > 2:
                raise RuntimeError("three unprocessed recordings")
            with self._ai_lock:
                if self._cooldown_marker_exists():
                    return changed
                if hasattr(self.speciesnet, "unload"):
                    self.speciesnet.unload()
                for row in rows:
                    if self._cooldown_marker_exists():
                        break
                    period = datetime.fromisoformat(row["period_start_utc"])
                    if period.tzinfo is None or row["status"] != "recorded" or (
                            row["ai_status"] not in ("pending", "retry")):
                        raise RuntimeError("invalid pending event")
                    try:
                        self._bn3_one(row, period)
                    except ChangedRecording as e:
                        report("bn3_deferred", period=period.isoformat(), reason=str(e))
                        continue
                    self.store.refresh_interval_summary(period, self.config.schedule.interval_seconds)
                    changed.add(period.astimezone(self.config.zoneinfo).date())
            return changed

        def _bn3_one(self, row, period):
            path = Path(row["path"] or "")
            before = None
            try:
                if not row["path"]:
                    raise BadRecording("missing recording path")
                try:
                    before = path.stat()
                    if not stat.S_ISREG(before.st_mode):
                        raise BadRecording("not a regular recording")
                    stream = path.open("rb")
                except FileNotFoundError as e:
                    raise BadRecording("missing recording") from e
                with stream:
                    if _identity(os.fstat(stream.fileno())) != _identity(before):
                        raise ChangedRecording("source replaced before analysis")
                    layout = inspect_pcm(stream, before.st_size)
                    if not _has_signal(stream, layout):
                        raise BadRecording("all-zero PCM prefix")
                    source = Prefix(stream, layout)
                    calls, data = infer(model, frames(source, convert), layout.windows,
                                        layout.windows * 3)
                    if source.remaining or data["windows"] != layout.windows:
                        raise RuntimeError("incomplete BN3 result")
            except BadRecording as e:
                if before is not None:
                    _stable(path, before)
                reason = "BN3 input: " + str(e)
                _skip(self.store, row, reason)
                report("bn3_skipped", period=period.isoformat(), file=path.name, reason=reason)
                return

            _stable(path, before)
            if layout.truncated:
                result = index_error("BN3 partial: WAV header exceeds available PCM")
            else:
                result = indices(path, batch_frames=128)
                if result.acoustic_index_error:
                    raise RuntimeError("indices: " + result.acoustic_index_error)
            _stable(path, before)
            with self.store.connect() as conn:
                match = conn.execute(
                    """SELECT 1 FROM audio_events WHERE period_start_utc=? AND path=?
                       AND status='recorded' AND ai_status IN ('pending','retry')""",
                    (row["period_start_utc"], row["path"])).fetchone()
                if not match:
                    raise ChangedRecording("pending row replaced")
                if not save_result(conn, period, path.name, data):
                    raise RuntimeError("nonbird interval mismatch")
            self.store.save_acoustic_indices(period, result)
            self.store.save_bird_calls(period, calls)
            duration = layout.windows * 3
            note = None if duration == 300 else f"BN3 partial: {duration} s analyzed"
            self.store.upsert_audio_event(period, "recorded", row["path"], ai_status="done", error=note)
            report("bn3", period=period.isoformat(), file=path.name, accepted=len(calls),
                   declared_samples=layout.declared, available_samples=layout.available,
                   analyzed_s=duration, partial=bool(note), truncated=layout.truncated, **data)
            try:
                _stable(path, before)
            except ChangedRecording:
                # The result is already committed. Never unlink a replacement.
                report("bn3_cleanup_skipped", period=period.isoformat(), file=path.name)
            else:
                self._delete_audio_after_ai(path)

    return Resilient
