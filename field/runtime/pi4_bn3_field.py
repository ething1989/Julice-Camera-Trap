"""Pi4 permanent single-model analysis. Capture runs in its own service."""
import csv
from dataclasses import replace
import datetime as dt
import hashlib
import json
import logging
import os
from pathlib import Path
import signal
import time

HERE = Path(__file__).resolve().parent
STATE = Path("/var/lib/juara-station/state")
LOG = STATE/"bn3-field.jsonl"
SCHEDULE = "quiet_yamnet_near_miss_v3"


def report(event, **data):
    data.update(utc=dt.datetime.now(dt.timezone.utc).isoformat(),event=event)
    if LOG.exists() and LOG.stat().st_size > 16*1024**2:
        LOG.replace(LOG.with_suffix(".previous"))
    with LOG.open("a",encoding="utf-8") as f:
        print(json.dumps(data,allow_nan=False),file=f,flush=True)
        os.fsync(f.fileno())
    print(event,data.get("period",""),data.get("seconds",""),flush=True)


def persist(save, conn, period, filename, data):
    # Keep the actual sample offsets, not a shorter synthetic timeline.
    total = data["windows"]
    skipped = data.get("screened_offsets_s",[])
    inferred = data.get("inferred_windows",total)
    if (len(set(skipped))!=len(skipped) or inferred+len(skipped)!=total
            or any(offset not in range(0,total*3,3) for offset in skipped)
            or not 0<=inferred<=total):
        raise ValueError("coverage inconsistency")
    if not save(conn,period,filename,data):
        return False
    key=period.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
    if "top5" in data:
        from pi4_global5 import save_ranks
        save_ranks(conn, key, filename, data["top5"])
    if "top3" in data or "top5" in data:
        review={}
        for group in data.get("top5", data.get("top3")):
            for species,score in group or ():
                if score>=.01:
                    review[species]=max(score,review.get(species,0))
        conn.execute("""CREATE TABLE IF NOT EXISTS field_review(
            period_start_utc TEXT PRIMARY KEY, filename TEXT, peaks TEXT)""")
        conn.execute("INSERT OR REPLACE INTO field_review VALUES(?,?,?)",
                     (key,filename,json.dumps(review)))
    # Validate time offsets against the full input, then report actual coverage.
    conn.execute("UPDATE bn3_nonbird SET windows=? WHERE period_start_utc=?",(inferred,key))
    conn.execute("""CREATE TABLE IF NOT EXISTS bn3_coverage(
        period_start_utc TEXT PRIMARY KEY, windows_total INTEGER, inferred INTEGER,
        skipped_offsets_s TEXT, screen TEXT, peak_c REAL, cooling_s REAL, active_s REAL,
        screen_s REAL, queue_at_start INTEGER)""")
    conn.execute("INSERT OR REPLACE INTO bn3_coverage VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (key,total,inferred,json.dumps(skipped),SCHEDULE if skipped else "full",
                  data["peak_c"],data["cooling_s"],data["active_s"],data["screen_s"],data["queue_at_start"]))
    return True


def publish(store):
    """Replay unexported completed jobs, including after an interrupted append."""
    from pi4_field5 import export_period
    with store.connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS field_published(period_start_utc TEXT PRIMARY KEY)")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='bn3_coverage'").fetchone():
            return
        keys=conn.execute("""SELECT c.period_start_utc FROM bn3_coverage c
            JOIN audio_events a USING(period_start_utc) JOIN intervals i USING(period_start_utc)
            LEFT JOIN field_published p USING(period_start_utc)
            WHERE a.ai_status='done' AND p.period_start_utc IS NULL
            ORDER BY c.period_start_utc DESC LIMIT 48""").fetchall()
    for (key,) in reversed(keys):
        try:
            with store.connect() as conn:
                export_period(conn,key,STATE/"environment-5min")
                conn.execute("INSERT OR IGNORE INTO field_published VALUES(?)",(key,))
        except Exception:
            logging.exception("FIELD5 deferred for %s",key)


