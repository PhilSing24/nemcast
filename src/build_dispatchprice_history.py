"""Build a training set of 5-minute AEMO dispatch data as ONE local Parquet file.

Tables (see TABLES in nem_dispatch_common.py for the columns kept):
  --table dispatchprice       8 columns: spot price per region (default)
  --table dispatchregionsum  15 columns: demand, supply, interchange, wind/solar, batteries
  --table dispatchinterconnectorres 11 columns: flow, import/export limits and binding constraint per interconnector
  --table predispatchprice    8 columns: AEMO's forecast price, every run, leads 30 min .. 5.5 h (baseline)
  --table predispatchregionsum 15 columns: AEMO's forecast demand/supply/wind/solar, same runs and leads
  --table pdpasaregionsolution 12 columns: AEMO's reserve forecast (LOR level, spare MW), LOR / OUTAGE_LRC stitched, same leads
Covers whole AEMO trading days: --start 04:05 .. day after --end 04:00 (NEM time, UTC+10).

Sources, per calendar month:
  1. MMSDM monthly archive (one zip per month and table)
     .../MMSDM/YYYY/MMSDM_YYYY_MM/MMSDM_Historical_Data_SQLLoader/DATA/
        before Aug 2024: PUBLIC_DVD_<TABLE>_YYYYMM010000.zip
        from Aug 2024:   PUBLIC_ARCHIVE#<TABLE>#FILE01#YYYYMM010000.zip
  2. month not published yet -> daily zips from Reports/Archive/DispatchIS_Reports/ (kept ~13 months)
  predispatchprice: every run is in .../MMSDM_Historical_Data_SQLLoader/PREDISP_ALL_DATA/ ; the file
  name is taken from that folder's listing (it changed in Aug 2024; FILE02.. parts are read too).
Downloads are cached in data/raw/aemo_cache/ so a re-run only fetches what is missing.

Usage (from ~/nemcast)
  pip install requests pandas pyarrow
  python src/build_dispatchprice_history.py --start 2023-01-01 --end 2026-10-31
  python src/build_dispatchprice_history.py --table dispatchregionsum --start 2023-01-01 --end 2026-10-31
  python src/build_dispatchprice_history.py --table pdpasaregionsolution --start 2023-01-01 --end 2026-10-31
  -> data/processed/<table>/<table>_YYYYMMDD_YYYYMMDD.parquet  + a check report
"""
import argparse
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import requests

from urllib.parse import unquote

from nem_dispatch_common import (KEY, NEM_TZ, TABLES, dedupe, get, stitch, table_columns, table_rows,
                                 trading_day_bounds)

MMSDM = "https://nemweb.com.au/Data_Archive/Wholesale_Electricity/MMSDM/{y}/MMSDM_{y}_{m:02d}/MMSDM_Historical_Data_SQLLoader/DATA/"
PREDISP_ALL = "https://nemweb.com.au/Data_Archive/Wholesale_Electricity/MMSDM/{y}/MMSDM_{y}_{m:02d}/MMSDM_Historical_Data_SQLLoader/PREDISP_ALL_DATA/"
ARCHIVE_URL = "https://nemweb.com.au/Reports/Archive/DispatchIS_Reports/"
ARC_RE = re.compile(r"PUBLIC_DISPATCHIS_(\d{8})(?:_\d+)?\.zip", re.I)
REGIONS = ["NSW1", "QLD1", "SA1", "TAS1", "VIC1"]


def mmsdm_name(y, m, table="dispatchprice"):
    t = TABLES.get(table, {}).get("file", table.upper())
    if (y, m) >= (2024, 8):
        return f"PUBLIC_ARCHIVE#{t}#FILE01#{y}{m:02d}010000.zip"
    return f"PUBLIC_DVD_{t}_{y}{m:02d}010000.zip"


def cached(url, path, session, allow_404=False):
    if path.exists() and path.stat().st_size > 0:
        return path.read_bytes()
    data = get(url, session, binary=True, allow_404=allow_404)
    if data is None:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return data


