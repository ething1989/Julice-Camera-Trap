"""Retry the already provisioned local reporter, never the recorder or uploader."""
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import threading
import time


REPORTER = Path("/usr/local/bin/julice-private-report.py")
ACCEPTED = Path("/opt/julice-releases/accepted")
STATUS = Path.home()/".local/share/juara-status/feed/pi5.json"
UNIT = "julice-private-report.service"


def due(release, previous, age, unit):
    if unit.get("ActiveState") not in ("inactive", "failed"):
        return False
    # A failed push may still have written a fresh JSON locally.
    return (unit.get("Result") != "success" or previous != release
            or not 0 <= age < 900)


def route():
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
        fields = line.split()
        if (len(fields) >= 4 and fields[:2] == ["wlan0", "00000000"]
                and int(fields[3], 16) & 1):
            return True
    return False


def retry(release):
    import fcntl
    if ACCEPTED.read_text().strip() != release or not route():
        return False
    with open("/run/julice-radio.lock") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        unit = dict(line.split("=", 1) for line in subprocess.check_output(
            ["/usr/bin/systemctl", "show", UNIT, "-p", "ActiveState", "-p", "Result"],
            text=True, timeout=5).splitlines() if "=" in line)
        previous, age = "", 0
        try:
            age = time.time() - STATUS.stat().st_mtime
            previous = json.loads(STATUS.read_bytes())["release"]
        except (FileNotFoundError, ValueError, KeyError):
            pass
        if not due(release, previous, age, unit):
            return False
        # Never import the reporter into the AI process (it changes umask).
        subprocess.run(["/usr/bin/python3", "-IB", str(REPORTER)],
                       check=True, timeout=55, stdin=subprocess.DEVNULL)
        return True


def loop(release):
    # Avoid the legacy 150 s timer and field AP; wait for the update probe.
    time.sleep(40)
    while True:
        try:
            phase = time.monotonic() % 600
            if 265 <= phase <= 515 and retry(release):
                logging.info("Private status retry completed")
                time.sleep(600)
                continue
        except Exception:
            logging.exception("Private status retry deferred")
            time.sleep(600)
            continue
        time.sleep(30)


def start(here):
    if (socket.gethostname() == "julice-pi5" and os.geteuid() != 0
            and REPORTER.is_file() and here.parent == ACCEPTED.parent):
        threading.Thread(target=loop, args=(here.name,), daemon=True,
                         name="status-retry").start()
