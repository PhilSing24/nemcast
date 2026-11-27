"""Collect new AEMO market notices from NEMWeb and drop them as one CSV in S3.

Runs every 30 minutes (AWS Lambda + EventBridge, or cron on a laptop for testing).
Each run:
  1. lists https://nemweb.com.au/Reports/Current/Market_Notice/
     (one text file per notice: NEMITWEB1_MKTNOTICE_<YYYYMMDD>.R<notice_id>)
  2. keeps the notices with an ID above the last one processed (state file)
  3. downloads and parses each one: header fields + free-text "Reason"
  4. writes the notices into the folder of THEIR OWN trading day (when AEMO issued them):
     <out>/trading_day=YYYY-MM-DD/notices_YYYYMMDD_HHMM_<firstID>-<lastID>.csv
     (a normal run writes one file; a catch-up run spanning several days, one per day)
     (same folder layout as dispatchprice/; AEMO trading day = 04:00 to 04:00 NEM time)
  5. updates the state file only after the csv is written
     -> a failed or missed run is caught up by the next one; nothing is skipped.
  Nothing new -> no file (empty runs leave no trace except the log line).

Timestamps
  created_at_nem  : "Creation Date" in the notice, NEM time (fixed UTC+10)
  created_at_utc  : the same instant in UTC  -> the point-in-time key
  fetched_at_utc  : when this app downloaded it
  ingested_at     : not here, stamped by the platform at load

Usage (from ~/nemcast)
  pip install requests boto3
  python src/market_notices_app.py                       # local test -> data/raw/market_notices/
  python src/market_notices_app.py --since-hours 72      # first run: look back 3 days
  python src/market_notices_app.py --out s3://my-bucket/nem/market_notices
  python src/market_notices_app.py --since-hours 2000 --max-files 200   # backfill in batches of 200
  # Lambda: handler = market_notices_app.lambda_handler, env OUT=s3://..., schedule rate(30 minutes)

The notice text has line breaks and commas: every field is quoted (QUOTE_ALL).
If the platform's CSV reader can't handle line breaks inside a quoted field,
use --newlines escape (line breaks written as the two characters \\n).
"""
import argparse
import csv
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

BASE_URL = "https://nemweb.com.au/Reports/Current/Market_Notice/"   # case-sensitive since HTTPS (Apr 2026)
FILE_RE = re.compile(r"NEMITWEB1_MKTNOTICE_(\d{8})\.R(\d+)", re.I)
NEM_TZ = timezone(timedelta(hours=10))
HEADERS = {"User-Agent": "nemcast-market-notices/1.0 (research; contact via project owner)"}
PAUSE = 1.0          # seconds between notice downloads: NEMWeb answers 403 to clients that fetch too fast
BLOCK_WAITS = (30, 60, 120)   # after a 403/429 (rate limit): wait longer before each retry
COLUMNS = ["notice_id", "created_at_nem", "created_at_utc", "type_id", "type_description",
           "issue_date", "external_reference", "reason_text", "source_file", "fetched_at_utc"]
HEADER_KEYS = {"notice id": "notice_id", "notice type id": "type_id",
               "notice type description": "type_description", "issue date": "issue_date",
               "external reference": "external_reference", "creation date": "creation_date"}


# ---------- storage: local folder or s3://bucket/prefix ----------
class Store:
    def __init__(self, out: str):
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
        """None only if the file genuinely does not exist; any other error (e.g. AccessDenied) stops
        the run, so a permission problem can never be mistaken for a first run and re-send everything."""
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
        if self.s3:   # an S3 PUT is atomic: the object appears complete or not at all
            self.client.put_object(Bucket=self.bucket, Key=self._key(rel), Body=text.encode("utf-8"),
                                   ContentType="text/csv" if rel.endswith(".csv") else "application/json")
            return f"s3://{self.bucket}/{self._key(rel)}"
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")        # write under a temporary name, then rename
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(p)
        return str(p)


