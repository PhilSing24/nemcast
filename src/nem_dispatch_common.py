"""Shared helpers for AEMO DISPATCHPRICE: download, unzip (zips of zips too), parse, one schema.

The ONE schema used by both the live feed (CSV in S3) and the training set (local Parquet):

  SETTLEMENTDATE       datetime  end of the 5-min interval, NEM time, ISO with +10:00
  REGIONID             text      NSW1 QLD1 VIC1 SA1 TAS1
  INTERVENTION         int       0 = market price (use this one), 1 = intervention run
  RRP                  float     energy price, $/MWh
  PRICE_STATUS         text      FIRM / NOT FIRM
  APCFLAG              int       1 = administered price cap applied
  MARKETSUSPENDEDFLAG  int       1 = market suspended
  LASTCHANGED          datetime  when AEMO last wrote the row, NEM time, ISO with +10:00

Key: SETTLEMENTDATE + REGIONID + INTERVENTION. Duplicates keep the latest LASTCHANGED.
"""
import csv
import io
import time
import zipfile
from datetime import datetime, timedelta, timezone

import requests

NEM_TZ = timezone(timedelta(hours=10))           # NEM time = AEST, no daylight saving
COLUMNS = ["SETTLEMENTDATE", "REGIONID", "INTERVENTION", "RRP", "PRICE_STATUS",
           "APCFLAG", "MARKETSUSPENDEDFLAG", "LASTCHANGED"]
KEY = ("SETTLEMENTDATE", "REGIONID", "INTERVENTION")
HEADERS = {"User-Agent": "nemcast-dispatchprice/1.0 (research; contact via project owner)"}

