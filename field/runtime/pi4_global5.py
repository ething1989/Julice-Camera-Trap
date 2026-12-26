"""Pi4-only worldwide classifier extension. No second audio model."""
import csv
import hashlib
import json
import os
from pathlib import Path
import time
import zlib

import numpy as np


HERE = Path(__file__).resolve().parent
SIZE = 9788
RULE = "BN3 global 9788: first bird >=10%; review ranks 1-5 >=1% per analyzed 3s"
RANK_FIELDS = [f"bird_rank_{i}" for i in range(1, 6)]
FIELDS = ["mammals", "insects", "frogs", *RANK_FIELDS]
ANIMALS = {
    "mammals": ("Mammalia", "howler", "capuchin", "night_monkey", "titi"),
    "insects": ("Insecta",),
    "frogs": ("Amphibia",),
}


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class World:
    """Reuse the exact 1,280 features exported by the pinned field graph.

    Only the missing output rows are added. Keep their array file-backed
    and contiguous so memory pressure can reclaim it without using swap.
    """
    def __init__(self, net, root):
        self.net = net
        self.set_tensor = net.set_tensor
        self.invoke = net.invoke
        self.embedding, = [o["index"] for o in net.get_output_details()
                           if tuple(o["shape"]) == (1, 1280)]
        manifest = json.loads((root / "head.json").read_bytes())
        for name in ("extra.f32", "birds.csv", "local.csv", "nonbird.csv"):
            if digest(root / name) != manifest[name]:
                raise ValueError("Unexpected classifier asset: " + name)
        with (root / "birds.csv").open(encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        self.names = [r[1] for r in rows]
        with (root / "local.csv").open(encoding="utf-8-sig") as f:
            ids = [int(r[0]) for r in csv.reader(f)]
        index = {int(r[0]): i for i, r in enumerate(rows)}
        self.old = np.array([index[x] for x in ids])
        self.new = np.flatnonzero(~np.isin(np.arange(SIZE), self.old))
        if len(index) != SIZE or len(set(self.names)) != SIZE or len(self.new) != 8667:
            raise ValueError("Bad label mapping")
        data = np.memmap(root / "extra.f32", mode="r", dtype="<f4")
        self.weights = np.asarray(data[:-len(self.new)].reshape(len(self.new), 1280))
        self.bias = np.asarray(data[-len(self.new):])
        self.scale = np.float32(manifest["scale"])
        self.head_s = 0.0

    def get_tensor(self, output):
        return self.score([self.capture(output)])

    def capture(self, output):
        # LiteRT get_tensor returns a copy, independent of the next invoke.
        return self.net.get_tensor(output)[0], self.net.get_tensor(self.embedding)[0]

    def score(self, batch):
        start = time.monotonic()
        original = np.stack([pair[0] for pair in batch])
        features = np.stack([pair[1] for pair in batch])
        raw = (self.weights @ features.T).T
        raw += self.bias
        # Match the graph's sequence of four additions, scale, sigmoid.
        z = raw + raw
        for _ in range(3):
            z += raw
        z *= -self.scale
        np.exp(np.clip(z, -88, 88), out=z)
        birds = np.empty((len(batch), SIZE + 1937), np.float32)
        birds[:, self.new] = 1 / (1 + z)
        birds[:, self.old] = original[:, :len(self.old)]
        birds[:, SIZE:] = original[:, len(self.old):]
        self.head_s += time.monotonic()-start
        return birds


def upgrade(model, root=HERE):
    net, x, y, birds, other, groups = model
    if len(birds) != 1121 or len(other) != 1937:
        raise ValueError("Unexpected base model")
    world = World(net, root)
    return world, x, y, world.names, other, groups


def save_ranks(conn, key, filename, windows):
    # Store only reviewable scores. Skips are recorded in bn3_coverage.
    entries = [[n * 3, [[name, score] for name, score in group if score >= .01]]
               for n, group in enumerate(windows) if group and group[0][1] >= .01]
    conn.execute("""CREATE TABLE IF NOT EXISTS field_top5(
        period_start_utc TEXT PRIMARY KEY, filename TEXT, ranked BLOB)""")
    conn.execute("INSERT OR REPLACE INTO field_top5 VALUES(?,?,?)",
                 (key, filename, zlib.compress(json.dumps(entries, separators=(",", ":")).encode())))


def unpack(ranked):
    return json.loads(zlib.decompress(ranked))


def probe(model, infer, state, root=HERE):
    """Run in the actual worker, without submitting test data to the station."""
    from pi4_standalone_audio import health
    start = time.monotonic()
    calls, data = infer(model, [(root / "probe.f32").read_bytes()], 1, mask=[True])
    observed = data["top5"][0]
    expected = json.loads((root / "probe.json").read_bytes())
    if (len(observed) != 5 or len(calls) != 1 or
        any(a != b or abs(x-y) > .001 for (a,x),(b,y) in zip(observed,expected,strict=True))):
        raise RuntimeError("Global five-candidate probe mismatch")
    stamp = dict(pid=os.getpid(), boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                 at=time.time(), elapsed=round(time.monotonic()-start, 2), labels=len(model[3]),
                 top5=observed, health=health(), extra_ms=round(model[0].head_s*1000,2))
    marker = state / "global5-probe.json"
    tmp = marker.with_suffix(".tmp")
    tmp.write_text(json.dumps(stamp),encoding="ascii")
    tmp.replace(marker)


def columns(entries, events):
    out = {"bird_list_rule": RULE}
    ranks = [[] for _ in RANK_FIELDS]
    for offset, group in entries:
        for i, (name, score) in enumerate(group):
            ranks[i].append(f"{offset}s {name} {score:.6f}")
    out.update({k: "; ".join(v) for k, v in zip(RANK_FIELDS, ranks)})
    for column, groups in ANIMALS.items():
        peaks = {}
        for group in groups:
            for score, name, offset in events.get(group, []):
                if name not in peaks or peaks[name][0] < score:
                    peaks[name] = (score, offset)
        out[column] = "; ".join(f"{name} {score:.6f} at {offset}s"
            for name, (score, offset) in sorted(peaks.items(), key=lambda r: -r[1][0]))
    return out
