"""Build the history of AEMO market notices as ONE local Parquet file, in the SAME columns as the live
notices app (market_notices_app.py), so history and live can be stacked (Union) on the platform.

Source: AEMO MMSDM monthly archive, table MARKETNOTICEDATA (public market notices)
   .../MMSDM/YYYY/MMSDM_YYYY_MM/MMSDM_Historical_Data_SQLLoader/DATA/
      before Aug 2024: PUBLIC_DVD_MARKETNOTICEDATA_YYYYMM010000.zip
      from Aug 2024:   PUBLIC_ARCHIVE#MARKETNOTICEDATA#FILE01#YYYYMM010000.zip
   + MARKETNOTICETYPE (type -> description), from the last month available.

Mapping to the live schema
   notice_id          <- NOTICEID
   created_at_nem     <- EFFECTIVEDATE   (to CONFIRM with the report: should match the notice's "Creation Date")
   created_at_utc     <- created_at_nem - 10 h
   type_id            <- NOTICETYPE or TYPEID, whichever holds values like "RESERVE NOTICE" (chosen automatically)
   type_description   <- MARKETNOTICETYPE.DESCRIPTION
   issue_date         <- EFFECTIVEDATE as DD/MM/YYYY (text, like the live header)
   external_reference <- EXTERNALREFERENCE
   reason_text        <- REASON, decoded from base64 (AEMO stores at most 2,000 characters: long notices are cut)
   source_file        <- the MMSDM file name
   fetched_at_utc     <- when this script ran
Covers notices CREATED in trading days --start .. --end (04:00-04:00 NEM time).

Usage (from ~/nemcast)
  python src/build_market_notices_history.py --start 2023-01-01 --end 2026-10-31
  -> data/processed/market_notices/market_notices_20230101_20261031.parquet  + a check report
"""
import argparse
import base64
import binascii
import csv
import re
import sys
from urllib.parse import unquote
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from build_dispatchprice_history import MMSDM, cached, months
from nem_dispatch_common import get, iter_csv_texts, parse_aemo_time, trading_day_bounds

COLUMNS = ["notice_id", "created_at_nem", "created_at_utc", "type_id", "type_description",
           "issue_date", "external_reference", "reason_text", "source_file", "fetched_at_utc"]
NOT_PRICE_RELEVANT = {"PRICES SUBJECT TO REVIEW", "PRICES UNCHANGED", "MARKET SYSTEMS"}   # for the report only


def mmsdm_name(y, m, table):
    t = table.upper()
    if (y, m) >= (2024, 8):
        return f"PUBLIC_ARCHIVE#{t}#FILE01#{y}{m:02d}010000.zip"
    return f"PUBLIC_DVD_{t}_{y}{m:02d}010000.zip"


def records(data, name, required):
    """Rows of the one table in an MMSDM file whose header has all `required` columns (read by name)."""
    for _, txt in iter_csv_texts(data, name):
        header = None
        for rec in csv.reader(txt):
            if not rec:
                continue
            if rec[0] == "I":
                h = [c.strip().upper() for c in rec[4:]]
                header = h if all(c in h for c in required) else None
            elif rec[0] == "D" and header:
                yield dict(zip(header, rec[4:]))


_LIST = {}
CURRENT_NOTICES = "https://nemweb.com.au/Reports/Current/Market_Notice/"
ARCHIVE_NOTICES = "https://nemweb.com.au/Reports/Archive/Market_Notice/"


def listing(url, session):
    """File names in a NEMWeb folder listing (cached per run); None if the folder does not exist."""
    if url not in _LIST:
        html = get(url, session, allow_404=True)
        _LIST[url] = None if html is None else sorted(
            {unquote(h).rstrip("/").split("/")[-1] for h in re.findall(r'href="([^"]+)"', html, re.I)})
    return _LIST[url]


def fetch(table, y, m, cache, session):
    """The table's file for one month: the expected name first, else whatever the DATA listing has."""
    url = MMSDM.format(y=y, m=m)
    name = mmsdm_name(y, m, table)
    data = cached(url + name.replace("#", "%23"), cache / "mmsdm" / name.replace("#", "_"), session, allow_404=True)
    if data is not None:
        return name, data
    names = listing(url, session) or []
    alt = [n for n in names if re.search(table.upper() + r"(?![A-Z])", n.upper()) and n.lower().endswith(".zip")]
    for n in alt:
        data = cached(url + n.replace("#", "%23"), cache / "mmsdm" / n.replace("#", "_"), session, allow_404=True)
        if data is not None:
            return n, data
    return name, None


