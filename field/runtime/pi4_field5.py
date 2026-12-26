"""Bounded read-only station lookups, one append-only FIELD5 file per local day.

The common columns describe the same quantities, not interchangeable detectors.
Pi scores are native BirdNET 3 or YAMNet scores; no Grove logits, heuristics,
RTC readings, session identifiers or continuous sample positions are synthesized.
"""
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import math
import os
from pathlib import Path
import sqlite3
import struct
from zoneinfo import ZoneInfo
import zlib


CUIABA = ZoneInfo("America/Cuiaba")
GROVE_COLUMNS = (
    "session,end_sample,rate_hz,samples,frames,clipped,rms,activity,aci,adi,aei,bi,ndsi,ht,hf,h,"
    "band_1_2_khz,band_2_8_khz,sht41_n,sht41_c,rtc_status,utc_at_flush,ds3231_c,"
    "rms_dbfs,start_sample,windows,inference_failures,score_overflow_windows,mammal_reviews,frog_reviews,"
    "mammal_peak_milli,frog_peak_milli,cricket,grasshopper,katydid,cicada,other_insect_class,invalid_insect,"
    "human_vocal_q1e4,human_nonvocal_q1e4,whistle_q1e4,engine_q1e4,tools_q1e4,"
    "weather_wind_q1e4,weather_rain_q1e4,weather_fire_q1e4,weather_thunder_q1e4,"
    "sd_free_kib,sd_errors_total,audio_end_sample,audio_stopped,birds_keepers,birds_long_list"
).split(",")

INTERVAL = (
    "period_start_utc period_end_utc timestamp_utc timestamp_source system_event "
    "temperature_c_avg humidity_pct_avg pressure_mmhg_avg lux_avg co2_ppm_avg "
    "pm1_0_ug_m3_avg pm2_5_ug_m3_avg pm10_ug_m3_avg particles_0_3_per_l_avg "
    "particles_0_5_per_l_avg cpu_temp_c_avg bird_summary bird_species_richness bird_total_calls "
    "bird_total_species bird_top_species bird_shannon_index bird_simpson_index bird_pielou_evenness "
    "audio_path audio_status animal_summary photos_taken photos_kept photos_deleted_blank "
    "camera_status notes updated_at_utc acoustic_index_version acoustic_duration_s "
    "acoustic_n_fft acoustic_hop_length acoustic_fmin_hz acoustic_fmax_hz acoustic_db_threshold "
    "acoustic_rms acoustic_index_error"
).split()
DIAGNOSTICS = (
    "period_start_local quiet bypass_offsets_s sensor_samples co2_samples pm25_samples "
    "humidity_pct_raw humidity_status "
    "audio_started_utc audio_ended_utc audio_elapsed_s audio_start_delay_s audio_overruns "
    "audio_bit_depth audio_error ai_status ai_done_utc ai_lag_s "
    "health_samples cpu_busy_pct_avg cpu_busy_pct_peak cpu_iowait_pct_avg cpu_load_1m_avg "
    "cpu_temp_c_peak cpu_mhz_min throttle_flags_or uptime_s_last ram_total_mib "
    "ram_available_mib_min swap_used_mib_peak sd_free_mib_min sd_total_mib audio_pending_peak "
    "usb_free_mib_last usb_total_mib_last usb_last_verified_utc usb_snapshot_age_s"
).split()
COVERAGE = (
    "windows_total inferred skipped_offsets_s screen peak_c cooling_s active_s screen_s queue_at_start"
).split()
PASS1_GROUPS = (
    "bird mammal frog insect human whistle wind rain thunder fire_crackle water vehicle "
    "aircraft engine chainsaw tools"
).split()
BN3_GROUPS = (
    "amphibia insecta howler capuchin titi night_monkey mammalia human chainsaw engine "
    "motor_vehicle anthropogenic geophony reptilia actinopterygii arachnida music"
).split()
COLUMNS = [
    *GROVE_COLUMNS, *INTERVAL, *DIAGNOSTICS, *COVERAGE,
    "bird_model", "bird_list_rule", "bn3_step_s", "bn3_windows", "bn3_nonbird_coverage", "bn3_min_score",
    *(f"bn3_{group}_{suffix}" for group in BN3_GROUPS
      for suffix in ("peak_label", "peak_score", "peak_offset_s", "detections")),
    "pass1_model", "pass1_filename", "pass1_windows", "bird_threshold", "bird_likely",
    "pass1_sent", "audit_windows", "pass1_scores_status",
    *("pass1_" + group for group in PASS1_GROUPS), "yamnet_detections",
]


