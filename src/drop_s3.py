"""Deliver the day's dispatch data to S3, the way a data vendor would.

    python src/drop_s3.py                    # deliver, using $NEMCAST_S3_BUCKET
    python src/drop_s3.py --dry-run          # write to data/drops/ instead
    python src/drop_s3.py --days 3           # widen the overlap window

Run after daily.py, from the scheduler. Reads the warehouse rather than
re-fetching from AEMO: daily.py has already done the fetching, the vintage
handling and the known_at stamping, and a second code path downloading the
same files would eventually disagree with the first.

Layout, one folder per trading day, one file per day per table:

    nem/dispatchprice/trading_day=2026-11-08/
        dispatchprice_20261109_040500.csv                  first delivery
        dispatchprice_20261109_040500.manifest.json
        dispatchprice_20261110_040500.csv                  restated
        dispatchprice_20261110_040500.manifest.json

Partitioned by the day the data covers, not by the day it was sent. A
restatement lands beside the version it replaces, so "which days do I have,
and which were restated" is a directory listing rather than a search through
manifests. The run stamp in the filename orders them; the latest wins.

Keys are never reused. A redelivery gets a new run time, so an object in S3
is immutable once written and the history of what was sent stays intact.

Three decisions worth knowing about:

  Timestamps carry their offset. AEMO publishes '2026/11/05 04:05:00' with
  nothing saying which clock that is; this writes '2026-11-05T04:05:00+10:00'.
  The digits are untouched — the offset states what the clock already meant,
  so the file still reconciles row-for-row against AEMO's own publications.
  Tested against the platform: with the offset present it stores a true
  instant; without it, it would have had to guess.

  The CSV carries market columns only. Provenance (source, known_at,
  ingested_at, source_file) is ours, not the vendor's, and belongs to the
  delivery rather than to the data. It goes in the manifest.

  Two time axes. SETTLEMENTDATE is when the interval happened; AS_OF is when
  this version of it was produced. A trading day that AEMO later revises is
  sent again, so the same intervals appear twice with different AS_OF. The
  consumer takes the latest, and can still reconstruct what was known at any
  past moment — which is what stops a model being trained on corrections that
  had not arrived yet.

  A wide window, but only what changed. Each run rebuilds the last fortnight
  of trading days and sends only those whose content differs from the last
  version delivered; the checksums live in _delivered.json. Corrections that
  arrive a week late are therefore caught, and an unchanged day costs nothing.
  A second file in a trading_day folder always means the data was restated,
  not that the container restarted.
"""

import argparse
import hashlib
import io
import json
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
WAREHOUSE = ROOT / "data" / "warehouse"
DRY_RUN_DIR = ROOT / "data" / "drops"

# What was last delivered for each table and trading day, so an unchanged day
# is not sent again. Lives on the warehouse volume, which survives container
# rebuilds — in the data directory it would be lost on every deploy and every
# restart would re-send the window.
STATE = WAREHOUSE / "_delivered.json"

NEM = ZoneInfo("Australia/Brisbane")     # AEST, UTC+10, no daylight saving
NEM_OFFSET = "+10:00"

DATASET = "nem"
TABLES = ["dispatchprice", "dispatchregionsum"]

# What a complete trading day holds, used as the manifest's expected_rows.
INTERVALS_PER_DAY = 288
REGIONS = ("NSW1", "QLD1", "SA1", "TAS1", "VIC1")

# How many of the most recent trading days in the window must be complete.
# Beyond this, a missing or short day is reported but does not fail the run.
RECENT_DAYS = 2

TIME_COL = "SETTLEMENTDATE"
KEY_COLS = ["SETTLEMENTDATE", "REGIONID", "INTERVENTION"]

# Ours, not the vendor's. Stripped from the CSV, summarised in the manifest.
PROVENANCE = ["source", "known_at", "known_at_kind", "ingested_at",
              "source_file", "vintage"]

# Which source wins when the same interval arrives from more than one feed.
# Same ranking as v_price_final, so the delivery agrees with the warehouse
# views rather than quietly preferring something else.
SOURCE_RANK = {"mmsdm": 3, "report_archive": 2, "report_current": 1}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("drop_s3")


# ----------------------------------------------------------------- selection

def trading_day(ts):
    """AEMO's trading day runs 04:05 -> 04:00, so it starts 4h05m late."""
    return (ts - pd.Timedelta(minutes=245)).dt.date


