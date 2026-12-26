from __future__ import annotations

from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from functools import lru_cache
from tempfile import NamedTemporaryFile
import os
from pathlib import Path
from zoneinfo import ZoneInfo
import csv

from .acoustic_indices import ACOUSTIC_INDEX_COLUMNS
from .field_health import HEALTH_COLUMNS, interval_diagnostics
from .nonbird import COLUMNS as NONBIRD_COLUMNS, export_batch as nonbird_batch
from .perch import PERCH_CATEGORY_TERMS
from .sound import YAMNET_CATEGORY_TERMS
from .storage import DataStore, from_iso
from .taxonomy import RANKS as TAXON_RANKS
from .taxonomy import resolve_taxon, taxon_rank_value


MMHG_PER_INHG = 25.4
MAX_BIRD_CALL_COLUMNS = 90
CALL_COLUMNS = [f"Call {index}" for index in range(1, MAX_BIRD_CALL_COLUMNS + 1)]
YAMNET_CATEGORY_COLUMNS = [f"yamnet_{category}_score" for category in YAMNET_CATEGORY_TERMS]
PERCH_CATEGORY_COLUMNS = [f"perch_{category}_score" for category in PERCH_CATEGORY_TERMS]


@dataclass(frozen=True)
class CsvExportOptions:
    filename: str = "juara_station.csv"
    profile: str = "standard"
    include_photos: bool = True
    latitude: float | None = None
    longitude: float | None = None
    interval_seconds: int = 300
    birdnet_species_list_path: str | None = None

CSV_COLUMNS = [
    "timestamp",
    "timestamp_source",
    "system_event",
    "temperature_c_avg",
    "humidity_pct_avg",
    "pressure_inhg_avg",
    "lux_avg",
    "co2_ppm_avg",
    "pm1_0_ug_m3_avg",
    "pm2_5_ug_m3_avg",
    "pm10_ug_m3_avg",
    "particles_0_3_per_l_avg",
    "particles_0_5_per_l_avg",
    "cpu_temp_c_avg",
    "photos_taken",
    "bird_species_richness",
    "bird_total_calls",
    "bird_total_species",
    "bird_top_species",
    "bird_top_genus",
    "bird_top_genus_support",
    "bird_top_family",
    "bird_top_family_support",
    "bird_top_order",
    "bird_top_order_support",
    "bird_top_group",
    "bird_top_group_support",
    "bird_shannon_index",
    "bird_simpson_index",
    "bird_pielou_evenness",
    *ACOUSTIC_INDEX_COLUMNS,
    "yamnet_top_label",
    "yamnet_top_score",
    "yamnet_top_labels",
    *YAMNET_CATEGORY_COLUMNS,
    "yamnet_error",
    "perch_top_label",
    "perch_top_score",
    "perch_top_labels",
    *PERCH_CATEGORY_COLUMNS,
    "perch_top_genus",
    "perch_top_genus_support",
    "perch_top_family",
    "perch_top_family_support",
    "perch_top_order",
    "perch_top_order_support",
    "perch_top_group",
    "perch_top_group_support",
    "perch_error",
    "audio_status",
    "bird_calls_truncated",
    *CALL_COLUMNS,
    *HEALTH_COLUMNS,
    *NONBIRD_COLUMNS,
]

JUNE_CAMERA_TRAP_COLUMNS = [
    "Timestamp",
    "Time_Source",
    "Pi_Event",
    "Temp",
    "Humidity",
    "Lux",
    "mmHg",
    "Pi_cpu_temp",
    "lat",
    "lon",
    "Photos_Taken",
    "species_richness",
    "total_calls",
    "total_species",
    "top_species",
    "top_genus",
    "top_genus_support",
    "top_family",
    "top_family_support",
    "top_order",
    "top_order_support",
    "top_group",
    "top_group_support",
    "shannon_index",
    "simpsons_index",
    "pielou_evenness",
    *ACOUSTIC_INDEX_COLUMNS,
    "yamnet_top_label",
    "yamnet_top_score",
    "yamnet_top_labels",
    *YAMNET_CATEGORY_COLUMNS,
    "yamnet_error",
    "perch_top_label",
    "perch_top_score",
    "perch_top_labels",
    *PERCH_CATEGORY_COLUMNS,
    "perch_top_genus",
    "perch_top_genus_support",
    "perch_top_family",
    "perch_top_family_support",
    "perch_top_order",
    "perch_top_order_support",
    "perch_top_group",
    "perch_top_group_support",
    "perch_error",
    "Audio_status",
    *CALL_COLUMNS,
    "",
    "Errors",
]