def _acoustics(out, interval, levels):
    for name, source in (
        ("rate_hz", "sample_rate_hz"), ("activity", "activity"), ("aci", "aci"),
        ("adi", "adi"), ("aei", "aei"), ("bi", "bioacoustic_index"), ("ndsi", "ndsi"),
        ("ht", "entropy_ht"), ("hf", "entropy_hf"), ("h", "entropy_h"),
        ("band_1_2_khz", "ndsi_anthrophony"), ("band_2_8_khz", "ndsi_biophony"),
    ):
        out[name] = interval.get("acoustic_" + source)
    out.update({k: levels.get(k) for k in ("samples", "clipped", "rms", "rms_dbfs", "quiet", "bypass_offsets_s")})
    if out["rms"] is None:
        out["rms"] = out["acoustic_rms"]
    if out["rms_dbfs"] is None and out["rms"] and out["rms"] > 0:
        out["rms_dbfs"] = round(20 * math.log10(out["rms"]), 6)
    # Juara v1 pads its final FFT frame. Its file length can differ from
    # the analyzed PCM prefix, so derive frames only from acoustic metadata.
    if out["acoustic_duration_s"] and out["rate_hz"]:
        count = round(out["acoustic_duration_s"] * out["rate_hz"])
        if out["samples"] is None:
            out["samples"] = count
        fft, hop = out["acoustic_n_fft"], out["acoustic_hop_length"]
        if fft and hop and out["acoustic_index_version"] == "juara_acoustic_indices_v1":
            out["frames"] = 1 + (max(0, count - fft) + hop - 1) // hop


def _birds(conn, key, out):
    # Juara counts only each accepted call's top candidate. The long list
    # includes stored alternates, not unpersisted model outputs.
    rows = conn.execute("""
        SELECT species, MAX(CASE WHEN rank=1 THEN confidence END) AS keeper,
               MAX(confidence) AS peak, MIN(rank) AS best_rank
        FROM bird_call_candidates WHERE period_start_utc=? GROUP BY species
        ORDER BY peak DESC, species
    """, (key,))
    kept, all_ranks = [], []
    def entry(name, score):
        return name if score is None else f"{name} {score:.4f}"

    for row in rows:
        name = row["species"]
        if not name:
            continue
        all_ranks.append(entry(name, row["peak"]))
        if row["best_rank"] == 1:
            kept.append(entry(name, row["keeper"]))
    out.update(birds_keepers="; ".join(kept), birds_long_list="; ".join(all_ranks),
               bird_list_rule="species peaks: saved rank 1 / all saved ranks")