def decode_reason(s):
    """REASON is base64 in the archive ('QUVNTyBF...' = 'AEMO E...'). Decode it; plain text passes through."""
    s = (s or "").strip()
    if not s or " " in s or len(s) < 8:
        return s, False
    try:
        raw = base64.b64decode(s + "=" * (-len(s) % 4), validate=True)
    except (binascii.Error, ValueError):
        return s, False
    for enc in ("utf-8", "cp1252"):
        try:
            txt = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        return s, False
    printable = sum(ch.isprintable() or ch in "\r\n\t" for ch in txt) / max(len(txt), 1)
    return (txt, True) if printable > 0.95 else (s, False)


def probe_other_sources(missing, session):
    """Months not in the archive: show what the DATA folder holds and what NEMWeb's notice folders hold."""
    y, m = map(int, missing[0].split("-"))
    names = listing(MMSDM.format(y=y, m=m), session)
    print(f"\n  Probe for {missing[0]}:")
    if names is None:
        print("    DATA folder: not found")
    else:
        hits = [n for n in names if "NOTICE" in n.upper()]
        print(f"    DATA folder: {len(names)} files; with NOTICE in the name: {hits or 'none'}")
    for label, url in (("Current/Market_Notice", CURRENT_NOTICES), ("Archive/Market_Notice", ARCHIVE_NOTICES)):
        names = listing(url, session)
        if names is None:
            print(f"    {label}: folder not found")
            continue
        files = [n for n in names if "MKTNOTICE" in n.upper() or n.lower().endswith(".zip")]
        dates = sorted(d for n in files for d in re.findall(r"(20\d{6})", n))
        print(f"    {label}: {len(files):,} files" + (f", dates {dates[0]} .. {dates[-1]}" if dates else "")
              + (f"; e.g. {files[0]} .. {files[-1]}" if files else ""))


def type_descriptions(last_month, cache, session):
    """MARKETNOTICETYPE from the most recent month that has it (it changes rarely)."""
    y, m = last_month
    for _ in range(6):
        name, data = fetch("MARKETNOTICETYPE", y, m, cache, session)
        if data:
            out = {r["TYPEID"].strip(): (r.get("DESCRIPTION") or "").strip()
                   for r in records(data, name, ("TYPEID", "DESCRIPTION"))}
            print(f"  types: {len(out)} from {name}")
            return out
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    print("  types: MARKETNOTICETYPE not found -> type_description left empty")
    return {}