def window(now, days):
    """The trading days to deliver: the one that just closed, plus overlap.

    At the 04:30 run, the trading day that ended at 04:00 this morning is
    the one labelled yesterday. Before 04:05 nothing has closed today, so
    step back one further.
    """
    last_closed = (now - timedelta(minutes=245)).date() - timedelta(days=1)
    return [last_closed - timedelta(days=i) for i in range(days)]


def load(table, days):
    """Rows for the given trading days, one per key, preferred source."""
    years = sorted({d.year for d in days})
    frames = []
    for year in years:
        path = WAREHOUSE / table / f"{year}.parquet"
        if path.exists():
            frames.append(pd.read_parquet(path))
        else:
            log.warning("%s: no file for %s", table, year)
    if not frames:
        return pd.DataFrame()

    df = pd.concat(frames, ignore_index=True)
    df[TIME_COL] = pd.to_datetime(df[TIME_COL])
    df = df[trading_day(df[TIME_COL]).isin(days)].copy()
    if df.empty:
        return df

    # One row per key. Sort by preference, keep the first — stable, and it
    # leaves the chosen source visible for the manifest before we drop it.
    df["_rank"] = df["source"].map(SOURCE_RANK).fillna(0)
    df = (df.sort_values(KEY_COLS + ["_rank"], ascending=[True] * 3 + [False])
            .drop_duplicates(subset=KEY_COLS, keep="first"))
    df["_trading_day"] = trading_day(df[TIME_COL])
    return df.sort_values(KEY_COLS).reset_index(drop=True)


# ------------------------------------------------------------------ shaping

def to_csv_bytes(df, run_at):
    """Market columns only, timestamps carrying their offset."""
    out = df.drop(columns=[c for c in PROVENANCE + ["_rank", "_trading_day"]
                           if c in df], errors="ignore").copy()

    # strftime then append, rather than tz_localize and isoformat: the stored
    # values are naive NEM time, and localising them risks a library deciding
    # it knows better on a date near a transition. There is no transition in
    # this zone, but the intent is to copy digits, not to convert.
    out[TIME_COL] = out[TIME_COL].dt.strftime("%Y-%m-%dT%H:%M:%S") + NEM_OFFSET

    # When this version of the trading day was produced. The same value on
    # every row of the file, because the file is one statement: everything
    # known about this day at this moment.
    #
    # Two time axes, which is what a feed that restates needs. SETTLEMENTDATE
    # is when the interval happened; AS_OF is when we knew it. A day sent
    # twice gives two files with the same intervals and different AS_OF, so
    # the consumer can both take the latest version and reconstruct what was
    # known at any past moment — which is what keeps training honest.
    out["AS_OF"] = run_at.strftime("%Y-%m-%dT%H:%M:%S") + NEM_OFFSET

    buf = io.StringIO()
    out.to_csv(buf, index=False)
    return buf.getvalue().encode("utf-8"), out


def build_manifest(table, df, csv_bytes, key, run_at, day):
    """What the receiver needs to tell a complete delivery from a partial one."""
    sources = (df["source"].value_counts().to_dict()
               if "source" in df else {})

    # AEMO publishes every five minutes, so a two-day window draws on ~290
    # files. Listing them all turned the manifest into pages of filenames.
    # Per-row lineage already lives in the warehouse's source_file column;
    # what a delivery manifest needs is enough to reconcile and to trace back.
    files = (sorted(df["source_file"].unique().tolist())
             if "source_file" in df else [])
    source_files = {
        "count": len(files),
        "first": files[0] if files else None,
        "last": files[-1] if files else None,
    }
    if len(files) <= 10:
        source_files["files"] = files
    return {
        "dataset": DATASET,
        "table": table,
        "object": key,
        "created_at": run_at.strftime("%Y-%m-%dT%H:%M:%S") + NEM_OFFSET,
        "timezone": "NEM time (AEST, UTC+10, no daylight saving); "
                    "timestamps carry an explicit +10:00 offset",
        "trading_day": str(day),
        "rows": int(len(df)),
        # What a complete trading day holds: 288 five-minute intervals in each
        # of the five regions. The receiver can now tell "they sent everything
        # they had" from "they sent everything there should be" — the manifest
        # alone only ever answered the first.
        "expected_rows": INTERVALS_PER_DAY * len(REGIONS),
        "first_interval": df[TIME_COL].min().strftime("%Y-%m-%dT%H:%M:%S") + NEM_OFFSET,
        "last_interval": df[TIME_COL].max().strftime("%Y-%m-%dT%H:%M:%S") + NEM_OFFSET,
        "key_columns": KEY_COLS,
        "bytes": len(csv_bytes),
        "sha256": hashlib.sha256(csv_bytes).hexdigest(),
        "source_counts": sources,
        "source_files": source_files,
    }


