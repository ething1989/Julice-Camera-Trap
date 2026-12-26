"""One ALSA stream across station rows; at most 32 seconds of PCM in RAM."""
from datetime import timedelta
import logging
import os
import queue
import subprocess
import threading
import wave

from .audio import AudioRecorder, RecordingResult
from .storage import utc_now

LOG = logging.getLogger(__name__)
RATE = 48000


class ContinuousRecorder(AudioRecorder):
    continuous = True
    process = None
    disabled = False

    def close(self):
        if self.process is None:
            return
        proc, self.process = self.process, None
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stdout.close()
        proc.stderr.close()

    def _start(self):
        mode = self.config.day
        if self.config.night != mode or (mode.sample_format, mode.channels, mode.sample_rate) != ("S16_LE",1,RATE):
            raise ValueError("Incompatible continuous capture mode")
        device = self.config.device
        self._configure_mixer_once(device)
        command = self._command("-", 0, mode, device)
        command = command[:command.index("-d")] + ["-t","raw"]
        self.chunks = queue.Queue(maxsize=256)
        self.errors = []
        self.started = utc_now()
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.consumed = 0
        self.overruns = 0
        threading.Thread(target=self._drain, args=(self.process,self.chunks), daemon=True).start()
        threading.Thread(target=self._monitor, args=(self.process,self.errors), daemon=True).start()

    @staticmethod
    def _drain(proc, chunks):
        # Read independently of sensor I/O, clock queries and database checkpoints.
        try:
            while True:
                block = proc.stdout.read(RATE//4)
                chunks.put(block, timeout=3)
                if not block:
                    return
        except (queue.Full, OSError, ValueError):
            if proc.poll() is None:
                proc.terminate()

    @staticmethod
    def _monitor(proc, errors):
        try:
            for line in proc.stderr:
                if b"overrun" in line.lower():
                    errors.append(line)
        except (OSError,ValueError):
            return

    def record(self, output_path, duration_seconds, night):
        if self.disabled:
            return super().record(output_path, duration_seconds, night)
        output_path.parent.mkdir(parents=True,exist_ok=True)
        if output_path.exists():
            self.close()
            raise FileExistsError(output_path)
        try:
            if self.process is None:
                self._start()
            begin = self.started + timedelta(seconds=self.consumed/RATE)
            # Predeclare the complete length. On sudden loss of power the
            # worker validates and uses only the whole 3 s windows on disk.
            with output_path.open("xb") as f:
                with wave.open(f, "wb") as w:
                    w.setparams((1,2,RATE,duration_seconds*RATE,"NONE",""))
                    for _ in range(duration_seconds*8):
                        part = self.chunks.get(timeout=10)
                        if len(part)!=RATE//4:
                            raise OSError("short ALSA pipe read")
                        w.writeframesraw(part)
                        self.consumed += len(part)//2
                f.flush()
                os.fsync(f.fileno())
            end = self.started + timedelta(seconds=self.consumed/RATE)
            count = len(self.errors)
            result = RecordingResult(output_path,begin,end,"recorded",
                                     overruns=count-self.overruns,bit_depth=16)
            self.overruns = count
            return result
        except FileExistsError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            self.disabled = True
            LOG.exception("Switching to per-file ALSA capture")
            if output_path.exists() and output_path.stat().st_size >= 44+6*RATE:
                return RecordingResult(output_path,begin,utc_now(),"recorded",error=str(exc),bit_depth=16)
            return super().record(output_path, duration_seconds, night)
