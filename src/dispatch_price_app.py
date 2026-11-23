"""Collect new 5-minute dispatch prices from NEMWeb and drop them as CSV in S3 (live feed).

Runs every 5 minutes (cron on a laptop/server, or AWS Lambda + EventBridge).
Each run:
  1. lists https://nemweb.com.au/Reports/Current/DispatchIS_Reports/
     (one zip per 5-min interval, kept ~2 days: PUBLIC_DISPATCHIS_<YYYYMMDDHHMM>_<id>.zip)
  2. takes the intervals after the last one processed (state file)
     - gap older than the Current folder (app was off > ~2 days, or the first backfill):
       the missing days come from the daily zips in Reports/Archive/DispatchIS_Reports/
  3. keeps table DISPATCH/PRICE, the 8 shared columns (see nem_dispatch_common.py)
  4. writes one CSV per trading day touched:
     <out>/trading_day=YYYY-MM-DD/dispatchprice_<YYYYMMDD_HHMM of the last interval>.csv
  5. updates the state file only after every CSV is written
     -> a failed or missed run is caught up by the next one; nothing is skipped.

Usage (from ~/nemcast)
  pip install requests boto3
  python src/dispatch_price_app.py --start 2026-11-03                 # local test -> data/raw/dispatchprice/
  AWS_PROFILE=nemcast-writer python src/dispatch_price_app.py \\
      --out s3://nemcast-vendor-drop/nem/dispatchprice --start 2026-11-03   # first run: backfill
  AWS_PROFILE=nemcast-writer python src/dispatch_price_app.py \\
      --out s3://nemcast-vendor-drop/nem/dispatchprice                     # every 5 minutes after that
--start (a trading day) is only used when there is no state file yet.
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from nem_dispatch_common import (NEM_TZ, dedupe, get, iso, price_rows, to_csv, trading_day,
                                 trading_day_bounds)

CURRENT_URL = "https://nemweb.com.au/Reports/Current/DispatchIS_Reports/"   # case-sensitive
ARCHIVE_URL = "https://nemweb.com.au/Reports/Archive/DispatchIS_Reports/"
CUR_RE = re.compile(r"PUBLIC_DISPATCHIS_(\d{12})_\d+\.zip", re.I)
ARC_RE = re.compile(r"PUBLIC_DISPATCHIS_(\d{8})(?:_\d+)?\.zip", re.I)
STATE = "_state/last_dispatchprice.json"


# ---------- storage: local folder or s3://bucket/prefix (same as the notices app) ----------
class Store:
    def __init__(self, out):
        self.s3 = out.startswith("s3://")
        if self.s3:
            import boto3
            self.client = boto3.client("s3")
            self.bucket, _, self.prefix = out[5:].partition("/")
            self.prefix = self.prefix.strip("/")
        else:
            self.root = Path(out)

    def _key(self, rel):
        return f"{self.prefix}/{rel}" if self.prefix else rel

    def read_text(self, rel):
        """None only if the file does not exist; any other error (e.g. AccessDenied) stops the run."""
        if self.s3:
            from botocore.exceptions import ClientError
            try:
                return self.client.get_object(Bucket=self.bucket, Key=self._key(rel))["Body"].read().decode()
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                    return None
                raise RuntimeError(f"cannot read state s3://{self.bucket}/{self._key(rel)}: {e}") from e
        p = self.root / rel
        return p.read_text() if p.exists() else None

    def write_text(self, rel, text):
        if self.s3:
            self.client.put_object(Bucket=self.bucket, Key=self._key(rel), Body=text.encode("utf-8"),
                                   ContentType="text/csv" if rel.endswith(".csv") else "application/json")
            return f"s3://{self.bucket}/{self._key(rel)}"
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(p)
        return str(p)


def stamp_to_dt(s):
    return datetime.strptime(s, "%Y%m%d%H%M").replace(tzinfo=NEM_TZ)


def list_files(url, pattern, session):
    html = get(url, session)
    return sorted({m.group(1): m.group(0) for m in pattern.finditer(html)}.items())


# ---------- one run ----------
def run(out, start=None, max_files=700, now=None):
    now = now or datetime.now(timezone.utc)
    store = Store(out)
    state = json.loads(store.read_text(STATE) or "{}")
    if state.get("last_settlementdate"):
        last = datetime.fromisoformat(state["last_settlementdate"])
    elif start:
        last = trading_day_bounds(start)[0]               # 04:00 of the start day: next interval 04:05
        print(f"First run (no state): backfilling from trading day {start}")
    else:
        raise SystemExit("No state file yet: give --start YYYY-MM-DD (first trading day to collect)")

    session = requests.Session()
    current = list_files(CURRENT_URL, CUR_RE, session)
    if not current:
        raise RuntimeError(f"no dispatch files at {CURRENT_URL}: folder moved or renamed?")
    oldest_current = stamp_to_dt(current[0][0])

    rows = []
    # gap older than what Current holds -> daily archive zips (zips of 5-min zips)
    if last < oldest_current - timedelta(minutes=5):
        need_from, need_to = last.date() - timedelta(days=1), oldest_current.date()
        days = [(d, n) for d, n in list_files(ARCHIVE_URL, ARC_RE, session)
                if need_from <= datetime.strptime(d, "%Y%m%d").date() <= need_to]
        print(f"  gap {iso(last)} .. {iso(oldest_current)}: {len(days)} archive day file(s)")
        if not days:
            raise RuntimeError("gap not covered by the daily archive (kept ~13 months): "
                               "use build_dispatchprice_history.py for older data")
        for d, name in days:
            rows += price_rows(get(ARCHIVE_URL + name, session, binary=True), name, lo=last)
            print(f"    {name}: {len(rows)} rows so far")

    todo = [(s, n) for s, n in current if stamp_to_dt(s) > last]
    if len(todo) > max_files:
        print(f"  {len(todo)} new interval files, capping this run at {max_files} (the rest next run)")
        todo = todo[:max_files]
    failed = None
    for s, name in todo:
        try:
            rows += price_rows(get(CURRENT_URL + name, session, binary=True), name, lo=last)
        except Exception as e:          # stop at the first failure: the state never skips an interval
            failed = (name, str(e))
            break
    if failed and todo and failed[0] == todo[0][1] and not rows:
        raise RuntimeError(f"could not download {failed[0]}: {failed[1]}")

    rows = dedupe(rows)
    if failed:   # keep only intervals strictly before the failed file, so it is retried next run
        cut = stamp_to_dt(CUR_RE.search(failed[0]).group(1))
        rows = [r for r in rows if r["SETTLEMENTDATE"] < cut]
    if not rows:
        print(f"{now:%Y-%m-%d %H:%M} UTC  no new intervals (last {iso(last)})")
        return None

    by_day = {}
    for r in rows:
        by_day.setdefault(trading_day(r["SETTLEMENTDATE"]), []).append(r)
    written = []
    for day, day_rows in sorted(by_day.items()):
        rel = f"trading_day={day}/dispatchprice_{day_rows[-1]['SETTLEMENTDATE']:%Y%m%d_%H%M}.csv"
        written.append((store.write_text(rel, to_csv(day_rows)), len(day_rows)))

    new_last = rows[-1]["SETTLEMENTDATE"]               # saved only after every file is written
    store.write_text(STATE, json.dumps({"last_settlementdate": iso(new_last),
                                        "updated_at_utc": now.replace(microsecond=0).isoformat()}, indent=2))
    print(f"{now:%Y-%m-%d %H:%M} UTC  {len(rows)} rows, {iso(rows[0]['SETTLEMENTDATE'])} .. {iso(new_last)}")
    for where, n in written:
        print(f"  {n:6d} -> {where}")
    if failed:
        print(f"  stopped at {failed[0]} ({failed[1]}): it will be retried next run")
    return [w for w, _ in written]


def lambda_handler(event, context):
    return {"written": run(os.environ["OUT"], start=os.environ.get("START"))}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="data/raw/dispatchprice", help="local folder or s3://bucket/prefix")
    ap.add_argument("--start", help="first trading day YYYY-MM-DD, used only when there is no state yet")
    ap.add_argument("--max-files", type=int, default=700)
    a = ap.parse_args()
    run(a.out, a.start, a.max_files)


if __name__ == "__main__":
    sys.exit(main())