def build(start, end, cache, out_dir):
    lo, _ = trading_day_bounds(start)
    _, hi = trading_day_bounds(end)
    session = requests.Session()
    raw, missing = {}, []
    # notices are filed by month; take one month either side so none created in range is missed
    first = (lo - timedelta(days=31)).replace(day=1)
    for y, m in months(first, hi + timedelta(days=31)):
        name, data = fetch("MARKETNOTICEDATA", y, m, cache, session)
        if data is None:
            missing.append(f"{y}-{m:02d}")
            continue
        n = 0
        for r in records(data, name, ("NOTICEID", "REASON")):
            r["_FILE"] = name
            nid = r["NOTICEID"].strip()
            old = raw.get(nid)       # same notice in two files: keep the latest LASTCHANGED
            if old is None or (r.get("LASTCHANGED") or "") >= (old.get("LASTCHANGED") or ""):
                raw[nid] = r
            n += 1
        print(f"  {y}-{m:02d}: {name}  {n:,} notices")
    if missing:
        print(f"  not found (not published yet, or outside the archive): {', '.join(missing)}")
        probe_other_sources(missing, session)

    # which column holds "RESERVE NOTICE"-style types?
    def distinct(col):
        return {(r.get(col) or "").strip() for r in raw.values()} - {""}
    type_col = max(("NOTICETYPE", "TYPEID"), key=lambda c: len(distinct(c)))
    other_col = "TYPEID" if type_col == "NOTICETYPE" else "NOTICETYPE"
    descr = type_descriptions(months_last(hi), cache, session)

    fetched = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None).isoformat(sep=" ")
    rows, check = [], []
    for nid, r in raw.items():
        eff = parse_aemo_time(r.get("EFFECTIVEDATE"))
        if eff is None or not (lo < eff <= hi):
            continue
        lc = parse_aemo_time(r.get("LASTCHANGED"))
        tid = (r.get(type_col) or "").strip()
        reason, was_b64 = decode_reason(r.get("REASON"))
        reason = reason.replace("\r\n", "\n").replace("\r", "\n").strip()
        rows.append({
            "notice_id": int(nid),
            "created_at_nem": eff.replace(tzinfo=None),
            "created_at_utc": eff.astimezone(timezone.utc).replace(tzinfo=None),
            "type_id": tid,
            "type_description": descr.get(tid, ""),
            "issue_date": eff.strftime("%d/%m/%Y"),
            "external_reference": (r.get("EXTERNALREFERENCE") or "").strip(),
            "reason_text": reason,
            "source_file": r["_FILE"],
            "fetched_at_utc": fetched,
        })
        check.append({"notice_id": int(nid), "lag_min": (lc - eff).total_seconds() / 60 if lc else None,
                      "other": (r.get(other_col) or "").strip(), "len": len(reason),
                      "raw_len": len((r.get("REASON") or "").strip()), "b64": was_b64})

    import pandas as pd
    df = pd.DataFrame(rows, columns=COLUMNS).sort_values("notice_id").reset_index(drop=True)
    for c in ("created_at_nem", "created_at_utc"):
        df[c] = pd.to_datetime(df[c])                     # naive, like the live CSV
    df["fetched_at_utc"] = pd.to_datetime(df["fetched_at_utc"])
    for c in ("type_id", "type_description", "issue_date", "external_reference", "reason_text", "source_file"):
        df[c] = df[c].astype("string")

    out_dir = out_dir / "market_notices"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"market_notices_{start.replace('-', '')}_{end.replace('-', '')}.parquet"
    df.to_parquet(out, index=False)
    report(df, pd.DataFrame(check), type_col, other_col)
    print(f"\nWritten {len(df):,} notices x {len(COLUMNS)} columns -> {out}")
    return out


def months_last(hi):
    return hi.year, hi.month


def report(df, chk, type_col, other_col):
    print(f"\nCheck  {len(df):,} notices, IDs {df.notice_id.min()} .. {df.notice_id.max()}, "
          f"created {df.created_at_nem.min()} .. {df.created_at_nem.max()} NEM time")
    print(f"  type_id taken from {type_col}; {other_col} holds: "
          + ", ".join(f"{k} ({v:,})" for k, v in chk.other.value_counts().head(5).items()))
    print(f"  LASTCHANGED - EFFECTIVEDATE (min): median {chk.lag_min.median():.1f}, "
          f"5% {chk.lag_min.quantile(.05):.1f}, 95% {chk.lag_min.quantile(.95):.1f}, max {chk.lag_min.max():.0f}")
    print(f"  reason: {chk.b64.mean():.1%} were base64 and decoded; decoded length median {chk.len.median():.0f} chars; "
          f"stored field at the 2,000 limit (text likely cut): {(chk.raw_len >= 2000).sum():,}")
    print(f"  per year: " + ", ".join(f"{y}: {n:,}" for y, n in df.created_at_nem.dt.year.value_counts().sort_index().items()))
    print("  types:")
    for t, n in df.type_id.value_counts().items():
        flag = "   (filtered out by Rule_Extract)" if t in NOT_PRICE_RELEVANT else ""
        print(f"    {t:32s} {n:7,}{flag}")
    s = df[df.type_id.str.upper().str.contains("RESERVE", na=False)].head(1)
    if len(s):
        r = s.iloc[0]
        print(f"\n  sample {r.notice_id} | {r.created_at_nem} | {r.type_id} | {r.external_reference}\n  "
              + r.reason_text[:300].replace("\n", " | "))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="2023-01-01", help="first trading day")
    ap.add_argument("--end", default="2026-10-31", help="last trading day")
    ap.add_argument("--cache", default="data/raw/aemo_cache")
    ap.add_argument("--out-dir", default="data/processed")
    a = ap.parse_args()
    build(a.start, a.end, Path(a.cache), Path(a.out_dir))


if __name__ == "__main__":
    sys.exit(main())