# ---------- NEMWeb ----------
def get(url, session, tries=4):
    """Download one URL. A 403/429 means NEMWeb is rate-limiting us: back off for 30 s, 1 min, 2 min.
    Other errors (network, 5xx): short waits."""
    for i in range(tries):
        try:
            r = session.get(url, headers=HEADERS, timeout=30)
            r.raise_for_status()
            return r.text
        except requests.RequestException as e:
            if i == tries - 1:
                raise
            code = getattr(getattr(e, "response", None), "status_code", None)
            wait = BLOCK_WAITS[min(i, len(BLOCK_WAITS) - 1)] if code in (403, 429) else 2 * (i + 1)
            print(f"  retry {i + 1} in {wait} s after error: {e}")
            time.sleep(wait)


def list_notices(base_url, session):
    """[(notice_id, file_date, file_name)] from the folder listing, sorted by ID."""
    html = get(base_url, session)
    found = {}
    for m in FILE_RE.finditer(html):
        found[int(m.group(2))] = (int(m.group(2)), m.group(1), m.group(0))
    return sorted(found.values())


def parse_notice(text):
    """Header 'Key : value' lines, then everything after 'Reason :' is the free text."""
    rec, lines = {}, text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    reason_at = None
    for i, line in enumerate(lines):
        if re.match(r"^\s*Reason\s*:", line, re.I):
            reason_at = i
            break
        m = re.match(r"^\s*([A-Za-z][A-Za-z ]+?)\s*:\s*(.*)$", line)
        if m and m.group(1).strip().lower() in HEADER_KEYS:
            rec[HEADER_KEYS[m.group(1).strip().lower()]] = re.sub(r"\s+", " ", m.group(2)).strip()
    body = []
    if reason_at is not None:
        first = re.sub(r"^\s*Reason\s*:\s*", "", lines[reason_at], flags=re.I)
        body = ([first] if first.strip() else []) + lines[reason_at + 1:]
    # drop separator lines and the footer
    body = [l.rstrip() for l in body if not re.fullmatch(r"\s*-{5,}\s*", l)]
    body = [l for l in body if l.strip().upper() not in ("END OF REPORT",)]
    rec["reason_text"] = "\n".join(body).strip()

    created = rec.pop("creation_date", "")
    m = re.match(r"(\d{2}/\d{2}/\d{4})\s+(\d{2}:\d{2}:\d{2})", created)
    if m:
        dt = datetime.strptime(" ".join(m.groups()), "%d/%m/%Y %H:%M:%S")
        rec["created_at_nem"] = dt.isoformat(sep=" ")
        rec["created_at_utc"] = (dt.replace(tzinfo=NEM_TZ).astimezone(timezone.utc)
                                 .replace(tzinfo=None).isoformat(sep=" "))
    return rec


def trading_day(nem_time: datetime) -> str:
    """AEMO trading day: 04:00 to 04:00 NEM time, labelled by the date it starts.
    00:00-04:00 belongs to the previous day; exactly 04:00 closes the previous day."""
    return (nem_time.replace(tzinfo=None) - timedelta(hours=4, microseconds=1)).strftime("%Y-%m-%d")