# Tables we keep, with the columns and their types. Columns are read by NAME from each file's
# 'I' row; a column missing from an older file (added later by AEMO) is left empty, never an error.
TABLES = {
    "dispatchprice": {
        "report": ("DISPATCH", "PRICE"),
        "columns": [("SETTLEMENTDATE", "time"), ("REGIONID", "text"), ("INTERVENTION", "int"),
                    ("RRP", "float"), ("PRICE_STATUS", "text"), ("APCFLAG", "int"),
                    ("MARKETSUSPENDEDFLAG", "int"), ("LASTCHANGED", "time")],
    },
    "dispatchregionsum": {
        "report": ("DISPATCH", "REGIONSUM"),
        "columns": [("SETTLEMENTDATE", "time"), ("REGIONID", "text"), ("INTERVENTION", "int"),
                    ("TOTALDEMAND", "float"), ("AVAILABLEGENERATION", "float"),
                    ("DISPATCHABLEGENERATION", "float"), ("NETINTERCHANGE", "float"),
                    ("SS_SOLAR_UIGF", "float"), ("SS_WIND_UIGF", "float"),
                    ("SS_SOLAR_CLEAREDMW", "float"), ("SS_WIND_CLEAREDMW", "float"),
                    ("BDU_CLEAREDMW_GEN", "float"), ("BDU_CLEAREDMW_LOAD", "float"),
                    ("BDU_ENERGY_STORAGE", "float"), ("LASTCHANGED", "time")],
    },
    # Interconnector flows and limits, every 5 min: is a region cut off from its neighbours?
    "dispatchinterconnectorres": {
        "report": ("DISPATCH", "INTERCONNECTORRES"),
        "key": ("SETTLEMENTDATE", "INTERCONNECTORID", "INTERVENTION"),
        "group": "INTERCONNECTORID",
        "columns": [("SETTLEMENTDATE", "time"), ("INTERCONNECTORID", "text"), ("INTERVENTION", "int"),
                    ("MWFLOW", "float"), ("METEREDMWFLOW", "float"), ("EXPORTLIMIT", "float"),
                    ("IMPORTLIMIT", "float"), ("MARGINALVALUE", "float"), ("EXPORTGENCONID", "text"),
                    ("IMPORTGENCONID", "text"), ("LASTCHANGED", "time")],
    },
    # AEMO's own forecast (all runs), kept only for leads of 30 min .. 5.5 h: the 1 h / 4 h baseline.
    "predispatchprice": {
        "report": ("PREDISPATCH", "REGION_PRICES"),
        "also": ("PREDISPATCHPRICE", "PRICE"),          # other table tags seen in archive files
        "require": ("PREDISPATCHSEQNO", "DATETIME", "RRP"),
        "time_key": "DATETIME",
        "key": ("PREDISPATCHSEQNO", "REGIONID", "INTERVENTION", "DATETIME"),
        "lead_min": (30, 330),
        "columns": [("PREDISPATCHSEQNO", "text"), ("RUN_DATETIME", "derived"), ("REGIONID", "text"),
                    ("INTERVENTION", "int"), ("DATETIME", "time"), ("RRP", "float"),
                    ("LEAD_MIN", "derived"), ("LASTCHANGED", "time")],
    },
    # AEMO's forecast of the regional summary (all runs), same leads: forecast demand, supply, wind/solar.
    "predispatchregionsum": {
        "report": ("PREDISPATCH", "REGION_SOLUTION"),
        "also": ("PREDISPATCHREGIONSUM", "REGIONSUM"),
        "require": ("PREDISPATCHSEQNO", "DATETIME", "TOTALDEMAND"),
        "time_key": "DATETIME",
        "key": ("PREDISPATCHSEQNO", "REGIONID", "INTERVENTION", "DATETIME"),
        "lead_min": (30, 330),
        "columns": [("PREDISPATCHSEQNO", "text"), ("RUN_DATETIME", "derived"), ("REGIONID", "text"),
                    ("INTERVENTION", "int"), ("DATETIME", "time"), ("LEAD_MIN", "derived"),
                    ("TOTALDEMAND", "float"), ("AVAILABLEGENERATION", "float"), ("DECAVAILABILITY", "float"),
                    ("NETINTERCHANGE", "float"), ("SS_SOLAR_UIGF", "float"), ("SS_WIND_UIGF", "float"),
                    ("SS_SOLAR_CLEAREDMW", "float"), ("SS_WIND_CLEAREDMW", "float"), ("LASTCHANGED", "time")],
    },
    # AEMO's reserve forecast (PDPASA, every half-hourly run), same leads, ONE row per run / interval / region.
    # The archive has run type OUTAGE_LRC only before Aug 2024, LOR only after Jul 2025, both in between.
    # On the 961,895 overlap rows (Aug 2024 - Jul 2025) the columns kept here were IDENTICAL in both run
    # types (LOR calculation done once per run), so the two are stitched: LOR where it exists, else OUTAGE_LRC.
    # Left out: SURPLUSCAPACITY / SURPLUSRESERVE / UIGF (differ by run type: OUTAGE_LRC uses POE90),
    # RESERVEREQ / CAPACITYREQ / RESERVECONDITION (empty after 30 Jul 2025), MAXSURPLUSRESERVE (no longer
    # populated), AGGREGATEPASAAVAILABILITY (definition changed Mar 2026).
    # RUN_DATETIME is AEMO's: the END of the run's first half hour, so the run starts ~30 min earlier.
    # LEAD_MIN is measured from that start (RUN_DATETIME - 30 min), like predispatch.
    # MW to LOR1 (feature) = MAXSPARECAPACITY - CALCULATEDLOR1LEVEL.
    "pdpasaregionsolution": {
        "report": ("PDPASA", "REGIONSOLUTION"),
        "file": "PDPASA_REGIONSOLUTION",  # AEMO file name (has an underscore, unlike the table key)
        "require": ("RUN_DATETIME", "INTERVAL_DATETIME", "LORCONDITION"),
        "time_key": "INTERVAL_DATETIME",
        "key": ("RUN_DATETIME", "RUNTYPE", "INTERVAL_DATETIME", "REGIONID"),
        "stitch": {"col": "RUNTYPE", "order": ("LOR", "OUTAGE_LRC")},   # then one row per key without RUNTYPE
        "lead_min": (30, 330),
        "run_from": "column",            # run start = RUN_DATETIME - 30 min
        "keep": {"RUNTYPE": ("LOR", "OUTAGE_LRC")},
        "daily_archive": False,          # not in DispatchIS_Reports: a month missing from MMSDM is reported, not filled
        "columns": [("RUN_DATETIME", "time"), ("RUNTYPE", "text"), ("INTERVAL_DATETIME", "time"),
                    ("REGIONID", "text"), ("LEAD_MIN", "derived"), ("LORCONDITION", "nint"),
                    ("MAXSPARECAPACITY", "float"), ("CALCULATEDLOR1LEVEL", "float"), ("CALCULATEDLOR2LEVEL", "float"),
                    ("DEMAND50", "float"), ("AGGREGATECAPACITYAVAILABLE", "float"), ("LASTCHANGED", "time")],
    },
}


