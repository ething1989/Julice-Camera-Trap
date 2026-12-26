"""All-window, multi-label acoustic pass before any species inference."""
import hashlib
from itertools import islice
import math
import os
from pathlib import Path
import zlib

import numpy as np

MODEL = Path(__file__).with_name("yamnet-pi4.tflite")
EXPECTED = "10c95ea3eb9a7bb4cb8bddf6feb023250381008177ac162ce169694d05c317de"
LIMIT = .015
GROUPS = {
    "bird": (*range(93,102),*range(106,117)),
    "mammal": (*range(69,87),*range(88,93),104,105,117,118,119,131),
    "frog": (127,128),
    "insect": tuple(range(121,127)),
    "human": (*range(0,19),24,25,26,27,29,42,44,48,63,64,65),
    "whistle": (35,),
    "wind": (277,279), "rain": (283,284,285), "thunder": (280,281),
    "fire_crackle": (292,293), "water": (282,286,287,288,289),
    "vehicle": (294,300,301,308,309,310,315,320,321),
    "aircraft": tuple(range(329,335)), "engine": (337,338,342,343,344,345,346,347),
    "chainsaw": (341,), "tools": (340,414,415,418,419),
}
NAMES=tuple(GROUPS)


def threshold(local_hour, pending, free_mib):
    # Work from the recording's hour, not the current processing hour.
    # Night quiet is an opportunity to drain a queue, not a reason to turn off.
    if free_mib < 1800 or pending >= 70:
        return .10
    if local_hour >= 19 or local_hour < 4:
        if pending >= 18 or free_mib < 2400:
            return .10
        return .075
    return LIMIT


def route(scores,limit=LIMIT):
    """Never let the presence of another sound veto a bird. Audit sparse intervals."""
    if not len(scores) or not np.isfinite(scores).all():
        raise ValueError("invalid first pass")
    likely=scores[:,0]>=limit
    # Rescue a near miss, but never pay for an arbitrary silent window.
    mask=likely.copy()
    for i in range(0,len(mask),10):
        if not mask[i:i+10].any():
            best=i+int(scores[i:i+10,0].argmax())
            if scores[best,0] >= limit*.75:
                mask[best]=True
    return mask, likely


def blocks(src,convert):
    buf=bytearray()
    for part in convert(src,16000):
        buf.extend(part)
        while len(buf)>=64000:
            yield np.frombuffer(bytes(buf[:64000]),"<f4")
            del buf[:64000]
    if buf or src.remaining:
        raise ValueError("incomplete first pass")


class Gate:
    def __init__(self,interpreter,model=MODEL):
        import zipfile
        with model.open("rb") as f:
            if hashlib.file_digest(f,"sha256").hexdigest()!=EXPECTED:
                raise ValueError("unrecognized first-pass model")
        with zipfile.ZipFile(model) as archive:
            self.labels=archive.read("yamnet_label_list.txt").decode().splitlines()
        self.net=interpreter(model_path=str(model),num_threads=1)
        self.net.allocate_tensors()
        x=self.net.get_input_details()[0]
        y=self.net.get_output_details()[0]
        if list(x["shape"])!=[15600] or list(y["shape"])!=[1,521] or len(self.labels)!=521:
            raise ValueError("wrong first-pass dimensions")
        self.x,self.y=x["index"],y["index"]

    def evaluate(self,seconds,n,health=None,quiet=None):
        from pi4_thermal import wait_ready
        peaks=np.zeros(521,"f")
        scores=np.zeros((n,len(NAMES)),"f")
        seconds=iter(seconds)
        self.cooling=0.
        self.high=0.
        self.bypass=[]
        for j in range(n):
            parts=list(islice(seconds,3))
            if len(parts)!=3 or any(len(part)!=16000 for part in parts):
                raise ValueError("wrong first-pass length")
            if quiet and quiet.skip(parts):
                self.bypass.append(3*j)
                continue
            if health:
                delay,peak,_=wait_ready(health)
                self.cooling+=delay
                self.high=max(peak,self.high)
            window=np.zeros(521,"f")
            for part in parts:
                self.net.set_tensor(self.x,part[:15600])
                self.net.invoke()
                np.maximum(window,self.net.get_tensor(self.y)[0],out=window)
            np.maximum(peaks,window,out=peaks)
            scores[j]=[window[list(g)].max() for g in GROUPS.values()]
        if next(seconds,None) is not None or not np.isfinite(peaks).all() or peaks.max()>1:
            raise ValueError("invalid YAMNet output")
        return scores, peaks

    def read(self,path,health):
        from pi4_partial_resilience import inspect_pcm,Prefix
        from pi4_quiet_filter import QuietFilter
        from pcm_stream import convert
        class Meter(Prefix):
            squares=0.
            clipped=0
            def readframes(self,count):
                block=super().readframes(count)
                x=np.frombuffer(block,"<i2")
                self.squares+=float(np.einsum('i,i->',x,x,dtype=np.float64))
                self.clipped+=int(np.count_nonzero((x==-32768)|(x==32767)))
                return block
        with path.open("rb") as f:
            layout=inspect_pcm(f,os.fstat(f.fileno()).st_size)
            meter=Meter(f,layout)
            result=self.evaluate(blocks(meter,convert),layout.windows,health,QuietFilter())
            rms=math.sqrt(meter.squares/meter.total)/32768
            self.levels=(20*math.log10(rms) if rms else None,rms,meter.clipped,meter.total,len(self.bypass))
            return result


def record(store,period,path,gate,scores,peaks,limit=LIMIT):
    from juara_station.storage import SoundDetection,to_utc_iso
    key=to_utc_iso(period)
    mask,likely=route(scores,limit)
    # All category scores at the native 1/256 quantization in timeline order.
    payload=zlib.compress(np.rint(scores*256).astype("<u2").tobytes())
    with store.connect() as conn:
        if hasattr(gate,"levels"):
            conn.execute("""CREATE TABLE IF NOT EXISTS field_levels(
                period_start_utc TEXT PRIMARY KEY,rms_dbfs REAL,rms REAL,clipped INTEGER,
                samples INTEGER,quiet INTEGER,bypass_offsets_s TEXT)""")
            conn.execute("INSERT OR REPLACE INTO field_levels VALUES(?,?,?,?,?,?,?)",
                         (key,*gate.levels,",".join(map(str,gate.bypass))))
        conn.execute("""CREATE TABLE IF NOT EXISTS field_pass1 (
            period_start_utc TEXT PRIMARY KEY, filename TEXT, windows INTEGER,
            groups_csv TEXT, scores_z BLOB, bird_threshold REAL, likely INTEGER, sent INTEGER)""")
        conn.execute("INSERT OR REPLACE INTO field_pass1 VALUES(?,?,?,?,?,?,?,?)",
                     (key,path.name,len(scores),",".join(NAMES),payload,limit,int(likely.sum()),int(mask.sum())))
    chosen=set(np.argsort(-peaks)[:10])
    for g in GROUPS.values():
        chosen.add(max(g,key=lambda i:peaks[i]))
    records=[SoundDetection(gate.labels[i],float(peaks[i]),source="yamnet",
                category=next((k for k,g in GROUPS.items() if i in g),None))
             for i in sorted(chosen,key=lambda i:-peaks[i]) if peaks[i]>=.01]
    store.save_sound_detections(period,"yamnet",records)
    return mask,dict(pass1_windows=len(scores),bird_likely=int(likely.sum()),
                     audit_windows=int(mask.sum()-likely.sum()),
                     **{"pass1_"+name:float(v) for name,v in zip(NAMES,scores.max(0))})
