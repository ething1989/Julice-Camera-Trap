"""Stream BirdNET 2.4 windows in the existing lightweight TFLite environment."""
import json
from pathlib import Path
import sys
import wave


def main():
    import numpy as np
    from tflite_runtime.interpreter import Interpreter

    wav, model, labels, region, sensitivity, minimum, candidate = sys.argv[1:]
    names = Path(labels).read_text(encoding="utf-8-sig").splitlines()
    allowed = set(Path(region).read_text(encoding="utf-8-sig").splitlines())
    ids = np.array([i for i, name in enumerate(names) if name in allowed])
    if not len(ids):
        raise ValueError("No species list entries match BirdNET labels")
    runner = Interpreter(model_path=model, num_threads=2)
    runner.allocate_tensors()
    x, = runner.get_input_details()
    y, = runner.get_output_details()
    if list(x["shape"]) != [1, 144000] or list(y["shape"]) != [1, len(names)]:
        raise ValueError("Wrong BirdNET model or labels")
    calls = []
    with wave.open(wav, "rb") as f:
        if (f.getnchannels(), f.getframerate(), f.getsampwidth()) != (1, 48000, 2):
            raise ValueError("Expected 48 kHz mono PCM16")
        windows = f.getnframes() // 144000
        if not windows:
            raise ValueError("No complete BirdNET window")
        for i in range(windows):
            pcm = np.frombuffer(f.readframes(144000), dtype="<i2").astype(np.float32)
            runner.set_tensor(x["index"], (pcm / 32768.0)[None, :])
            runner.invoke()
            logits = runner.get_tensor(y["index"])[0, ids]
            # BirdNET Analyzer 2.4 flat_sigmoid with its sensitivity bias.
            scores = 1 / (1 + np.exp(-np.clip(logits + (float(sensitivity) - 1) * 10, -20, 20)))
            top = scores.argsort()[-3:][::-1]
            if scores[top[0]] >= float(minimum):
                calls.append([i * 3, [[names[ids[k]].split("_", 1)[-1], float(scores[k])]
                                      for k in top if scores[k] >= float(candidate)]])
    print(json.dumps(dict(windows=windows, species=len(ids), calls=calls)))


if __name__ == "__main__":
    main()