def export_day_csv(
    store: DataStore,
    logs_dir: Path,
    local_day: datetime,
    zone: ZoneInfo,
    include_photos: bool = True,
    options: CsvExportOptions | None = None,
) -> Path:
    return export_main_csv(store, logs_dir, zone, include_photos=include_photos, options=options)


def export_main_csv(
    store: DataStore,
    logs_dir: Path,
    zone: ZoneInfo,
    include_photos: bool = True,
    options: CsvExportOptions | None = None,
) -> Path:
    if isinstance(include_photos, CsvExportOptions) and options is None:
        options = include_photos
        include_photos = options.include_photos
    options = options or CsvExportOptions(include_photos=include_photos)
    columns = list(JUNE_CAMERA_TRAP_COLUMNS if options.profile == "june2026trap" else CSV_COLUMNS)
    if not options.include_photos and "photos_taken" in columns:
        columns.remove("photos_taken")
    if not options.include_photos and "Photos_Taken" in columns:
        columns.remove("Photos_Taken")
    path = logs_dir / options.filename
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep a single read snapshot and a bounded taxonomy cache for the full export.
    @lru_cache(maxsize=4096)
    def resolve(name):
        return resolve_taxon(name, options.birdnet_species_list_path)

    output = NamedTemporaryFile("w", dir=path.parent, prefix=path.name + ".", suffix=".tmp",
                                encoding="utf-8", delete=False)
    tmp = Path(output.name)
    try:
        with output, store.connect() as conn:
            conn.execute("BEGIN")
            writer = csv.DictWriter(output, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            seconds = max(1, options.interval_seconds)
            batches = _interval_batches(conn, seconds)
            if options.profile != "june2026trap":
                batches = _include_sensor_bins(conn, batches, seconds)
            for batch in batches:
                _write_batch(writer, conn, batch, zone, options, resolve)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(tmp, path.stat().st_mode & 0o777 if path.exists() else 0o644)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    for old_path in logs_dir.glob("*_juara_station.csv"):
        old_path.unlink(missing_ok=True)
    _remove_bird_calls_csv(logs_dir)
    return path


def _interval_batches(conn, interval_seconds: int, size: int = 128):
    """Don't split event rows from the measurement they reference."""
    batch = []
    limit = None
    for row in conn.execute("SELECT * FROM intervals ORDER BY period_start_utc"):
        if limit and row["period_start_utc"] >= limit:
            yield batch
            batch = []
            limit = None
        batch.append(row)
        if len(batch) == size:
            start = _floor_interval_key(from_iso(row["period_start_utc"]), interval_seconds)
            limit = _iso_seconds(from_iso(start) + timedelta(seconds=interval_seconds))
    if batch:
        yield batch


def _include_sensor_bins(conn, batches, seconds):
    """Preserve measured bins skipped when a long recording crosses a boundary."""
    # A recording may start late in its bin. The station inserts its first
    # audio_event only when arecord returns (timeout: duration + 300 seconds).
    # Leave that time for the recorder before inferring a missing interval.
    cutoff = _floor_interval_key(datetime.now(timezone.utc) - timedelta(seconds=seconds + 300), seconds)
    bins = iter(conn.execute("""
        SELECT strftime('%Y-%m-%dT%H:%M:%S+00:00', bucket * ?, 'unixepoch') AS start
        FROM (SELECT CAST(strftime('%s', sampled_at_utc) AS INTEGER) / ? AS bucket
              FROM sensor_samples WHERE sampled_at_utc < ? GROUP BY bucket)
        ORDER BY bucket""", (seconds, seconds, cutoff)))
    missing = next(bins, None)
    template = dict.fromkeys(c[0] for c in conn.execute("SELECT * FROM intervals LIMIT 0").description)
    fields = ("temperature_c", "humidity_pct", "pressure_mmhg", "lux", "co2_ppm", "pm1_0_ug_m3",
              "pm2_5_ug_m3", "pm10_ug_m3", "particles_0_3_per_l", "particles_0_5_per_l", "cpu_temp_c")
    averages = ", ".join(f"AVG({key}) AS {key}_avg" for key in fields)

    def extra_rows(stop, existing):
        nonlocal missing
        extra = []
        while missing and (stop is None or missing[0] <= stop):
            key = missing[0]
            missing = next(bins, None)
            if key in existing:
                continue
            end = _iso_seconds(from_iso(key) + timedelta(seconds=seconds))
            if conn.execute("SELECT 1 FROM audio_events WHERE period_start_utc=?", (key,)).fetchone():
                continue
            measured = conn.execute(
                f"SELECT {averages} FROM sensor_samples WHERE sampled_at_utc>=? AND sampled_at_utc<?",
                (key, end),
            ).fetchone()
            extra.append(dict(template, **dict(measured), period_start_utc=key, period_end_utc=end,
                              timestamp_utc=key, timestamp_source="sensor_bin",
                              audio_status="no_recording_started", system_event="SENSOR_ONLY"))
            if len(extra) == 128:
                yield extra
                extra = []
        if extra:
            yield extra

    for batch in batches:
        rows = _coalesce_event_only_rows(batch, seconds)
        present = {row["period_start_utc"] for row in rows}
        for extra in extra_rows(rows[-1]["period_start_utc"], present):
            if extra[-1]["period_start_utc"] < rows[0]["period_start_utc"]:
                yield extra
            else:
                rows.extend(extra)
        yield sorted(rows, key=lambda row: row["period_start_utc"])
    yield from extra_rows(None, set())


def _write_batch(writer, conn, batch, zone, options, resolve):
    rows = _coalesce_event_only_rows(batch, options.interval_seconds)
    bounds = (rows[0]["period_start_utc"], rows[-1]["period_start_utc"])
    clause = " WHERE period_start_utc BETWEEN ? AND ? "
    pending = {r[0] for r in conn.execute(
        "SELECT period_start_utc FROM audio_events" + clause +
        "AND status='recorded' AND ai_status IN ('pending','retry')", bounds
    )}
    candidates = list(conn.execute(
        "SELECT * FROM bird_call_candidates" + clause + "ORDER BY period_start_utc, call_index, rank", bounds
    ))
    sounds = list(conn.execute(
        "SELECT * FROM sound_detections" + clause + "ORDER BY period_start_utc, source, rank, score DESC, label", bounds
    ))
    errors = list(conn.execute("SELECT * FROM sound_analysis_errors" + clause, bounds))
    call_rows_by_interval = _bird_call_rows_by_interval(candidates)
    taxon_rollups_by_interval = _bird_taxon_rollups_by_interval(candidates, resolve)
    yamnet_by_interval = _yamnet_summaries_by_interval(sounds)
    yamnet_errors_by_interval = _yamnet_errors_by_interval(errors)
    perch_by_interval = _perch_summaries_by_interval(sounds)
    perch_errors_by_interval = _perch_errors_by_interval(errors)
    perch_taxon_rollups_by_interval = _sound_taxon_rollups_by_interval(sounds, "perch", resolve)
    errors_by_interval = _errors_by_interval(conn.execute(
        "SELECT * FROM interval_errors" + clause + "ORDER BY period_start_utc, error, source, details", bounds
    ))
    health = {} if options.profile == "june2026trap" else interval_diagnostics(
        conn, rows, max(1, options.interval_seconds)
    )
    nonbirds = {} if options.profile == "june2026trap" else nonbird_batch(conn, bounds)
    for row in rows:
        if row["period_start_utc"] in pending:
            continue
        bird_calls = call_rows_by_interval.get(row["period_start_utc"])
        taxon_rollup = taxon_rollups_by_interval.get(row["period_start_utc"], {})
        yamnet_summary = yamnet_by_interval.get(row["period_start_utc"], {})
        yamnet_error = yamnet_errors_by_interval.get(row["period_start_utc"], "")
        perch_summary = perch_by_interval.get(row["period_start_utc"], {})
        perch_error = perch_errors_by_interval.get(row["period_start_utc"], "")
        perch_taxon_rollup = perch_taxon_rollups_by_interval.get(row["period_start_utc"], {})
        interval_errors = errors_by_interval.get(row["period_start_utc"], [])
        if options.profile == "june2026trap":
            writer.writerow(
                _row_to_june_csv(
                    row,
                    zone,
                    bird_calls,
                    taxon_rollup,
                    yamnet_summary,
                    yamnet_error,
                    perch_summary,
                    perch_error,
                    perch_taxon_rollup,
                    interval_errors,
                    options,
                )
            )
        else:
            exported = _row_to_csv(
                row, zone, bird_calls, taxon_rollup, yamnet_summary, yamnet_error,
                perch_summary, perch_error, perch_taxon_rollup,
            )
            exported.update(health[row["period_start_utc"]])
            exported.update(nonbirds.get(row["period_start_utc"], {}))
            writer.writerow(exported)


def _remove_bird_calls_csv(logs_dir: Path) -> None:
    (logs_dir / "juara_bird_calls.csv").unlink(missing_ok=True)
    for old_path in logs_dir.glob("*_juara_bird_calls.csv"):
        old_path.unlink(missing_ok=True)


def _coalesce_event_only_rows(rows, interval_seconds: int) -> list[dict]:
    interval = max(1, int(interval_seconds))
    by_key: dict[str, dict] = {}
    for row in rows:
        item = dict(row)
        key = item["period_start_utc"]
        if _is_event_only_row(item):
            floor_key = _floor_interval_key(from_iso(key), interval)
            if floor_key != key:
                item["period_start_utc"] = floor_key
                item["period_end_utc"] = _iso_seconds(from_iso(floor_key) + timedelta(seconds=interval))
                existing = by_key.get(floor_key)
                if existing is None:
                    by_key[floor_key] = item
                else:
                    existing["system_event"] = _append_csv_events(existing.get("system_event"), item.get("system_event"))
                continue
        existing = by_key.get(key)
        if existing is not None and _is_event_only_row(existing):
            item["system_event"] = _append_csv_events(existing.get("system_event"), item.get("system_event"))
        elif existing is not None:
            existing["system_event"] = _append_csv_events(existing.get("system_event"), item.get("system_event"))
            continue
        by_key[key] = item
    return [by_key[key] for key in sorted(by_key)]


def _is_event_only_row(row: dict) -> bool:
    if not row.get("system_event"):
        return False
    empty_fields = (
        "temperature_c_avg",
        "humidity_pct_avg",
        "pressure_mmhg_avg",
        "lux_avg",
        "co2_ppm_avg",
        "pm1_0_ug_m3_avg",
        "pm2_5_ug_m3_avg",
        "pm10_ug_m3_avg",
        "particles_0_3_per_l_avg",
        "particles_0_5_per_l_avg",
        "cpu_temp_c_avg",
        "bird_summary",
        "bird_species_richness",
        "bird_total_calls",
        "bird_total_species",
        "bird_top_species",
        "bird_shannon_index",
        "bird_simpson_index",
        "bird_pielou_evenness",
        "bird_call_cells",
        *ACOUSTIC_INDEX_COLUMNS,
        "audio_path",
        "animal_summary",
        "camera_status",
        "notes",
    )
    if any(row.get(field) not in (None, "") for field in empty_fields):
        return False
    if row.get("audio_status") not in (None, ""):
        return False
    numeric_zero_fields = ("photos_taken", "photos_kept", "photos_deleted_blank")
    return all(row.get(field) in (None, 0, "") for field in numeric_zero_fields)


def _floor_interval_key(value: datetime, interval_seconds: int) -> str:
    epoch = int(value.timestamp())
    floored = epoch - (epoch % interval_seconds)
    return _iso_seconds(datetime.fromtimestamp(floored, tz=value.tzinfo))


def _iso_seconds(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _append_csv_events(existing: str | None, event: str | None) -> str:
    parts = [part.strip() for part in (existing or "").replace("\n", ";").split(";") if part.strip()]
    for part in (event or "").replace("\n", ";").split(";"):
        value = part.strip()
        if value and value not in parts:
            parts.append(value)
    return ";".join(parts)


def _row_to_csv(
    row,
    zone: ZoneInfo,
    bird_calls: list[dict] | None = None,
    taxon_rollup: dict[str, dict] | None = None,
    yamnet_summary: dict | None = None,
    yamnet_error: str = "",
    perch_summary: dict | None = None,
    perch_error: str = "",
    perch_taxon_rollup: dict[str, dict] | None = None,
) -> dict[str, str | int | float | None]:
    timestamp = from_iso(row["timestamp_utc"]).astimezone(zone).strftime("%Y-%m-%dT%H:%M:%S")
    selected_calls, truncated = _selected_call_cells(bird_calls or [])
    output = {
        "timestamp": timestamp,
        "timestamp_source": row["timestamp_source"],
        "system_event": row["system_event"] or "",
        "temperature_c_avg": _round(row["temperature_c_avg"]),
        "humidity_pct_avg": _round(row["humidity_pct_avg"]),
        "pressure_inhg_avg": _round(_mmhg_to_inhg(row["pressure_mmhg_avg"])),
        "lux_avg": _round(row["lux_avg"]),
        "co2_ppm_avg": _round(row["co2_ppm_avg"]),
        "pm1_0_ug_m3_avg": _round(row["pm1_0_ug_m3_avg"]),
        "pm2_5_ug_m3_avg": _round(row["pm2_5_ug_m3_avg"]),
        "pm10_ug_m3_avg": _round(row["pm10_ug_m3_avg"]),
        "particles_0_3_per_l_avg": _round(row["particles_0_3_per_l_avg"]),
        "particles_0_5_per_l_avg": _round(row["particles_0_5_per_l_avg"]),
        "cpu_temp_c_avg": _round(row["cpu_temp_c_avg"]),
        "photos_taken": "" if row["system_event"] else row["photos_taken"] or 0,
        "bird_species_richness": row["bird_species_richness"] or "",
        "bird_total_calls": row["bird_total_calls"] or "",
        "bird_total_species": row["bird_total_species"] or "",
        "bird_top_species": row["bird_top_species"] or "",
        **_taxon_csv_values(taxon_rollup or {}, prefix="bird_"),
        "bird_shannon_index": _round(row["bird_shannon_index"]),
        "bird_simpson_index": _round(row["bird_simpson_index"]),
        "bird_pielou_evenness": _round(row["bird_pielou_evenness"]),
        **_acoustic_csv_values(row),
        **_yamnet_csv_values(yamnet_summary or {}, yamnet_error),
        **_perch_csv_values(perch_summary or {}, perch_error, perch_taxon_rollup or {}),
        "audio_status": row["audio_status"] or "",
        "bird_calls_truncated": "" if row["system_event"] else truncated,
    }
    for index, column in enumerate(CALL_COLUMNS):
        output[column] = selected_calls[index]["cell"] if index < len(selected_calls) else ""
    return output


def _row_to_june_csv(
    row,
    zone: ZoneInfo,
    bird_calls: list[dict] | None = None,
    taxon_rollup: dict[str, dict] | None = None,
    yamnet_summary: dict | None = None,
    yamnet_error: str = "",
    perch_summary: dict | None = None,
    perch_error: str = "",
    perch_taxon_rollup: dict[str, dict] | None = None,
    interval_errors: list[str] | None = None,
    options: CsvExportOptions | None = None,
) -> dict[str, str | int | float | None]:
    options = options or CsvExportOptions(profile="june2026trap")
    timestamp = from_iso(row["timestamp_utc"]).astimezone(zone).strftime("%m/%d/%y %H:%M.%S")
    selected_calls, _truncated = _selected_call_cells(bird_calls or [])
    errors = list(interval_errors or [])
    if row["notes"]:
        errors.extend(str(row["notes"]).split("; "))
    output = {
        "Timestamp": timestamp,
        "Time_Source": _june_time_source(row["timestamp_source"]),
        "Pi_Event": _june_event(row["system_event"] or ""),
        "Temp": _round(row["temperature_c_avg"]),
        "Humidity": _round(row["humidity_pct_avg"]),
        "Lux": _round(row["lux_avg"]),
        "mmHg": _round(row["pressure_mmhg_avg"]),
        "Pi_cpu_temp": _round(row["cpu_temp_c_avg"]),
        "lat": _round(options.latitude),
        "lon": _round(options.longitude),
        "Photos_Taken": "" if row["system_event"] else row["photos_taken"] or 0,
        "species_richness": row["bird_species_richness"] or "",
        "total_calls": row["bird_total_calls"] or "",
        "total_species": row["bird_total_species"] or "",
        "top_species": row["bird_top_species"] or "",
        **_taxon_csv_values(taxon_rollup or {}, prefix=""),
        "shannon_index": _round(row["bird_shannon_index"]),
        "simpsons_index": _round(row["bird_simpson_index"]),
        "pielou_evenness": _round(row["bird_pielou_evenness"]),
        **_acoustic_csv_values(row),
        **_yamnet_csv_values(yamnet_summary or {}, yamnet_error),
        **_perch_csv_values(perch_summary or {}, perch_error, perch_taxon_rollup or {}),
        "Audio_status": _june_audio_status(row["audio_status"] or ""),
        "": "",
        "Errors": "\n".join(error for error in errors if error),
    }
    for index, column in enumerate(CALL_COLUMNS):
        output[column] = selected_calls[index]["cell"] if index < len(selected_calls) else ""
    return output


def _june_time_source(value: str) -> str:
    mapping = {
        "gps": "GPS",
        "gps_rtc_corrected": "GPS",
        "gps_rtc_resync": "GPS",
        "rtc": "RTC",
        "estimated": "Pi CLK",
        "system": "Pi CLK",
        "backfill": "Pi CLK",
    }
    return mapping.get(value, value)


def _june_event(value: str) -> str:
    if ";" in value or "\n" in value:
        parts = [part.strip() for part in value.replace("\n", ";").split(";") if part.strip()]
        return "\n".join(_june_event(part) for part in parts)
    mapping = {
        "STATION_STARTED": "Pi Started",
        "STATION_SERVICE_RESTARTED": "Pi Restarted",
        "PI_RESTARTED": "Pi Restarted",
        "POSSIBLE_POWER_LOSS_RECOVERY": "Power Loss",
        "UNEXPECTED_STATION_RESTART_RECOVERY": "Power Loss",
        "GPS_COORDINATES": "GPS Cords",
        "PAST_COORDINATES": "Past Cords",
        "FALLBACK_COORDINATES": "Fallback Cords",
        "PARTIALLY_PROCESSED": "Partially Processed",
        "PROCESSING_INTERRUPTED": "Processing Interrupted",
        "PI_COOLDOWN": "Pi Cooldown",
    }
    return mapping.get(value, value)


def _june_audio_status(value: str) -> str:
    mapping = {
        "recorded": "Recorded",
        "recording_paused": "Recording paused",
        "error": "Failed",
        "purged_at_3am": "Recording purged",
        "missing_audio": "Failed",
        "interrupted_power_loss": "Recording purged",
        "planned_reboot_partial": "Recording purged",
        "processing_interrupted": "Failed",
    }
    return mapping.get(value, value)


def _round(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:.3f}"


def _acoustic_csv_values(row) -> dict[str, str | int | float | None]:
    output = {}
    integer_fields = {"acoustic_sample_rate_hz", "acoustic_n_fft", "acoustic_hop_length"}
    text_fields = {"acoustic_index_version", "acoustic_index_error"}
    for column in ACOUSTIC_INDEX_COLUMNS:
        value = row[column]
        if column in text_fields:
            output[column] = value or ""
        elif column in integer_fields:
            output[column] = value if value is not None else ""
        else:
            output[column] = _round(value)
    return output


def _taxon_csv_values(rollup: dict[str, dict], prefix: str) -> dict[str, str]:
    output: dict[str, str] = {}
    for rank in TAXON_RANKS:
        key = f"{prefix}top_{rank}"
        support_key = f"{prefix}top_{rank}_support"
        item = rollup.get(rank) or {}
        output[key] = item.get("summary", "")
        output[support_key] = _round(item.get("support"))
    return output


def _yamnet_csv_values(summary: dict, error: str = "") -> dict[str, str]:
    output = {
        "yamnet_top_label": summary.get("top_label", ""),
        "yamnet_top_score": _round(summary.get("top_score")),
        "yamnet_top_labels": summary.get("top_labels", ""),
        "yamnet_error": error,
    }
    categories = summary.get("categories", {})
    for category in YAMNET_CATEGORY_TERMS:
        output[f"yamnet_{category}_score"] = _round(categories.get(category))
    return output


def _perch_csv_values(summary: dict, error: str = "", taxon_rollup: dict[str, dict] | None = None) -> dict[str, str]:
    output = {
        "perch_top_label": summary.get("top_label", ""),
        "perch_top_score": _round(summary.get("top_score")),
        "perch_top_labels": summary.get("top_labels", ""),
        "perch_error": error,
    }
    categories = summary.get("categories", {})
    for category in PERCH_CATEGORY_TERMS:
        output[f"perch_{category}_score"] = _round(categories.get(category))
    output.update(_taxon_csv_values(taxon_rollup or {}, prefix="perch_"))
    return output


def _mmhg_to_inhg(value: float | None) -> float | None:
    if value is None:
        return None
    return value / MMHG_PER_INHG


def _bird_call_rows_by_interval(records) -> dict[str, list[dict]]:
    grouped: dict[tuple[str, int], list] = {}
    for row in records:
        key = (row["period_start_utc"], int(row["call_index"]))
        grouped.setdefault(key, []).append(row)

    output: dict[str, list[dict]] = {}
    for (period_start_utc, call_index), candidates in grouped.items():
        first = candidates[0]
        output.setdefault(period_start_utc, []).append(
            {
                "call_index": call_index,
                "top_confidence": first["confidence"],
                "cell": _call_cell(candidates),
            }
        )
    return output


def _bird_taxon_rollups_by_interval(records, resolve) -> dict[str, dict[str, dict]]:
    calls: dict[tuple[str, int], list] = {}
    for row in records:
        key = (row["period_start_utc"], int(row["call_index"]))
        calls.setdefault(key, []).append(row)

    interval_rank_scores: dict[str, dict[str, dict[str, list[float]]]] = {}
    for (period_start_utc, _call_index), candidates in calls.items():
        for rank in TAXON_RANKS:
            scores: dict[str, float] = {}
            for candidate in candidates:
                taxon = resolve(candidate["species"])
                label = taxon_rank_value(taxon, rank)
                if not label:
                    continue
                confidence = candidate["confidence"] if candidate["confidence"] is not None else 0.0
                scores[label] = scores.get(label, 0.0) + float(confidence)
            if not scores:
                continue
            label, support = sorted(scores.items(), key=lambda item: (-item[1], item[0]))[0]
            capped_support = min(1.0, support)
            interval_rank_scores.setdefault(period_start_utc, {}).setdefault(rank, {}).setdefault(label, []).append(
                capped_support
            )

    output: dict[str, dict[str, dict]] = {}
    for period_start_utc, ranks in interval_rank_scores.items():
        output[period_start_utc] = {}
        for rank, label_scores in ranks.items():
            label, supports = sorted(
                label_scores.items(),
                key=lambda item: (-len(item[1]), -(sum(item[1]) / len(item[1]) if item[1] else 0.0), item[0]),
            )[0]
            avg_support = sum(supports) / len(supports) if supports else None
            output[period_start_utc][rank] = {
                "label": label,
                "calls": len(supports),
                "support": avg_support,
                "summary": _format_taxon_summary(label, len(supports), avg_support),
            }
    return output


def _sound_taxon_rollups_by_interval(
    records,
    source: str,
    resolve,
) -> dict[str, dict[str, dict]]:
    interval_rank_scores: dict[str, dict[str, dict[str, list[float]]]] = {}
    for row in records:
        if row["source"] != source:
            continue
        label_text = _common_label_part(row["label"])
        taxon = resolve(label_text)
        score = float(row["score"] or 0.0)
        for rank in TAXON_RANKS:
            label = taxon_rank_value(taxon, rank)
            if not label:
                continue
            interval_rank_scores.setdefault(row["period_start_utc"], {}).setdefault(rank, {}).setdefault(
                label,
                [],
            ).append(score)

    output: dict[str, dict[str, dict]] = {}
    for period_start_utc, ranks in interval_rank_scores.items():
        output[period_start_utc] = {}
        for rank, label_scores in ranks.items():
            label, scores = sorted(
                label_scores.items(),
                key=lambda item: (-max(item[1] or [0.0]), -sum(item[1] or [0.0]), item[0]),
            )[0]
            support = max(scores) if scores else None
            output[period_start_utc][rank] = {
                "label": label,
                "calls": len(scores),
                "support": support,
                "summary": _format_taxon_summary(label, len(scores), support),
            }
    return output


def _common_label_part(label: str) -> str:
    if "_" in label:
        return label.split("_", 1)[1].strip()
    return label


def _format_taxon_summary(label: str, calls: int, support: float | None) -> str:
    if support is None:
        return f"{label}(Calls: {calls})"
    return f"{label}(Calls: {calls}, Support: {support * 100:.1f}%)"


def _yamnet_summaries_by_interval(records) -> dict[str, dict]:
    grouped: dict[str, list] = {}
    for row in records:
        if row["source"] != "yamnet":
            continue
        grouped.setdefault(row["period_start_utc"], []).append(row)

    output: dict[str, dict] = {}
    for period_start_utc, rows in grouped.items():
        rows = sorted(rows, key=lambda item: (int(item["rank"]), -(item["score"] or 0.0), item["label"]))
        categories = {category: 0.0 for category in YAMNET_CATEGORY_TERMS}
        labels = []
        for row in rows:
            score = row["score"]
            if row["category"] in categories:
                categories[row["category"]] = max(categories[row["category"]], float(score or 0.0))
            labels.append(_format_sound_label(row["label"], score))
        first = rows[0] if rows else None
        output[period_start_utc] = {
            "top_label": first["label"] if first else "",
            "top_score": first["score"] if first else None,
            "top_labels": "; ".join(labels),
            "categories": categories,
        }
    return output


def _perch_summaries_by_interval(records) -> dict[str, dict]:
    grouped: dict[str, list] = {}
    for row in records:
        if row["source"] != "perch":
            continue
        grouped.setdefault(row["period_start_utc"], []).append(row)

    output: dict[str, dict] = {}
    for period_start_utc, rows in grouped.items():
        rows = sorted(rows, key=lambda item: (int(item["rank"]), -(item["score"] or 0.0), item["label"]))
        categories = {category: 0.0 for category in PERCH_CATEGORY_TERMS}
        labels = []
        for row in rows:
            score = row["score"]
            if row["category"] in categories:
                categories[row["category"]] = max(categories[row["category"]], float(score or 0.0))
            labels.append(_format_sound_label(row["label"], score))
        first = rows[0] if rows else None
        output[period_start_utc] = {
            "top_label": first["label"] if first else "",
            "top_score": first["score"] if first else None,
            "top_labels": "; ".join(labels),
            "categories": categories,
        }
    return output


def _yamnet_errors_by_interval(records) -> dict[str, str]:
    return {
        row["period_start_utc"]: row["error"]
        for row in records
        if row["source"] == "yamnet"
    }


def _perch_errors_by_interval(records) -> dict[str, str]:
    return {
        row["period_start_utc"]: row["error"]
        for row in records
        if row["source"] == "perch"
    }


def _format_sound_label(label: str, score: float | None) -> str:
    if score is None:
        return label
    return f"{label} ({score * 100:.1f}%)"


def _errors_by_interval(records) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for row in records:
        grouped.setdefault(row["period_start_utc"], []).append(row["error"])
    return grouped


def _selected_call_cells(calls: list[dict]) -> tuple[list[dict], int]:
    if len(calls) <= MAX_BIRD_CALL_COLUMNS:
        return sorted(calls, key=lambda call: call["call_index"]), 0

    strongest = sorted(
        calls,
        key=lambda call: (
            -(call["top_confidence"] if call["top_confidence"] is not None else -1.0),
            call["call_index"],
        ),
    )[:MAX_BIRD_CALL_COLUMNS]
    return sorted(strongest, key=lambda call: call["call_index"]), len(calls) - MAX_BIRD_CALL_COLUMNS


def _call_cell(candidates) -> str:
    lines = []
    for row in candidates:
        confidence = row["confidence"]
        if confidence is None:
            lines.append(str(row["species"]))
        else:
            lines.append(f"{row['species']} ({confidence * 100:.1f}%)")
    return "\n".join(lines)
