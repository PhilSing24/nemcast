"""Runs the daily ingestion on schedule, inside the container.

    python api/scheduler.py

Two runs a day, in NEM time (the container sets TZ=Australia/Brisbane, which is
AEST with no daylight saving — the same clock AEMO uses):

    04:20  dispatch     the trading day that closed at 04:00
    20:30  predispatch  the forecast covering tomorrow

After a successful dispatch run, the day's rows are delivered to S3 for the
platform to collect. The delivery only runs if NEMCAST_S3_BUCKET is set, so a
container without credentials still ingests normally and simply doesn't ship.

Kept deliberately simple: a loop that sleeps until the next run. No cron daemon,
no extra dependency, and the logs go straight to the container output.

On start-up it runs both modes once, so a freshly deployed container catches up
immediately instead of waiting up to 24 hours.
"""

import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DAILY = ROOT / "src" / "daily.py"
DROP = ROOT / "src" / "drop_s3.py"

SCHEDULE = [
    # The trading day closes at 04:00 and AEMO usually publishes that interval
    # within a minute or two. 04:20 leaves margin for a late file without
    # relying on the retries, and still lands well before the platform's
    # 05:00 ingestion run.
    (4, 20, "dispatch"),
    (20, 30, "predispatch"),   # covers tomorrow, decided at 20:00
]

# daily.py exits 0 on success, 2 on fetch errors. Python also exits 1 on an
# unhandled exception, so treating 1 as fine would log crashes as quiet days.
OK = {0}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("scheduler")


def _run(label: str, cmd: list) -> int:
    log.info("starting %s", label)
    started = time.monotonic()
    result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    elapsed = time.monotonic() - started

    for line in result.stdout.strip().splitlines():
        log.info("  %s", line)
    for line in result.stderr.strip().splitlines():
        log.warning("  %s", line)

    level = logging.INFO if result.returncode in OK else logging.ERROR
    log.log(level, "%s finished in %.0fs, exit %d", label, elapsed, result.returncode)
    return result.returncode


# A failed run used to wait a full day for its next slot. The common failure
# is AEMO publishing a few minutes late, or a transient network error on the
# S3 upload — both fixed by trying again shortly. Bounded, with growing gaps:
# three attempts over about 40 minutes, then give up and let the next day's
# run recover it (daily.py's lookback window and the drop's two-day overlap
# both reach back far enough to heal a single missed day).
RETRY_DELAYS = [300, 600, 1500]        # 5 min, 10 min, 25 min


def _run_with_retry(label: str, cmd: list) -> int:
    for attempt, delay in enumerate([None] + RETRY_DELAYS):
        if delay is not None:
            log.warning("%s failed; retrying in %d min (attempt %d of %d)",
                        label, delay // 60, attempt + 1, len(RETRY_DELAYS) + 1)
            time.sleep(delay)
        code = _run(label, cmd)
        if code in OK:
            if attempt:
                log.info("%s succeeded on attempt %d", label, attempt + 1)
            return code
    log.error("%s still failing after %d attempts; leaving it for the next run",
              label, len(RETRY_DELAYS) + 1)
    return code


def run(mode: str) -> int:
    code = _run_with_retry(mode, [sys.executable, str(DAILY), "--mode", mode])

    # Deliver only what the warehouse has actually accepted. Shipping after a
    # failed ingest would send yesterday's file again under today's key — a
    # delivery that looks complete and is silently stale.
    if mode == "dispatch" and code in OK:
        if os.environ.get("NEMCAST_S3_BUCKET"):
            _run_with_retry("drop_s3", [sys.executable, str(DROP)])
        else:
            log.info("NEMCAST_S3_BUCKET unset; skipping delivery")

    return code


def next_run(now: datetime):
    """The earliest scheduled (time, mode) strictly after now."""
    candidates = []
    for hour, minute, mode in SCHEDULE:
        t = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if t <= now:
            t += timedelta(days=1)
        candidates.append((t, mode))
    return min(candidates)


POLL_SECONDS = 60
LATE_MINUTES = 5


def main():
    log.info("scheduler up; catching up once before the first scheduled run")
    for _, _, mode in SCHEDULE:
        run(mode)

    when, mode = next_run(datetime.now())
    log.info("next: %s at %s", mode, when.strftime("%Y-%m-%d %H:%M"))

    # Wake every minute and compare against the wall clock, rather than sleeping
    # until the next run in one block. A single long sleep counts elapsed time
    # on a clock that stops while the machine is suspended or the VM is paused:
    # after a night with the lid closed, it was still waiting at 07:00 for a
    # 04:30 run.
    while True:
        time.sleep(POLL_SECONDS)
        now = datetime.now()
        if now < when:
            continue

        if now - when > timedelta(minutes=LATE_MINUTES):
            # Woke up late — possibly past more than one scheduled run. Run
            # every mode, as on start-up, so neither the actuals nor the
            # forecast is left waiting a full day for its next slot.
            log.warning("woke %.0f min late for %s; catching up all modes",
                        (now - when).total_seconds() / 60, mode)
            for _, _, m in SCHEDULE:
                run(m)
        else:
            run(mode)

        when, mode = next_run(datetime.now())
        log.info("next: %s at %s", mode, when.strftime("%Y-%m-%d %H:%M"))


if __name__ == "__main__":
    main()