# ---------- one run ----------
def run(out, base_url=BASE_URL, since_hours=24, max_files=2000, newlines="keep", now=None, pause=PAUSE):
    now = now or datetime.now(timezone.utc)
    store = Store(out)
    state = json.loads(store.read_text("_state/last_notice.json") or "{}")
    last_id = state.get("last_notice_id")

    session = requests.Session()
    listing = list_notices(base_url, session)
    if not listing:
        raise RuntimeError(f"no notice files found at {base_url}: folder moved or renamed?")

    if last_id is None:   # first run: start from recent files only
        cutoff = (now.astimezone(NEM_TZ) - timedelta(hours=since_hours)).strftime("%Y%m%d")
        new = [x for x in listing if x[1] >= cutoff]
        print(f"First run (no state): taking files dated from {cutoff} (--since-hours {since_hours})")
    else:
        new = [x for x in listing if x[0] > last_id]
        if listing[0][0] > last_id + 1 and new:
            print(f"  WARNING: oldest listed notice is {listing[0][0]}, last processed {last_id}: "
                  "notices in between have left the Current folder -> recover them from the MMSDM archive")
    if len(new) > max_files:
        print(f"  {len(new)} new notices, capping this run at {max_files} (the rest next run)")
        new = new[:max_files]
    if not new:
        print(f"{now:%Y-%m-%d %H:%M} UTC  no new notices (last {last_id})")
        return None

    fetched = now.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")
    rows, failed = [], []
    if len(new) > 20:
        print(f"  downloading {len(new)} notices, {pause:g} s apart (about {len(new) * pause / 60:.0f} min)")
    for k, (nid, _, name) in enumerate(new):
        if k:
            time.sleep(pause)       # be polite: NEMWeb blocks (403) clients that download too fast
        try:
            rec = parse_notice(get(base_url + name, session))
        except Exception as e:      # stop at the first failure so the state never skips a notice
            failed.append((nid, str(e)))
            break
        rec.setdefault("notice_id", str(nid))
        if rec["notice_id"] != str(nid):
            print(f"  WARNING: file {name} says notice ID {rec['notice_id']}")
        rec.update(source_file=name, fetched_at_utc=fetched)
        if newlines == "escape":
            rec["reason_text"] = rec["reason_text"].replace("\\", "\\\\").replace("\n", "\\n")
        rows.append(rec)
    if not rows:
        raise RuntimeError(f"could not download notice {failed[0][0]}: {failed[0][1]}")

    # One file per trading day of the notices themselves (when AEMO issued them), so a folder
    # trading_day=X only ever holds notices issued on trading day X. A normal run writes one file;
    # a catch-up run spanning several days writes one per day.
    by_day = {}
    for r in rows:
        nem = r.get("created_at_nem")
        day = trading_day(datetime.fromisoformat(nem)) if nem else trading_day(now.astimezone(NEM_TZ))
        by_day.setdefault(day, []).append(r)
    stamp = now.astimezone(NEM_TZ)
    written = []
    for day, day_rows in sorted(by_day.items()):
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=COLUMNS, quoting=csv.QUOTE_ALL, lineterminator="\n", extrasaction="ignore")
        w.writeheader()
        w.writerows(day_rows)
        # ID range in the name: two runs can never overwrite each other
        rel = (f"trading_day={day}/notices_{stamp:%Y%m%d_%H%M}_"
               f"{day_rows[0]['notice_id']}-{day_rows[-1]['notice_id']}.csv")
        written.append((rel, store.write_text(rel, buf.getvalue()), len(day_rows)))

    new_last = int(rows[-1]["notice_id"])   # saved only after every file is written
    store.write_text("_state/last_notice.json", json.dumps(
        {"last_notice_id": new_last, "updated_at_utc": fetched, "last_files": [x[0] for x in written]}, indent=2))
    types = {}
    for r in rows:
        types[r.get("type_id", "?")] = types.get(r.get("type_id", "?"), 0) + 1
    print(f"{now:%Y-%m-%d %H:%M} UTC  {len(rows)} notices ({rows[0]['notice_id']}..{new_last})")
    for _, where, n in written:
        print(f"  {n:4d} -> {where}")
    print("  by type: " + ", ".join(f"{k} {v}" for k, v in sorted(types.items(), key=lambda kv: -kv[1])))
    if failed:
        print(f"  stopped at notice {failed[0][0]} ({failed[0][1]}): it will be retried next run")
    return [x[1] for x in written]


def lambda_handler(event, context):
    written = run(os.environ["OUT"], since_hours=int(os.environ.get("SINCE_HOURS", "24")),
                newlines=os.environ.get("NEWLINES", "keep"))
    return {"written": written}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="data/raw/market_notices", help="local folder or s3://bucket/prefix")
    ap.add_argument("--base-url", default=BASE_URL)
    ap.add_argument("--since-hours", type=int, default=24, help="look-back for the very first run only")
    ap.add_argument("--max-files", type=int, default=2000)
    ap.add_argument("--newlines", choices=["keep", "escape"], default="keep")
    ap.add_argument("--pause", type=float, default=PAUSE, help="seconds between notice downloads (default 1)")
    a = ap.parse_args()
    run(a.out, a.base_url, a.since_hours, a.max_files, a.newlines, pause=a.pause)


if __name__ == "__main__":
    sys.exit(main())