def _pass1(out, gate):
    sent, likely = gate.get("sent"), gate.get("likely")
    n = gate.get("windows")
    out.update(pass1_model="YAMNet", pass1_filename=gate.get("filename"),
               pass1_windows=n, bird_threshold=gate.get("bird_threshold"),
               bird_likely=likely, pass1_sent=sent)
    if sent is not None and likely is not None:
        out["audit_windows"] = sent - likely
    blob = gate.get("scores_z")
    if blob is None:  # Historical CSV extracts omit BLOB columns.
        return
    names = (gate.get("groups_csv") or "").split(",")
    out["pass1_scores_status"] = "invalid"
    if not n or not 1 <= n <= 100 or len(set(names)) != len(names) or set(names).difference(PASS1_GROUPS):
        return
    size = 2 * n * len(names)
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(blob, size + 1)
    except (TypeError, zlib.error):
        return
    if len(raw) != size or not decoder.eof or decoder.unused_data:
        return
    # The gate stores little-endian u16 scores in window-major order.
    scores = struct.unpack(f"<{size // 2}H", raw)
    if max(scores) > 256:
        return
    for i, name in enumerate(names):
        out["pass1_" + name] = max(scores[i::len(names)]) / 256
    out["pass1_scores_status"] = "ok"


def _nonbird(out, data):
    detail = data.get("events") is not None
    out["bn3_nonbird_coverage"] = "windows" if detail else "peaks only"
    if out.get("inferred") is not None and out.get("windows_total") is not None:
        if out["inferred"] < out["windows_total"]:
            out["bn3_nonbird_coverage"] = "screened" if detail else "screened peaks only"
    out["bn3_min_score"] = data.get("min_score")
    peaks = json.loads(data["peaks"])
    events = json.loads(data["events"]) if detail else {}
    for group, (score, label, offset) in peaks.items():
        prefix = "bn3_" + group.lower()
        out[prefix + "_peak_label"] = label
        out[prefix + "_peak_score"] = score
        out[prefix + "_peak_offset_s"] = offset
    for group, hits in events.items():
        out["bn3_" + group.lower() + "_detections"] = "; ".join(
            f"{offset}s {label} ({score:.4f})" for score, label, offset in hits)


def _elapsed(begin, end):
    if begin and end:
        return (datetime.fromisoformat(end) - datetime.fromisoformat(begin)).total_seconds()


def _audio(out, audio):
    out.update(ai_status=audio.get("ai_status"), audio_error=audio.get("error"))
    # The station also marks paused/interrupted events "done" to remove them
    # from the work queue. Their timestamps don't describe successful analysis.
    if audio.get("status") != "recorded":
        return
    start, finish = audio.get("started_at_utc"), audio.get("ended_at_utc")
    out.update(audio_started_utc=start, audio_ended_utc=finish,
               audio_start_delay_s=_elapsed(out["period_start_utc"], start),
               audio_elapsed_s=_elapsed(start, finish))
    if audio.get("ai_status") == "done":
        out["ai_done_utc"] = audio.get("updated_at_utc")
        out["ai_lag_s"] = _elapsed(finish, out["ai_done_utc"])
    try:
        raw = json.loads(audio.get("raw_json") or "{}")
    except (TypeError, ValueError):
        return
    if isinstance(raw, dict):
        out.update(audio_overruns=raw.get("overruns"), audio_bit_depth=raw.get("bit_depth"))


