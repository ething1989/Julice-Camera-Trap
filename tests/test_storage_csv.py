from datetime import datetime, timedelta, timezone
from pathlib import Path
import csv

from juara_station.csv_exporter import CsvExportOptions, export_day_csv, export_main_csv
from juara_station.storage import BirdCall, BirdCandidate, DataStore, SensorSample, SoundDetection


def test_julice_csv_has_sensor_bird_calls_and_no_photo_columns(tmp_path: Path):
    store = DataStore(tmp_path / "station.sqlite3")
    start = datetime(2026, 7, 3, 12, 0, tzinfo=timezone.utc)
    end = start + timedelta(minutes=5)
    store.insert_sensor_sample(
        SensorSample(
            sampled_at=start,
            temperature_c=25.2,
            humidity_pct=71.0,
            pressure_mmhg=755.4,
            lux=1200.0,
            cpu_temp_c=43.1,
        )
    )
    store.upsert_audio_event(start, "recorded", "/tmp/audio.wav", start, end, ai_status="done")
    store.save_bird_calls(
        start,
        [
            BirdCall(
                0.0,
                3.0,
                (
                    BirdCandidate("Hyacinth macaw", 0.82),
                    BirdCandidate("Blue-and-yellow macaw", 0.14),
                ),
            ),
            BirdCall(3.0, 6.0, (BirdCandidate("Hyacinth macaw", 0.64),)),
        ],
    )
    store.save_sound_detections(
        start,
        "yamnet",
        [
            SoundDetection("Bird vocalization, bird call, bird song", 0.91, category="bird"),
            SoundDetection("Insect", 0.24, category="insect"),
        ],
    )
    store.upsert_interval_summary(start, end, start, "gps")

    csv_path = export_main_csv(
        store,
        tmp_path,
        timezone.utc,
        CsvExportOptions(
            filename="Julice Camera Trap July 2026.csv",
            profile="julice_camera_trap",
            latitude=-16.68260,
            longitude=-56.90453,
        ),
    )

    rows = list(csv.DictReader(csv_path.open()))
    assert len(rows) == 1
    header = rows[0].keys()
    assert "photos_taken" not in header
    assert "animal_detections" not in header
    assert "co2_ppm_avg" not in header
    assert rows[0]["Timestamp"] == "07/03/26 12:00.00"
    assert rows[0]["mmHg"] == "755.400"
    assert rows[0]["lat"] == "-16.683"
    assert rows[0]["lon"] == "-56.905"
    assert rows[0]["top_species"] == "Hyacinth macaw(Calls: 2, Conf: 73.0%)"
    assert rows[0]["top_family"] == "Psittacidae(Calls: 2, Support: 80.0%)"
    assert rows[0]["yamnet_top_label"] == "Bird vocalization, bird call, bird song"
    assert rows[0]["yamnet_bird_score"] == "0.910"
    assert rows[0]["yamnet_insect_score"] == "0.240"
    assert rows[0]["Call 1"] == "Hyacinth macaw (82.0%)\nBlue-and-yellow macaw (14.0%)"
    assert rows[0]["Call 90"] == ""


def test_optional_co2_and_queued_audio(tmp_path):
    store = DataStore(tmp_path / "station.sqlite3")
    start = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
    end = start + timedelta(minutes=5)
    store.insert_sensor_sample(SensorSample(sampled_at=start, co2_ppm=502.0))
    store.upsert_audio_event(start, "recorded", "/tmp/sample.wav", start, end, ai_status="pending")
    store.upsert_interval_summary(start, end, start, "rtc")
    options = CsvExportOptions(profile="julice_camera_trap")
    path = export_main_csv(store, tmp_path, timezone.utc, options)
    assert not list(csv.DictReader(path.open()))
    assert len(store.list_intervals()) == 1
    store.upsert_audio_event(start, "recorded", "/tmp/sample.wav", start, end, ai_status="done")
    export_main_csv(store, tmp_path, timezone.utc, options)
    assert list(csv.DictReader(path.open()))[0]["co2_ppm_avg"] == "502.000"


def test_event_rows_coalesce_into_interval_without_sensor_data(tmp_path: Path):
    store = DataStore(tmp_path / "station.sqlite3")
    first = datetime(2026, 7, 3, 12, 1, tzinfo=timezone.utc)
    second = datetime(2026, 7, 3, 12, 2, tzinfo=timezone.utc)
    store.insert_system_event(first, "PI_RESTARTED")
    store.insert_system_event(second, "POSSIBLE_POWER_LOSS_RECOVERY")

    csv_path = export_main_csv(
        store,
        tmp_path,
        timezone.utc,
        CsvExportOptions(filename="Julice Camera Trap July 2026.csv", profile="julice_camera_trap"),
    )

    rows = list(csv.DictReader(csv_path.open()))
    assert len(rows) == 1
    assert rows[0]["Pi_Event"] == "Pi Restarted\nPower Loss"


def test_daily_export_limits_all_data_to_local_day_and_keeps_history(tmp_path):
    store = DataStore(tmp_path / "station.sqlite3")
    zone = timezone(timedelta(hours=-4))
    day = datetime(2025, 12, 22, tzinfo=zone)
    legacy = tmp_path / "Julice Camera Trap July 2026.csv"
    legacy.write_text("previous deployment")
    for offset in (-5, 0, 1435, 1440):
        t = day + timedelta(minutes=offset)
        end = t + timedelta(minutes=5)
        store.insert_sensor_sample(SensorSample(sampled_at=t, temperature_c=26.0))
        store.upsert_audio_event(t, "recorded", "test.wav", t, end, ai_status="done")
        store.save_sound_detections(t, "yamnet", [SoundDetection("Speech", 0.55)])
        store.upsert_interval_summary(t, end, t, "ntp")
    path = export_day_csv(store, tmp_path, day, zone,
                          CsvExportOptions(profile="julice_camera_trap", daily=True))
    assert path.name == "Julice-2025-12-22.csv"
    with path.open(newline="") as f:
        rows = list(csv.DictReader(f))
    assert [row["Timestamp"] for row in rows] == ["12/22/25 00:00.00", "12/22/25 23:55.00"]
    assert all(row["yamnet_top_label"] == "Speech" for row in rows)
    assert legacy.read_text() == "previous deployment"
