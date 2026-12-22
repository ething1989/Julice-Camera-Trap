from datetime import datetime, timezone

from juara_station.config import TimeConfig
from juara_station.storage import DataStore
from juara_station.timekeeper import TimeKeeper


class FakeTimeKeeper(TimeKeeper):
    def _system_synchronized(self):
        return False

    def __init__(self, config, store, gps, rtc):
        super().__init__(config, store)
        self.gps = gps
        self.rtc = rtc
        self.writes = []

    def _read_gps_time(self):
        return self.gps

    def _read_rtc_time(self):
        return self.rtc

    def _write_rtc_time(self, timestamp):
        self.writes.append(timestamp)


def test_uses_rtc_when_gps_is_very_different(tmp_path):
    store = DataStore(tmp_path / "state.sqlite3")
    gps = datetime(2026, 5, 10, 12, 10, tzinfo=timezone.utc)
    rtc = datetime(2026, 5, 10, 12, 0, tzinfo=timezone.utc)
    keeper = FakeTimeKeeper(TimeConfig(), store, gps, rtc)

    reading = keeper.now()

    assert reading.timestamp == rtc
    assert reading.source == "rtc"
    assert keeper.writes == []


def test_resyncs_rtc_after_three_large_gps_drifts(tmp_path):
    store = DataStore(tmp_path / "state.sqlite3")
    gps = datetime(2026, 5, 10, 12, 10, tzinfo=timezone.utc)
    rtc = datetime(2026, 5, 10, 12, 0, tzinfo=timezone.utc)
    keeper = FakeTimeKeeper(TimeConfig(), store, gps, rtc)

    keeper.now()
    keeper.now()
    reading = keeper.now()

    assert reading.timestamp == gps
    assert reading.source == "gps_rtc_resync"
    assert keeper.writes == [gps]


def test_missing_clocks_do_not_resume_old_deployment_timestamp(tmp_path, monkeypatch):
    store = DataStore(tmp_path / "station.sqlite3")
    store.update_time_state(datetime(2026, 7, 1, tzinfo=timezone.utc), 0)
    now = datetime(2026, 12, 22, 23, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("juara_station.timekeeper.utc_now", lambda: now)
    keeper = FakeTimeKeeper(TimeConfig(), store, None, None)
    assert keeper.now().timestamp == now
    keeper.rtc = datetime(2026, 7, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(keeper, "_system_synchronized", lambda: True)
    assert keeper.now().timestamp == now
    assert keeper.now().source == "ntp"


def test_corrects_rtc_for_one_to_five_minute_drift(tmp_path):
    store = DataStore(tmp_path / "state.sqlite3")
    gps = datetime(2026, 5, 10, 12, 3, tzinfo=timezone.utc)
    rtc = datetime(2026, 5, 10, 12, 0, tzinfo=timezone.utc)
    keeper = FakeTimeKeeper(TimeConfig(), store, gps, rtc)

    reading = keeper.now()

    assert reading.timestamp == gps
    assert reading.source == "gps_rtc_corrected"
    assert keeper.writes == [gps]
