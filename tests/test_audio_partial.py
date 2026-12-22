import subprocess
import wave
from juara_station.audio import AudioRecorder
from juara_station.config import AudioConfig


def test_timeout_keeps_partially_recorded_audio(tmp_path, monkeypatch):
    path = tmp_path / "test.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(24000 * 2 * 7))

    class SlowRecorder:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def communicate(self, timeout):
            if timeout > 4:
                raise subprocess.TimeoutExpired("arecord", timeout)
            return "", ""

        def send_signal(self, sig):
            self.signalled = True

    proc = SlowRecorder()
    recorder = AudioRecorder(AudioConfig())
    monkeypatch.setattr(recorder, "_configure_mixer_once", lambda device: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: proc)
    result = recorder.record(path, 300, False)
    assert proc.signalled
    assert result.status == "recorded" and result.path == path
    assert "Partial recording: 7.0s" in result.error
