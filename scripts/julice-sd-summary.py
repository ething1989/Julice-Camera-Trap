"""Store independent five-minute environmental means on SD even if AI is offline."""
import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
import sqlite3
import sys
from zoneinfo import ZoneInfo

from juara_station.paths import atomic_replace_text


def export(state, now):
    columns = ("temperature_c", "humidity_pct", "pressure_mmhg", "lux", "cpu_temp_c", "co2_ppm")
    aggregates = ",".join(f"round(avg({c}),4),count({c})" for c in columns)
    out = state / "environment-5min"
    out.mkdir(exist_ok=True)
    with sqlite3.connect(f"file:{state}/station.sqlite3?mode=ro", uri=True, timeout=10) as db:
        for offset in (0, 1):
            start = (now - timedelta(days=offset)).replace(hour=0, minute=0, second=0, microsecond=0)
            end = min(start + timedelta(days=1), now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0))
            rows = db.execute(f"""
                SELECT cast(strftime('%s',sampled_at_utc) AS integer)/300 AS bin,
                       count(*), {aggregates} FROM sensor_samples
                WHERE sampled_at_utc>=? AND sampled_at_utc<? GROUP BY bin ORDER BY bin
            """, [t.astimezone(timezone.utc).isoformat() for t in (start, end)]).fetchall()
            if not rows:
                continue
            buf = StringIO()
            writer = csv.writer(buf)
            writer.writerow(["period_start_local", "samples"] + [c+s for c in columns for s in ("_mean","_n")])
            for b, *values in rows:
                writer.writerow([datetime.fromtimestamp(b * 300, now.tzinfo).isoformat(), *values])
            path = out / f"{start.date()}.csv"
            if path.exists():
                old = path.read_bytes()
                if old == buf.getvalue().encode():
                    continue
                if len(old.splitlines()) > len(rows) + 1:
                    raise ValueError(f"Refusing to shorten {path}")
            atomic_replace_text(path, buf.getvalue())


if __name__ == "__main__":
    export(Path(sys.argv[1]), datetime.now(ZoneInfo("America/Cuiaba")))