def run():
    import juara_station
    juara_station.__path__.insert(0,str(HERE/"extension"))
    from juara_station.config import load_config
    from juara_station.paths import resolve_paths
    from juara_station.service import StationService, calculate_acoustic_indices
    from juara_station.acoustic_indices import AcousticIndexResult
    from juara_station.nonbird import save_result, export_batch, COLUMNS
    from juara_station.storage import to_utc_iso
    from pi4_standalone_audio import health, MODEL, EXPECTED
    from pcm_stream import convert
    from pi4_partial_resilience import resilient_service
    from pi4_overnight import infer
    from pi4_field_gate import Gate,record,NAMES,threshold
    from ai_edge_litert.interpreter import Interpreter
    import pi4_quiet_test as trial
    cfg=load_config("/etc/juara-station.toml")
    cfg=replace(cfg, yamnet=replace(cfg.yamnet,enabled=False),
                speciesnet=replace(cfg.speciesnet,enabled=False))
    if any(m.sample_rate!=48000 or m.sample_format!="S16_LE" for m in (cfg.audio.day,cfg.audio.night)):
        raise RuntimeError("Expected 48 kHz S16")
    with MODEL.open("rb") as f:
        if hashlib.file_digest(f,"sha256").hexdigest()!=EXPECTED:
            raise RuntimeError("Unexpected BN3 model")
    trial.LABELS=HERE
    trial.record=lambda *args: None
    model=trial.load_net()
    if os.environ.get("JUARA_GLOBAL5") == "1":
        from pi4_global5 import upgrade
        model = upgrade(model)
    gate=None
    selection=None
    gate_time=0
    pending_count=0
    limit=None
    review_input=None

    def scheduled(*args):
        if hasattr(model[0], "head_s"):
            model[0].head_s = 0.0
        calls,data=infer(*args,mask=selection)
        if "top5" in data:
            data["global_head_s"] = round(model[0].head_s, 6)
        if gate is not None and selection is not None:
            data["cooling_s"]=round(data["cooling_s"]+gate.cooling,2)
            data["peak_c"]=max(data["peak_c"] or 0,gate.high)
        data.update(screen_s=gate_time,queue_at_start=pending_count,bird_threshold=limit)
        if review_input is not None:
            try:
                import julice_review
                path, period, human = review_input
                julice_review.save(path, period, data.get("top5"), human)
            except Exception:
                logging.exception("Optional encrypted excerpt skipped")
        return calls,data

    Base=resilient_service(StationService,model=model,infer=scheduled,convert=convert,
        indices=calculate_acoustic_indices,index_error=AcousticIndexResult.from_error,
        save_result=lambda *args:persist(save_result,*args),report=report)

    class Worker(Base):
        last_cost=None
        retry_after={}

        def _bn3_one(self,row,period):
            nonlocal selection, gate_time, gate, limit, review_input
            review_input=None
            start=time.monotonic()
            signal.alarm(455)
            fs=os.statvfs(STATE)
            free=fs.f_bavail*fs.f_frsize//2**20
            limit=threshold(period.astimezone(cfg.zoneinfo).hour,pending_count,free)
            report("begin",period=period.isoformat(),health=health(),queued=pending_count,
                   free_mib=free,bird_threshold=limit)
            selection=None
            summary=dict.fromkeys(["pass1_windows","bird_likely","audit_windows",
                                   *("pass1_"+name for name in NAMES)],"")
            try:
                if gate is None:
                    gate=Gate(Interpreter)
                path=Path(row["path"])
                scores,peaks=gate.read(path,health)
                selection,summary=record(self.store,period,path,gate,scores,peaks,limit)
                if "human" in NAMES:
                    review_input=(path,period,scores[:,NAMES.index("human")])
                report("pass1",period=period.isoformat(),elapsed=round(time.monotonic()-start,3),
                       **summary)
            except (MemoryError,RuntimeError):
                gate=None
                raise
            except Exception as e:
                # A failed screen never discards audio. The normal reader validates the input.
                report("screen_error",reason=repr(e))
                selection=None
                gate=None
            gate_time=round(time.monotonic()-start,3)
            super()._bn3_one(row,period)
            self.last_cost=time.monotonic()-start
            key=to_utc_iso(period)
            with self.store.connect() as conn:
                fields=export_batch(conn,(key,key)).get(key)
                if not fields:
                    return
                coverage=dict(conn.execute("SELECT * FROM bn3_coverage WHERE period_start_utc=?",(key,)).fetchone())
            fields["bn3_windows"]=coverage["inferred"]
            if coverage["inferred"]<coverage["windows_total"]:
                fields["bn3_nonbird_coverage"]="screened"
            if selection is not None:
                coverage["screen"]=SCHEDULE+"_"+str(limit)
            dest=STATE/"environment-5min"/("BN3-field-"+period.astimezone(cfg.zoneinfo).date().isoformat()+".csv")
            dest.parent.mkdir(exist_ok=True)
            with dest.open("a",newline="",encoding="utf8") as f:
                writer=csv.DictWriter(f,fieldnames=[*coverage,*summary,"model","step_s",*COLUMNS])
                if not f.tell():
                    writer.writeheader()
                writer.writerow(dict(**coverage,**summary,model="3.0.1",step_s=3,**fields))
                f.flush()
                os.fsync(f.fileno())
            report("csv",period=key,windows=coverage["inferred"],elapsed=round(self.last_cost,2),health=health())

        def run_ai_worker_once(self,*args,**kwargs):
            nonlocal pending_count
            if time.monotonic()>=getattr(self,"next_publish",0):
                self.next_publish=time.monotonic()+60
                try:
                    publish(self.store)
                except Exception:
                    logging.exception("FIELD5 retry pending")
            rows=self.store.pending_audio_events()
            pending_count=len(rows)
            if not rows or self._cooldown_marker_exists():
                return set()
            from pi4_thermal import wait_ready
            if health()[1]<90:
                return set()
            wait_ready(health)
            now=time.monotonic()
            self.retry_after={k:t for k,t in self.retry_after.items() if t>now}
            row=next((r for r in rows if r["period_start_utc"] not in self.retry_after),None)
            if row is None:
                return set()
            key=row["period_start_utc"]
            try:
                return self.process_audio_backlog_rows([row])
            except Exception as exc:
                self.retry_after[key]=time.monotonic()+120
                report("retry",period=key,reason=repr(exc),health=health())
                logging.exception("BN3 deferred")
                return set()
            finally:
                signal.alarm(0)
                self.next_publish=0

    worker=Worker(cfg,resolve_paths(cfg.storage),mock=False,ai_only=True)
    def no_second_model(*args,**kwargs):
        raise RuntimeError("Unexpected second model path")
    worker.birdnet.analyze_audio_batch=no_second_model
    # A stuck native call must not turn into a permanent sleep. systemd retries;
    # the input remains pending until its output transaction is durable.
    signal.signal(signal.SIGALRM,signal.SIG_DFL)
    if os.environ.get("JUARA_GLOBAL5") == "1":
        from pi4_global5 import probe
        signal.alarm(120)
        probe(model, infer, STATE)
        signal.alarm(0)
    report("ready",release=HERE.name,model="3.0.1",health=health(),birds=len(model[3]),other=len(model[4]))
    try:
        from julice_report_retry import start
        start(HERE)
    except Exception:
        logging.exception("Optional status retry unavailable")
    try:
        import julice_review
        julice_review.start(HERE.name)
    except Exception:
        logging.exception("Optional encrypted review unavailable")
    worker.run_ai_worker_forever(sleep_seconds=5)


if __name__=="__main__":
    logging.basicConfig(level=logging.INFO)
    if os.environ.get("JUARA_DUSK_COOL")!="1" or os.environ.get("JUARA_FIELD_THERMAL")!="1":
        raise RuntimeError("Cooling guards required")
    run()