def run_datetime(seqno):
    """PREDISPATCHSEQNO YYYYMMDDPP -> run time: trading day 04:00 + (PP - 1) x 30 min.
    PP 01 is labelled after its first period (ending 04:30) but the run is published at ~04:02:
    LASTCHANGED - (labelled time) was -28 min on 3.4 M rows, so the run time is the START of that period."""
    s = seqno.strip()
    return (datetime.strptime(s[:8], "%Y%m%d").replace(hour=4, tzinfo=NEM_TZ)
            + timedelta(minutes=30 * (int(s[8:]) - 1)))


def table_columns(table):
    return [c for c, _ in TABLES[table]["columns"]]


# ---------- HTTP ----------
PAUSE = 0.5          # seconds between downloads: NEMWeb blocks (403) clients that fetch too fast


def get(url, session, binary=False, tries=4, allow_404=False):
    for i in range(tries):
        try:
            r = session.get(url, headers=HEADERS, timeout=120)
            if allow_404 and r.status_code == 404:
                return None
            r.raise_for_status()
            time.sleep(PAUSE)
            return r.content if binary else r.text
        except requests.RequestException as e:
            if i == tries - 1:
                raise
            code = getattr(getattr(e, "response", None), "status_code", None)
            wait = 30 * (i + 1) if code in (403, 429, 503) else 3 * (i + 1)   # rate limit: back off longer
            print(f"  retry {i + 1} in {wait}s after error: {e}")
            time.sleep(wait)


# ---------- time ----------
def parse_aemo_time(s):
    """'2026/11/04 00:05:00' (NEM time) -> aware datetime in NEM time. Empty -> None."""
    s = (s or "").strip().strip('"')
    if not s:
        return None
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=NEM_TZ)
        except ValueError:
            pass
    raise ValueError(f"unknown AEMO time format: {s!r}")


def iso(dt):
    return dt.isoformat() if dt else ""          # 2026-11-04T00:05:00+10:00


def trading_day(nem_time):
    """AEMO trading day 04:00-04:00 NEM time, labelled by the date it starts.
    The interval ending 04:00 still belongs to the previous day."""
    return (nem_time.replace(tzinfo=None) - timedelta(hours=4, microseconds=1)).strftime("%Y-%m-%d")


def trading_day_bounds(day):
    """Trading day 'YYYY-MM-DD' -> (lo, hi): SETTLEMENTDATE in (lo, hi]."""
    lo = datetime.strptime(day, "%Y-%m-%d").replace(hour=4, tzinfo=NEM_TZ)
    return lo, lo + timedelta(days=1)


# ---------- parsing ----------
def iter_csv_texts(data, name="file"):
    """Yield (member_name, text stream) for every CSV inside data (bytes). Handles zips of zips."""
    if data[:2] != b"PK":
        yield name, io.StringIO(data.decode("utf-8", errors="replace"))
        return
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for m in z.namelist():
            low = m.lower()
            if low.endswith(".zip"):
                yield from iter_csv_texts(z.read(m), m)
            elif low.endswith(".csv"):
                with z.open(m) as f:
                    yield m, io.TextIOWrapper(f, encoding="utf-8", errors="replace", newline="")


def iter_records(text_stream, report=("DISPATCH", "PRICE"), also=(), require=()):
    """AEMO CSV: 'I' rows give column names, 'D' rows the data. Keep one table (e.g. DISPATCH / PRICE).
    Columns are read by NAME from the I row, so any data model version works.
    also: other accepted table tags; require: columns the header must have (guards against look-alikes)."""
    header, tag = None, None
    pkg, tab = report
    tabs = {tab, *also}
    for rec in csv.reader(text_stream):
        if not rec or rec[0] not in ("I", "D"):
            continue
        if rec[0] == "I":
            header, tag = None, None
            if len(rec) > 3 and rec[1].upper() == pkg and rec[2].upper() in tabs:
                h = [c.strip().upper() for c in rec[4:]]
                if all(c in h for c in require):
                    header, tag = h, (rec[1].upper(), rec[2].upper())
        elif header and len(rec) > 3 and (rec[1].upper(), rec[2].upper()) == tag:
            yield dict(zip(header, rec[4:]))


def iter_price_records(text_stream):
    return iter_records(text_stream, ("DISPATCH", "PRICE"))


def to_float(x):
    x = (x or "").strip()
    return float(x) if x else None


