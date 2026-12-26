"""BirdNET 3 nonbird scores. One bounded lookup per CSV batch, not a log scan."""
from datetime import datetime
import csv
from functools import lru_cache
import json
from pathlib import Path

from .storage import to_utc_iso


GROUPS = ("Amphibia", "Insecta", "howler", "capuchin", "titi", "night_monkey", "Mammalia", "human",
          "chainsaw", "engine", "motor_vehicle", "Anthropogenic", "Geophony",
          "Reptilia", "Actinopterygii", "Arachnida", "Music")
PREFIX = {group: "bn3_" + group.lower() for group in GROUPS}
COLUMNS = ["bn3_nonbird_coverage", "bn3_windows", "bn3_min_score"] + [
    prefix + "_" + key for prefix in PREFIX.values()
    for key in ("peak_label", "peak_score", "peak_offset_s", "detections")
]
MIN_SCORE = 0.10
RANKS = ("genus", "family", "order")
COLUMNS += ["bn3_animal_" + rank + "_candidates" for rank in RANKS]


@lru_cache(maxsize=1)
def animal_lineages():
    """Exact names from BirdNET+ 3.0, with GBIF genus matches keyed by class."""
    with Path(__file__).with_name("bn3_animals.csv").open(encoding="utf-8-sig", newline="") as f:
        return {r["model_label"]:r for r in csv.DictReader(f)}


def rank_candidates(peaks, events):
    # Keep a single strongest observation per taxon and offset. A lone label
    # cannot establish a species, nor are scores from related taxa additive.
    ranks = {rank:{} for rank in RANKS}
    lookup = animal_lineages()
    for group in ("Amphibia","Mammalia","howler","capuchin","titi","night_monkey"):
        hits = list(events.get(group, ()))
        if group in peaks:
            hits.append(peaks[group])
        for score, label, offset in hits:
            if score < .05 or label not in lookup:
                continue
            for rank in RANKS:
                taxon = lookup[label][rank]
                if taxon:
                    series = ranks[rank].setdefault(taxon,{})
                    series[offset] = max(series.get(offset,(0,"")), (score,label))
    result = {}
    for rank, taxa in ranks.items():
        entries = []
        for taxon, series in taxa.items():
            best = max(series,key=lambda offset:series[offset][0])
            score,label = series[best]
            repeat = any(t+3 in series for t in series)
            state = "repeat" if repeat else "single"
            entries.append((score, f"{taxon}: {label} ({score:.4f} at {best}s, {state})"))
        result["bn3_animal_"+rank+"_candidates"] = "; ".join(
            text for _,text in sorted(entries,reverse=True))
    return result


def save_result(conn, period, filename, data):
    """Preserve only the small nonbird payload, separately from all bird metrics."""
    key = to_utc_iso(period)
    row = conn.execute("SELECT path FROM audio_events WHERE period_start_utc=? "
                       "AND status='recorded'", (key,)).fetchone()
    if not row or Path(row[0] or "").name != filename or not filename:
        return False
    windows = data["windows"]
    peaks = data["nonbird_peaks"]
    events = data.get("nonbird_events")
    if not isinstance(windows, int) or not 1 <= windows <= 100:
        raise ValueError("Invalid BirdNET 3 window data")
    if not peaks and not (peaks == {} and not events and data.get("inferred_windows")==0
                          and data.get("screened_offsets_s")==list(range(0,3*windows,3))):
        raise ValueError("Invalid BirdNET 3 window data")
    for records in [peaks, events or {}]:
        for group, values in records.items():
            if group not in PREFIX:
                raise ValueError(f"Unexpected group: {group}")
            for score, name, offset in ([values] if records is peaks else values):
                if not (isinstance(name, str) and name and 0 <= score <= 1
                        and 0 <= offset < 3 * windows and offset % 3 == 0):
                    raise ValueError("Invalid nonbird prediction")
    conn.execute("""CREATE TABLE IF NOT EXISTS bn3_nonbird (
        period_start_utc TEXT PRIMARY KEY, filename TEXT NOT NULL,
        windows INTEGER NOT NULL, peaks TEXT NOT NULL, events TEXT, min_score REAL)""")
    saved = conn.execute("""INSERT INTO bn3_nonbird VALUES(?,?,?,?,?,?)
        ON CONFLICT(period_start_utc) DO UPDATE SET
        filename=excluded.filename, windows=excluded.windows, peaks=excluded.peaks,
        events=excluded.events, min_score=excluded.min_score
        WHERE bn3_nonbird.events IS NULL OR excluded.events IS NOT NULL""",
        (key, filename, windows, json.dumps(peaks),
         json.dumps(events) if events is not None else None,
         data["nonbird_min_score"] if events is not None else None))
    return saved.rowcount == 1


def export_batch(conn, bounds):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bn3_nonbird'").fetchone():
        return {}
    result = {}
    for r in conn.execute("""SELECT n.*, a.path FROM bn3_nonbird n
        JOIN audio_events a USING(period_start_utc)
        WHERE n.period_start_utc BETWEEN ? AND ? AND a.status='recorded'
        AND a.ai_status='done'""", bounds):
        if Path(r["path"] or "").name != r["filename"]:
            continue
        detail = r["events"] is not None
        fields = {"bn3_nonbird_coverage": "windows" if detail else "peaks only",
                  "bn3_windows": r["windows"], "bn3_min_score": r["min_score"]}
        peaks = json.loads(r["peaks"])
        events = json.loads(r["events"]) if detail else {}
        fields.update(rank_candidates(peaks, events))
        for group, (score, name, offset) in peaks.items():
            base = PREFIX[group]
            fields[base+"_peak_label"] = name
            fields[base+"_peak_score"] = score
            fields[base+"_peak_offset_s"] = offset
        if detail:
            for group, hits in events.items():
                fields[PREFIX[group]+"_detections"] = "; ".join(
                    f"{offset}s {name} ({score:.4f})" for score, name, offset in hits)
        result[r["period_start_utc"]] = fields
    return result


def import_log(store, path):
    """Recover previous completed jobs without fabricating per-window history."""
    imported = skipped = 0
    with path.open("rb") as log, store.connect() as conn:
        for line in log:
            try:
                data = json.loads(line)
                if data.get("event") != "bn3":
                    continue
                period = datetime.fromisoformat(data["period"])
                if save_result(conn, period, data["file"], data):
                    imported += 1
                else:
                    skipped += 1
            except (TypeError, ValueError, KeyError, AttributeError):
                skipped += 1
    return imported, skipped


if __name__ == "__main__":
    import argparse
    from .storage import DataStore
    parser = argparse.ArgumentParser(description="Import Pi4 BirdNET 3 peaks before export-csv")
    parser.add_argument("database", type=Path)
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    if not args.database.is_file() or not args.log.is_file():
        parser.error("Both inputs must already exist")
    added, ignored = import_log(DataStore(args.database), args.log)
    print(f"Saved {added} intervals; skipped {ignored} incomplete, mismatched or superseded records")