# ------------------------------------------------------------------ delivery

def keys_for(table, day, run_at):
    """Partitioned by the trading day the file covers, not by when it was sent.

    A restated day lands in the folder for that day, beside the first version,
    so "which days do I have, and which were restated" is a directory listing.
    Ordering is by the run stamp in the filename: the latest wins. Explicit
    v1/v2 numbering would be clearer still, but it requires listing the bucket
    to know what exists, and the writing identity deliberately has no list
    permission.
    """
    stamp = run_at.strftime("%Y%m%d_%H%M%S")
    base = f"{DATASET}/{table}/trading_day={day}/{table}_{stamp}"
    return f"{base}.csv", f"{base}.manifest.json"


def load_state():
    if STATE.exists():
        try:
            return json.loads(STATE.read_text())
        except json.JSONDecodeError:
            # A corrupt state file should not stop a delivery. The cost of
            # losing it is one redundant re-send, not a missed day.
            log.warning("%s unreadable; treating every day as new", STATE)
    return {}


def save_state(state):
    tmp = STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(STATE)                   # atomic: never a half-written file


def put_local(key, body):
    path = DRY_RUN_DIR / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return str(path)


def put_s3(client, bucket, key, body, content_type):
    # A single PUT is atomic: the object becomes visible only once the upload
    # completes, so a reader can never see a half-written CSV. No temp-key
    # dance is needed — only the ordering below, manifest last.
    client.put_object(Bucket=bucket, Key=key, Body=body,
                      ContentType=content_type)
    return f"s3://{bucket}/{key}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14,
                    help="trading days to check each run, counting back from "
                         "the one just closed. Only days whose content has "
                         "changed are sent, so a wide window is nearly free "
                         "and catches corrections that arrive late.")
    ap.add_argument("--dry-run", action="store_true",
                    help=f"write under {DRY_RUN_DIR} instead of uploading")
    ap.add_argument("--bucket", default=os.environ.get("NEMCAST_S3_BUCKET"))
    ap.add_argument("--seed", action="store_true",
                    help="record these trading days as already delivered "
                         "without uploading, for days that are in S3 from "
                         "before the state file existed")
    ap.add_argument("--force", action="store_true",
                    help="deliver even if the file is identical to the last "
                         "one sent for that trading day")
    ap.add_argument("--asof", metavar="YYYY-MM-DD",
                    help="pretend the scheduled 04:05 run happened on this "
                         "date, to reproduce a delivery that was missed. The "
                         "key, the folder and the window all follow from it, "
                         "so the result is what that morning would have sent.")
    args = ap.parse_args()

    if not args.dry_run and not args.bucket:
        sys.exit("set NEMCAST_S3_BUCKET, or pass --bucket, or use --dry-run")

    client = None
    if not args.dry_run:
        import boto3                       # only needed for a real delivery
        client = boto3.client("s3")

    if args.asof:
        # 04:05 NEM, the scheduled slot — not midnight, which would fall
        # inside the previous trading day and shift the whole window.
        run_at = datetime.strptime(args.asof, "%Y-%m-%d").replace(hour=4, minute=5)
        log.info("backfilling as if run at %s", run_at.strftime("%Y-%m-%d %H:%M"))
    else:
        run_at = datetime.now(NEM).replace(tzinfo=None)

    days = window(run_at, args.days)
    log.info("considering trading days %s", ", ".join(str(d) for d in sorted(days)))

    state = load_state()
    failed = False
    sent = 0
    for table in TABLES:
        all_rows = load(table, days)
        if all_rows.empty:
            # An empty delivery is a signal, not a thing to upload. Uploading
            # a header-only CSV would look like a legitimate quiet day.
            log.error("%s: no rows for the delivery window — nothing sent", table)
            failed = True
            continue

        # One file per trading day, rather than one file spanning the window.
        # It makes the file self-describing, puts a restatement beside the
        # version it replaces, and gives each file a fixed expected row count
        # to reconcile against.
        # Only a recent day being absent or short is worth alerting on. The
        # window reaches back a fortnight to catch late corrections, so it
        # also reaches past the start of the warehouse and across days that
        # were always partial. Treating those as failures would make the job
        # exit non-zero every single run, and an alert that always fires is
        # an alert nobody reads.
        recent = set(sorted(days)[-RECENT_DAYS:])

        for day in sorted(days):
            df = all_rows[all_rows["_trading_day"] == day]
            if df.empty:
                if day in recent:
                    log.error("%s %s: no rows — not sent", table, day)
                    failed = True
                else:
                    log.debug("%s %s: no rows (outside history)", table, day)
                continue

            csv_bytes, shaped = to_csv_bytes(df, run_at)

            # Hash the data without AS_OF: that column changes on every run by
            # definition, so including it would make every day look changed
            # and defeat the check below.
            digest = hashlib.sha256(
                shaped.drop(columns=["AS_OF"]).to_csv(index=False).encode()
            ).hexdigest()

            # Send only what has changed. The scheduler catches up on every
            # start, and the window overlaps by design, so without this a
            # restart re-sends days that are byte-for-byte identical to what
            # the consumer already holds. A second file in a trading_day
            # folder should mean the data was restated, not that a container
            # bounced.
            if args.seed:
                # The file this code would produce for that day is identical
                # to the one already in S3, so its checksum is enough to mark
                # the day delivered — no need to fetch anything back.
                state[f"{table}/{day}"] = {
                    "sha256": digest,
                    "rows": int(len(df)),
                    "object": "(seeded, delivered before state was kept)",
                    "delivered_at": run_at.strftime("%Y-%m-%dT%H:%M:%S") + NEM_OFFSET,
                }
                save_state(state)
                log.info("%s %s: seeded, %d rows", table, day, len(df))
                continue

            previous = state.get(f"{table}/{day}")
            if previous and previous.get("sha256") == digest and not args.force:
                log.info("%s %s: unchanged since %s — not sent",
                         table, day, previous.get("delivered_at"))
                continue

            csv_key, man_key = keys_for(table, day, run_at)
            manifest = build_manifest(table, df, csv_bytes, csv_key, run_at, day)
            man_bytes = json.dumps(manifest, indent=2).encode("utf-8")

            if manifest["rows"] < manifest["expected_rows"]:
                # Still delivered — a short day is real data and withholding it
                # helps nobody. A recent one also fails the run, so the
                # scheduler retries and the alert fires rather than it being
                # found days later. An old short day is already known about.
                level = logging.ERROR if day in recent else logging.WARNING
                log.log(level, "%s %s: %d rows, expected %d — delivering short",
                        table, day, manifest["rows"], manifest["expected_rows"])
                if day in recent:
                    failed = True

            try:
                # CSV first, manifest last. The manifest's presence is what tells
                # a consumer the delivery is complete, so it must never arrive
                # before the thing it describes.
                where = (put_local(csv_key, csv_bytes) if args.dry_run
                         else put_s3(client, args.bucket, csv_key, csv_bytes, "text/csv"))
                (put_local(man_key, man_bytes) if args.dry_run
                 else put_s3(client, args.bucket, man_key, man_bytes, "application/json"))
            except Exception as exc:
                log.error("%s %s: delivery failed: %s", table, day, exc)
                failed = True
                continue

            log.info("%s %s: %d rows, %s .. %s -> %s",
                     table, day, manifest["rows"],
                     manifest["first_interval"], manifest["last_interval"], where)

            # Recorded only after both objects are up, so a failure halfway
            # leaves the day looking undelivered and the next run retries it.
            if not args.dry_run:
                state[f"{table}/{day}"] = {
                    "sha256": digest,
                    "rows": manifest["rows"],
                    "object": csv_key,
                    "delivered_at": manifest["created_at"],
                }
                save_state(state)
            sent += 1

    if not sent and not failed:
        log.info("nothing changed — no files sent")

    # 0 success, 2 delivery problem — same convention as daily.py, so the
    # scheduler can tell a bad day from a crash.
    sys.exit(2 if failed else 0)


if __name__ == "__main__":
    main()