def _health(conn, tables, bounds, out):
    if "sensor_samples" in tables:
        counts = conn.execute("""
            SELECT count(*) AS sensor_samples, count(co2_ppm) AS co2_samples,
                   count(pm2_5_ug_m3) AS pm25_samples
            FROM sensor_samples WHERE sampled_at_utc>=? AND sampled_at_utc<?
        """, bounds).fetchone()
        out.update(dict(counts))
    if "field_usb" in tables:
        usb = conn.execute("""SELECT * FROM field_usb WHERE verified_utc<?
                              ORDER BY verified_utc DESC LIMIT 1""", (bounds[1],)).fetchone()
        if usb:
            out.update(usb_last_verified_utc=usb["verified_utc"], usb_free_mib_last=usb["free_mib"],
                       usb_total_mib_last=usb["total_mib"],
                       usb_snapshot_age_s=_elapsed(usb["verified_utc"], bounds[1]))
    if "field_health" not in tables:
        return
    samples = [dict(r) for r in conn.execute(
        "SELECT * FROM field_health WHERE stamp>=? AND stamp<? ORDER BY stamp", bounds)]
    if not samples:
        return
    out["health_samples"] = len(samples)
    out["uptime_s_last"] = samples[-1].get("uptime_s")
    if samples[-1].get("sd_free_mib") is not None:
        out["sd_free_kib"] = int(samples[-1]["sd_free_mib"] * 1024)
    flags = [s["throttle"] for s in samples if s.get("throttle") is not None]
    if flags:
        combined = 0
        for flag in flags:
            combined |= flag
        out["throttle_flags_or"] = hex(combined)

    def mean(values):
        return sum(values) / len(values)

    for target, source, aggregate in (
        ("cpu_busy_pct_avg", "cpu_pct", mean), ("cpu_busy_pct_peak", "cpu_pct", max),
        ("cpu_iowait_pct_avg", "iowait_pct", mean), ("cpu_load_1m_avg", "load_1", mean),
        ("cpu_temp_c_peak", "cpu_c", max), ("cpu_mhz_min", "cpu_mhz", min),
        ("ram_total_mib", "ram_total_mib", max), ("ram_available_mib_min", "ram_available_mib", min),
        ("swap_used_mib_peak", "swap_used_mib", max), ("sd_free_mib_min", "sd_free_mib", min),
        ("sd_total_mib", "sd_total_mib", max), ("audio_pending_peak", "audio_pending", max),
    ):
        values = [s[source] for s in samples if s.get(source) is not None]
        if values:
            out[target] = round(aggregate(values), 3)


def _period(conn, key, start):
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def lookup(table):
        if table not in tables:
            return {}
        row = conn.execute(f"SELECT * FROM {table} WHERE period_start_utc=?", (key,)).fetchone()
        return dict(row) if row else {}

    interval = lookup("intervals")
    if not interval:
        return None
    audio = lookup("audio_events")
    if audio.get("ai_status") in ("pending", "retry"):
        return None
    out = {k: interval.get(k) for k in INTERVAL}
    out["humidity_pct_raw"]=out["humidity_pct_avg"]
    if out["humidity_pct_avg"] is not None:
        out["humidity_status"]="BME280"
    out["period_start_local"] = start.astimezone(CUIABA).isoformat()
    # Cap range queries even if an old, malformed end time slipped into the DB.
    end = (start + timedelta(minutes=5)).isoformat()
    bounds = (key, min(out["period_end_utc"] or end, end))
    _health(conn, tables, bounds, out)
    _audio(out, audio)
    if audio and audio.get("status") != "recorded":
        return out
    _acoustics(out, interval, lookup("field_levels"))

    # A retry can replace the recording under the same period key.
    path = audio.get("path") or out["audio_path"]
    filename = Path(path).name if path else None
    gate = lookup("field_pass1")
    if gate and (not filename or gate.get("filename") == filename):
        _pass1(out, gate)
    if "sound_detections" in tables and (not gate or "pass1_model" in out):
        rows = conn.execute("""
            SELECT label, score FROM sound_detections
            WHERE period_start_utc=? AND source='yamnet' ORDER BY rank
        """, (key,))
        out["yamnet_detections"] = "; ".join(
            label if score is None else f"{label} {score:.6f}" for label, score in rows)

    if audio.get("ai_status") not in (None, "done"):
        return out
    data = lookup("bn3_nonbird")
    if data and filename and data.get("filename") != filename:
        out["bn3_nonbird_coverage"] = "filename mismatch"
        return out
    coverage = lookup("bn3_coverage")
    if data or coverage:
        out["bird_model"] = "BirdNET 3.0.1"
        out["bn3_step_s"] = 3
        out.update({k: coverage.get(k) for k in COVERAGE})
        # Screened-out windows are neither negative detections nor failures.
        inferred = coverage.get("inferred")
        out["windows"] = out["bn3_windows"] = inferred if inferred is not None else data.get("windows")
    if data:
        if out["windows"] != data.get("windows"):
            out["bn3_nonbird_coverage"] = "window count mismatch"
        else:
            fields = dict(inferred=out["inferred"], windows_total=out["windows_total"])
            try:
                _nonbird(fields, data)
            except (ValueError, TypeError, KeyError, AttributeError):
                out["bn3_nonbird_coverage"] = "invalid"
            else:
                out.update(fields)
    if "bird_call_candidates" in tables:
        _birds(conn, key, out)
    review=lookup("field_review")
    if review and review["filename"]==filename:
        candidates=json.loads(review["peaks"])
        out["birds_long_list"]="; ".join(
            f"{name} {score:.4f}" for name,score in sorted(candidates.items(),key=lambda item:-item[1]))
        out["bird_list_rule"]="BN3 rank 1 >=0.10 / top three >=0.01 per screened-in window"
    ranks = lookup("field_top5")
    if ranks and ranks["filename"] == filename:
        from pi4_global5 import columns, unpack
        out.update(columns(unpack(ranks["ranked"]), json.loads(data.get("events") or "{}")))
    return out