def normalise_table(r, table):
    """One raw AEMO record -> dict with the table's columns; a column absent from the file -> empty."""
    out = {}
    for col, kind in TABLES[table]["columns"]:
        v = r.get(col)
        if kind == "derived":
            continue
        if kind == "time":
            out[col] = parse_aemo_time(v)
        elif kind == "int":
            out[col] = to_int(v)
        elif kind == "nint":                      # integer that may be empty: kept empty, never 0
            out[col] = to_int(v) if (v or "").strip() else None
        elif kind == "float":
            out[col] = to_float(v)
        else:
            out[col] = (v or "").strip()
    return out


def table_rows(data, table, name="file", lo=None, hi=None):
    """All rows of one table in a downloaded file (bytes), optionally with its time key in (lo, hi].
    Predispatch: keeps only forecasts whose lead (DATETIME - run time) is inside the table's lead_min,
    checked on the raw text first so the ~10x larger raw file never sits in memory."""
    spec = TABLES[table]
    tkey = spec.get("time_key", "SETTLEMENTDATE")
    lead = spec.get("lead_min")
    from_seqno = spec.get("run_from", "seqno") == "seqno"
    keep = spec.get("keep", {})
    out = []
    for _, txt in iter_csv_texts(data, name):
        for r in iter_records(txt, spec["report"], spec.get("also", ()), spec.get("require", ())):
            if any((r.get(c) or "").strip().upper() not in vals for c, vals in keep.items()):
                continue
            t = parse_aemo_time(r.get(tkey))
            if (lo is not None and t <= lo) or (hi is not None and t > hi):
                continue
            if lead:
                run = (run_datetime(r["PREDISPATCHSEQNO"]) if from_seqno
                       else parse_aemo_time(r["RUN_DATETIME"]) - timedelta(minutes=30))
                m = int((t - run).total_seconds() // 60)
                if not lead[0] <= m <= lead[1]:
                    continue
            row = normalise_table(r, table)
            if lead:
                row["LEAD_MIN"] = m
                if from_seqno:
                    row["RUN_DATETIME"] = run
            out.append(row)
    return out


def to_int(x):
    x = (x or "").strip()
    return int(float(x)) if x else 0


def normalise(r):
    """One raw AEMO record -> dict in the shared schema (times as aware datetimes)."""
    return {
        "SETTLEMENTDATE": parse_aemo_time(r["SETTLEMENTDATE"]),
        "REGIONID": r["REGIONID"].strip(),
        "INTERVENTION": to_int(r.get("INTERVENTION")),
        "RRP": float(r["RRP"]),
        "PRICE_STATUS": (r.get("PRICE_STATUS") or "").strip(),
        "APCFLAG": to_int(r.get("APCFLAG")),
        "MARKETSUSPENDEDFLAG": to_int(r.get("MARKETSUSPENDEDFLAG")),
        "LASTCHANGED": parse_aemo_time(r.get("LASTCHANGED")),
    }


def price_rows(data, name="file", lo=None, hi=None):
    """All DISPATCHPRICE rows in a downloaded file (bytes), optionally SETTLEMENTDATE in (lo, hi]."""
    out = []
    for _, txt in iter_csv_texts(data, name):
        for r in iter_price_records(txt):
            row = normalise(r)
            sd = row["SETTLEMENTDATE"]
            if (lo is None or sd > lo) and (hi is None or sd <= hi):
                out.append(row)
    return out


def dedupe(rows, key=KEY):
    """Keep one row per key: the latest LASTCHANGED. Sorted by the key."""
    best = {}
    floor = datetime.min.replace(tzinfo=NEM_TZ)
    for r in rows:
        k = tuple(r[c] for c in key)
        if k not in best or (r["LASTCHANGED"] or floor) >= (best[k]["LASTCHANGED"] or floor):
            best[k] = r
    return [best[k] for k in sorted(best)]


def stitch(rows, key, col, order):
    """One row per key without `col`: the row whose `col` comes first in `order` (rows already deduped)."""
    rank = {v: i for i, v in enumerate(order)}
    sub = [c for c in key if c != col]
    best = {}
    for r in rows:
        k = tuple(r[c] for c in sub)
        if k not in best or rank.get(r[col], 99) < rank.get(best[k][col], 99):
            best[k] = r
    return [best[k] for k in sorted(best)]


def to_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(COLUMNS)
    for r in rows:
        w.writerow([iso(r["SETTLEMENTDATE"]), r["REGIONID"], r["INTERVENTION"], repr(r["RRP"]),
                    r["PRICE_STATUS"], r["APCFLAG"], r["MARKETSUSPENDEDFLAG"], iso(r["LASTCHANGED"])])
    return buf.getvalue()