def months(lo, hi):
    y, m = lo.year, lo.month
    while (y, m) <= (hi.year, hi.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def build(start, end, cache, out_dir, table="dispatchprice"):
    lo, _ = trading_day_bounds(start)
    _, hi = trading_day_bounds(end)
    session = requests.Session()
    rows, missing_months, archive_listing = [], [], None

    if table.startswith("predispatch"):
        return build_predispatch(start, end, lo, hi, cache, out_dir, session, table)

    spec = TABLES[table]
    # a forecast table: a run made up to 5.5 h before lo can forecast an interval after lo
    first_month = lo - timedelta(hours=6) if spec.get("lead_min") else lo
    for y, m in months(first_month, hi):
        name = mmsdm_name(y, m, table)
        url = MMSDM.format(y=y, m=m) + name.replace("#", "%23")
        data = cached(url, cache / "mmsdm" / name.replace("#", "_"), session, allow_404=True)
        if data is None:
            if spec.get("daily_archive", True):
                missing_months.append((y, m))
                print(f"  {y}-{m:02d}: not in MMSDM yet -> daily archive")
            else:
                print(f"  {y}-{m:02d}: NOT in MMSDM yet -> month left empty  <- check")
            continue
        got = table_rows(data, table, name, lo, hi)
        rows += got
        print(f"  {y}-{m:02d}: MMSDM {len(got):,} rows")

    for y, m in missing_months:
        if archive_listing is None:
            archive_listing = dict((mm.group(1), mm.group(0)) for mm in ARC_RE.finditer(get(ARCHIVE_URL, session)))
        first = datetime(y, m, 1)
        nxt = datetime(y + (m == 12), m % 12 + 1, 1)
        # one extra day either side: day files follow trading days (04:00-04:00), not calendar days
        d = first - timedelta(days=1)
        last_day = min(nxt, hi.replace(tzinfo=None) + timedelta(days=1))   # don't fetch days past --end
        while d <= last_day:
            key = d.strftime("%Y%m%d")
            if key in archive_listing:
                data = cached(ARCHIVE_URL + archive_listing[key], cache / "dispatchis" / archive_listing[key], session)
                got = table_rows(data, table, archive_listing[key], max(lo, first.replace(tzinfo=NEM_TZ)),
                                 min(hi, nxt.replace(tzinfo=NEM_TZ)))
                rows += got
                print(f"    {key}: {len(got):,} rows")
            d += timedelta(days=1)

    return write(rows, table, start, end, lo, hi, out_dir)


_LISTINGS = {}


def predispatch_files(y, m, session, table="predispatchprice"):
    """The table's file(s) for one month, read from the PREDISP_ALL_DATA folder listing."""
    url = PREDISP_ALL.format(y=y, m=m)
    if url not in _LISTINGS:
        _LISTINGS[url] = get(url, session, allow_404=True)
    html = _LISTINGS[url]
    if html is None:
        return url, []
    names = sorted({unquote(h).split("/")[-1] for h in re.findall(r'href="([^"]+\.zip)"', html, re.I)})
    pat = re.escape(table.upper()) + r"(?![A-Z])"
    keep = [n for n in names if re.search(pat, n.upper()) and "SENSITIV" not in n.upper()]
    return url, keep


def table_tags(data, name):
    """(package, table) of every 'I' row in a file: to see what a file contains when nothing matched."""
    import csv as _csv
    from nem_dispatch_common import iter_csv_texts
    tags = set()
    for _, txt in iter_csv_texts(data, name):
        for rec in _csv.reader(txt):
            if rec and rec[0] == "I" and len(rec) > 2:
                tags.add((rec[1], rec[2]))
    return tags


def build_predispatch(start, end, lo, hi, cache, out_dir, session, table="predispatchprice"):
    rows = []
    # a run made up to 5.5 h before lo can forecast a period after lo: start one month early only if needed
    for y, m in months(lo - timedelta(hours=6), hi):
        url, files = predispatch_files(y, m, session, table)
        if not files:
            print(f"  {y}-{m:02d}: no {table.upper()} file in {url}  <- check, or not published yet")
            continue
        for name in files:
            data = cached(url + name.replace("#", "%23"), cache / "predisp_all" / name.replace("#", "_"), session)
            got = table_rows(data, table, name, lo, hi)
            if not got:
                print(f"    0 rows kept from {name}: table tags in the file: {sorted(table_tags(data, name))}")
            rows += got
            print(f"  {y}-{m:02d}: {name}  {len(got):,} rows kept (lead 30 min .. 5.5 h)")
    return write(rows, table, start, end, lo, hi, out_dir)


def write(rows, table, start, end, lo, hi, out_dir):
    import pandas as pd
    rows = dedupe(rows, TABLES[table].get("key", KEY))
    st = TABLES[table].get("stitch")
    if st:
        n = len(rows)
        rows = stitch(rows, TABLES[table]["key"], st["col"], st["order"])
        print(f"\n  stitched {st['col']}: {n:,} rows -> {len(rows):,} (one per key, preferring {' > '.join(st['order'])})")
    if not rows:
        raise SystemExit("no rows: nothing to write (check the table tags printed above)")
    cols = table_columns(table)
    df = pd.DataFrame(rows, columns=cols)
    for col, kind in TABLES[table]["columns"]:
        if kind == "time" or col == "RUN_DATETIME":
            df[col] = pd.to_datetime(df[col]).dt.tz_convert(NEM_TZ)      # aware, fixed +10:00 (NEM time)
        elif col == "LEAD_MIN":
            df[col] = df[col].astype("int64")
        elif kind == "int":
            df[col] = df[col].astype("int64")
        elif kind == "nint":
            df[col] = df[col].astype("Int64")                            # nullable: empty stays empty
        elif kind == "float":
            df[col] = df[col].astype("float64")                          # empty -> NaN (column not yet in AEMO files)
        else:
            df[col] = df[col].astype("string")

    out_dir = out_dir / table
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{table}_{start.replace('-', '')}_{end.replace('-', '')}.parquet"
    df.to_parquet(out, index=False)
    report(df, lo, hi, table)
    print(f"\nWritten {len(df):,} rows x {len(cols)} columns -> {out}")
    return out


def report_predispatch(df, lo, hi, table="predispatchprice"):
    mkt = df[df.INTERVENTION == 0]
    days = (hi - lo) / timedelta(days=1)
    print(f"\nCheck  periods {lo:%Y-%m-%d %H:%M} .. {hi:%Y-%m-%d %H:%M} NEM time ({days:,.0f} days)")
    print(f"  runs: {mkt.PREDISPATCHSEQNO.nunique():,} (48 per day expected: {48 * days:,.0f})")
    print(f"  intervention rows (INTERVENTION = 1): {int((df.INTERVENTION == 1).sum()):,}")
    print("  rows per lead (min): " + ", ".join(f"{k}: {v:,}" for k, v in mkt.LEAD_MIN.value_counts().sort_index().items()))
    lag = (mkt.LASTCHANGED - mkt.RUN_DATETIME).dt.total_seconds() / 60
    print(f"  LASTCHANGED - RUN_DATETIME (min): median {lag.median():.1f}, 5% {lag.quantile(.05):.1f}, 95% {lag.quantile(.95):.1f}")
    if table != "predispatchprice":
        print("\n  column                     filled   min        median     max")
        for c in [c for c, k in TABLES[table]["columns"] if k == "float"]:
            x = mkt[c]
            print(f"  {c:26s} {x.notna().mean():6.1%}  {x.min():10.1f} {x.median():10.1f} {x.max():10.1f}")
        return
    for reg in REGIONS:
        r = mkt[mkt.REGIONID == reg]
        for ld in (60, 90, 240, 270):
            x = r[r.LEAD_MIN == ld]
            print(f"  {reg:5s} lead {ld:3d}  {len(x):>8,} periods  negative {(x.RRP < 0).mean():6.1%}  "
                  f"spike>$300 {(x.RRP > 300).mean():5.1%}  min {x.RRP.min():9.2f}  max {x.RRP.max():9.2f}")


def report_pdpasa(df, lo, hi):
    """Checks for the stitched PDPASA table: completeness, and continuity where the run type switches (Aug 2024)."""
    days = (hi - lo) / timedelta(days=1)
    floats = [c for c, k in TABLES["pdpasaregionsolution"]["columns"] if k == "float"]
    print(f"\nCheck  intervals {lo:%Y-%m-%d %H:%M} .. {hi:%Y-%m-%d %H:%M} NEM time ({days:,.0f} days)")
    print(f"  runs: {df.RUN_DATETIME.nunique():,} (48 per day expected: {48 * days:,.0f})")
    print("  rows per lead (min): " + ", ".join(f"{k}: {v:,}" for k, v in df.LEAD_MIN.value_counts().sort_index().items()))
    for rt, g in df.groupby("RUNTYPE"):
        lag = (g.LASTCHANGED - g.RUN_DATETIME).dt.total_seconds() / 60
        print(f"  from {rt:10s} {len(g):>10,} rows  {g.INTERVAL_DATETIME.min():%Y-%m-%d}..{g.INTERVAL_DATETIME.max():%Y-%m-%d}  "
              f"LASTCHANGED - RUN_DATETIME median {lag.median():.1f} min (95% {lag.quantile(.95):.1f})")
    print("  LORCONDITION: " + ", ".join(f"{k} -> {v:,} rows" for k, v in df.LORCONDITION.value_counts(dropna=False).sort_index().items()))

    df = df.assign(MW_TO_LOR1=df.MAXSPARECAPACITY - df.CALCULATEDLOR1LEVEL)
    print("\n  column                     filled   min        median     max")
    for c in floats + ["MW_TO_LOR1"]:
        x = df[c]
        print(f"  {c:26s} {x.notna().mean():6.1%}  {x.min():10.1f} {x.median():10.1f} {x.max():10.1f}")

    print("\n  month    runs/day  from LOR  LOR>=1  LOR>=2  lowest fill   median MW to LOR1  10% MW to LOR1")
    mon = df.INTERVAL_DATETIME.dt.strftime("%Y-%m")
    for k, g in df.groupby(mon):
        nd = g.INTERVAL_DATETIME.dt.normalize().nunique()
        print(f"  {k}  {g.RUN_DATETIME.nunique() / nd:8.1f}  {(g.RUNTYPE == 'LOR').mean():8.0%}  "
              f"{(g.LORCONDITION >= 1).mean():6.2%}  {(g.LORCONDITION >= 2).mean():6.2%}  "
              f"{g[floats].notna().mean().min():10.1%}   {g.MW_TO_LOR1.median():17.0f}  {g.MW_TO_LOR1.quantile(.1):14.0f}")

    print("\n  region  rows        LOR>=1  LOR>=2  LOR3   median MW to LOR1  rows with MW to LOR1 < 0")
    for reg in REGIONS:
        r = df[df.REGIONID == reg]
        print(f"  {reg:6s}  {len(r):>10,}  {(r.LORCONDITION >= 1).mean():6.2%}  {(r.LORCONDITION >= 2).mean():6.2%}  "
              f"{int((r.LORCONDITION == 3).sum()):>5,}  {r.MW_TO_LOR1.median():17.0f}  {int((r.MW_TO_LOR1 < 0).sum()):>10,}")


def report(df, lo, hi, table):
    """Completeness and sanity checks, on market rows (INTERVENTION = 0)."""
    if table == "pdpasaregionsolution":
        return report_pdpasa(df, lo, hi)
    if table.startswith("predispatch"):
        return report_predispatch(df, lo, hi, table)
    mkt = df[df.INTERVENTION == 0]
    expected = int((hi - lo) / timedelta(minutes=5))
    group = TABLES[table].get("group", "REGIONID")
    print(f"\nCheck  {lo:%Y-%m-%d %H:%M} .. {hi:%Y-%m-%d %H:%M} NEM time, {expected:,} intervals per {group}")
    print(f"  intervention rows (INTERVENTION = 1): {int((df.INTERVENTION == 1).sum()):,}")
    if group == "INTERCONNECTORID":
        for ic, r in mkt.groupby("INTERCONNECTORID"):
            at_exp = (r.MWFLOW >= r.EXPORTLIMIT - 1).mean()
            at_imp = (r.MWFLOW <= r.IMPORTLIMIT + 1).mean()
            print(f"  {ic:12s} {len(r):>9,} rows  missing {expected - r.SETTLEMENTDATE.nunique():>6,}  "
                  f"{r.SETTLEMENTDATE.min():%Y-%m-%d}..{r.SETTLEMENTDATE.max():%Y-%m-%d}  "
                  f"flow {r.MWFLOW.min():7.0f}..{r.MWFLOW.max():6.0f}  export lim median {r.EXPORTLIMIT.median():6.0f}  "
                  f"import lim median {r.IMPORTLIMIT.median():6.0f}  at export lim {at_exp:5.1%}  at import lim {at_imp:5.1%}")
        return
    for reg in REGIONS:
        r = mkt[mkt.REGIONID == reg]
        line = f"  {reg:5s} {len(r):>9,} rows  missing {expected - r.SETTLEMENTDATE.nunique():>5,}"
        if table == "dispatchprice":
            line += (f"  negative {(r.RRP < 0).mean():6.1%}  spike>$300 {(r.RRP > 300).mean():5.1%}"
                     f"  min {r.RRP.min():9.2f}  max {r.RRP.max():9.2f}")
        print(line)
    for col, kind in TABLES[table]["columns"]:
        if kind == "int" and col != "INTERVENTION":
            vc = mkt[col].value_counts().sort_index()
            print(f"  {col}: " + ", ".join(f"{k} -> {v:,} rows" for k, v in vc.items()))
    floats = [c for c, k in TABLES[table]["columns"] if k == "float"]
    if table != "dispatchprice" and floats:
        print("\n  column                     filled   first filled   min        median     max")
        for c in floats:
            s = mkt[c]
            filled = s.notna()
            first = mkt.loc[filled, "SETTLEMENTDATE"].min() if filled.any() else None
            print(f"  {c:26s} {filled.mean():6.1%}   {first:%Y-%m-%d}   {s.min():10.1f} {s.median():10.1f} {s.max():10.1f}"
                  if first is not None else f"  {c:26s}   0.0%   never")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--table", default="dispatchprice", choices=sorted(TABLES))
    ap.add_argument("--start", default="2023-01-01", help="first trading day")
    ap.add_argument("--end", default="2026-10-31", help="last trading day")
    ap.add_argument("--cache", default="data/raw/aemo_cache")
    ap.add_argument("--out-dir", default="data/processed")
    a = ap.parse_args()
    build(a.start, a.end, Path(a.cache), Path(a.out_dir), a.table)


if __name__ == "__main__":
    sys.exit(main())