def _line(values):
    # A physical newline is the commit marker. Keep quotes and commas as CSV.
    def cell(value):
        if isinstance(value, str):
            return value.replace("\r", " ").replace("\n", " ")
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value

    buf = io.StringIO(newline="")
    csv.writer(buf).writerow(map(cell, values))
    return buf.getvalue().encode("utf-8")


_HEADER = _line(COLUMNS)


def _append(path, key, out, columns=COLUMNS, expected_header=_HEADER):
    # Lock the CSV itself, not a sidecar. Close releases the lock on both OSes.
    with path.open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        header = stream.readline()
        # A first write can be interrupted even before the header is complete.
        if expected_header.startswith(header):
            prefix = expected_header[len(header):]
        elif header.rstrip(b"\r\n") == expected_header.rstrip(b"\r\n"):
            prefix = b""
        else:
            raise ValueError(f"Incompatible FIELD5 header: {path}")
        # At most one local day. Parse only possible matches, including
        # out-of-order reconciliation; a key may also occur as another timestamp.
        token = key.encode("ascii")
        seen = False
        for line in stream:
            if not line.endswith(b"\n"):
                stream.truncate(stream.tell() - len(line))
                stream.flush()
                os.fsync(stream.fileno())
                break
            if token in line:
                saved = next(csv.reader([line.decode("utf-8")], strict=True))
                if len(saved) != len(columns):
                    raise ValueError(f"Malformed FIELD5 record: {path}")
                if saved[len(GROVE_COLUMNS)] == key:
                    seen = True
        if seen:
            return False
        out["utc_at_flush"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        stream.seek(0, os.SEEK_END)
        stream.write(prefix + _line(out.get(k) for k in columns))
        stream.flush()
        os.fsync(stream.fileno())
        return True


def export_period(conn: sqlite3.Connection, period_key: str, dest: Path) -> bool:
    """Append one refreshed interval, returning True only for a newly written row.

    Use sqlite3.Row and the station's exact UTC seconds key ending in +00:00.
    Missing intervals and pending/retry recordings are deferred. Existing keys
    are immutable. No database writes, commits, schema changes or media reads.
    """
    start = datetime.fromisoformat(period_key)
    if not period_key.endswith("+00:00") or start.isoformat(timespec="seconds") != period_key:
        raise ValueError("Expected YYYY-MM-DDTHH:MM:SS+00:00")
    out = _period(conn, period_key, start)
    if out is None:
        return False
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    day = start.astimezone(CUIABA).date()
    if "bird_rank_1" in out:
        from pi4_global5 import FIELDS
        columns = COLUMNS + FIELDS
        return _append(dest / f"FIELD5-global-{day}.csv", period_key, out, columns, _line(columns))
    return _append(dest / f"FIELD5-{day}.csv", period_key, out)
