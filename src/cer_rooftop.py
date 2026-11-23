"""Source 5 — Clean Energy Regulator rooftop solar capacity by postcode,
joined to the ABS Postal Areas -> rooftop table.

Manual download first (stage 1 is manual):
  CER page "SRES postcode data - Installations - 2011 to present and totals"
  -> file "SGU-Solar - Installations - 2011 to present and totals" (CSV)
  Save it, unchanged, into data/raw/cer/

Run from the project root (~/nemcast):
    python src/cer_rooftop.py --file "data/raw/cer/<downloaded file>.csv" --asof 2026-01

--asof: capacity installed up to and including this month (point in time:
        use the month of the satellite timestamp, not today's total).

Output (data/reference/)
  rooftop_capacity_poa_<asof>.parquet / .csv
     poa_code, capacity_kw, state_code, nem_region, cross_border
     (+ installs, only when the file has installation counts)
"""
import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

POA = Path("data/reference/abs_poa_2021.parquet")
REF_DIR = Path("data/reference")
MONTH_RE = re.compile(r"^([A-Za-z]{3})\s+(\d{4})\s*-\s*(.+)$")   # "Jan 2011 - SGU Rated Output In kW"
MONTH_ONLY_RE = re.compile(r"^[A-Za-z]{3}\s+\d{4}$")               # "Jan 2011"
CAPACITY_FILE = False   # set in main() from the file name


def sidecar(path: Path) -> None:
    meta = {"file": path.name, "size_bytes": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "registered_at": datetime.now(timezone.utc).isoformat(),
            "source": "Clean Energy Regulator, SRES postcode data (manual download)"}
    path.with_suffix(".meta.json").write_text(json.dumps(meta, indent=2))


def load(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, dtype=str, encoding_errors="replace")
    df.columns = [c.strip() for c in df.columns]
    pc = next(c for c in df.columns if "postcode" in c.lower())
    df = df.rename(columns={pc: "poa_code"})
    # Leading zeros: NT postcodes are 08xx; spreadsheets often save them as 800.
    raw = df.poa_code.str.strip()
    df["poa_code"] = raw.str.extract(r"(\d+)")[0].str.zfill(4)
    bad = df.poa_code.isna() | (df.poa_code.str.len() != 4)
    if bad.any():
        print(f"  dropping {bad.sum()} rows without a valid postcode, e.g. {raw[bad].head(3).tolist()}")
    fixed = (raw.str.len() < 4) & ~bad
    if fixed.any():
        print(f"  restored leading zeros on {fixed.sum()} postcodes (e.g. {raw[fixed].iloc[0]} -> {df.poa_code[fixed].iloc[0]})")
    return df[~bad]


def to_number(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s.str.replace(",", "").str.strip(), errors="coerce").fillna(0)


def add_cols(df, cols):
    total = pd.Series(0.0, index=df.index)
    for c in cols:
        total = total + to_number(df[c])
    return total


def capacity_asof(df: pd.DataFrame, asof: pd.Period) -> pd.DataFrame:
    print("  first columns:", list(df.columns)[:5])
    monthly, unknown = [], set()
    for c in df.columns:
        m = MONTH_RE.match(c)
        if m:
            period = pd.Period(f"{m.group(1)} {m.group(2)}", freq="M")
            label = m.group(3).lower()
            if any(w in label for w in ("kw", "output", "capacity", "power")):
                kind = "kw"
            elif any(w in label for w in ("quantity", "install", "number", "count")):
                kind = "qty"
            else:
                kind = None
                unknown.add(m.group(3))
            if kind:
                monthly.append((c, period, kind))
    if unknown:
        print(f"  monthly column types not recognised: {sorted(unknown)}")
    kinds = {k for _, _, k in monthly}
    if "kw" not in kinds:
        # Unit not in the column names: the CER capacity file may label months
        # only by date. Treat unlabelled monthly columns as kW in that case.
        if CAPACITY_FILE:
            print("  no unit in monthly column names; capacity file, so reading them as kW")
            monthly = [(c, p, "kw") for c, p, k in monthly] or [
                (c, pd.Period(MONTH_ONLY_RE.match(c).group(0), freq="M"), "kw")
                for c in df.columns if MONTH_ONLY_RE.match(c)]
        if "kw" not in {k for _, _, k in monthly}:
            raise ValueError(f"No kW monthly columns found. Example column names: {list(df.columns)[:6]}")

    # 2001-2010 arrive as one 'Historic' total column; count it as before 2011.
    for c in df.columns:
        if "historic" in c.lower() or "2001" in c:
            lc = c.lower()
            kind = ("kw" if any(w in lc for w in ("kw", "output", "capacity", "power"))
                    else "qty" if any(w in lc for w in ("quantity", "install")) else
                    ("kw" if CAPACITY_FILE else None))
            if kind:
                monthly.append((c, pd.Period("2010-12", freq="M"), kind))
                print(f"  historic column counted as up to Dec 2010: {c!r} ({kind})")
    if not monthly:
        raise ValueError("No monthly columns found; check the file's column names: "
                         f"{list(df.columns)[:8]}")
    first, last = min(p for _, p, _ in monthly), max(p for _, p, _ in monthly)
    print(f"  monthly columns from {first} to {last}")
    if asof > last:
        print(f"  WARNING: --asof {asof} is after the last month in the file ({last})")

    keep_kw = [c for c, p, k in monthly if k == "kw" and p <= asof]
    keep_qty = [c for c, p, k in monthly if k == "qty" and p <= asof]
    out = pd.DataFrame({
        "poa_code": df.poa_code,
        "installs": add_cols(df, keep_qty).astype("int64"),
        "capacity_kw": add_cols(df, keep_kw).round(1),
    })
    # Same postcode can appear twice (e.g. after cleaning); add them up.
    out = out.groupby("poa_code", as_index=False).sum()
    if not keep_qty:
        # Capacity files carry kW only: do not write a column of fake zeros.
        out = out.drop(columns="installs")
        print("  no installation counts in this file: 'installs' column omitted")

    # Cross-check against the file's own total columns, if present.
    tot = [c for c in df.columns if c.lower().startswith("total") or c.lower().endswith("total")]
    tot = [c for c in tot if "quantity" not in c.lower()]
    if tot:
        file_total = to_number(df[tot[0]]).sum()
        all_kw = add_cols(df, [c for c, p, k in monthly if k == "kw"]).sum()
        print(f"  file total column {file_total/1e6:,.2f} GW vs sum of months {all_kw/1e6:,.2f} GW")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--asof", required=True, help="YYYY-MM, e.g. 2026-01")
    a = ap.parse_args()
    path, asof = Path(a.file), pd.Period(a.asof, freq="M")
    global CAPACITY_FILE
    CAPACITY_FILE = "capacity" in path.name.lower()
    if not CAPACITY_FILE:
        print("  NOTE: file name does not say 'capacity'; installations files have counts only, no kW")

    print(f"Reading {path.name}")
    sidecar(path)
    cap = capacity_asof(load(path), asof)
    print(f"  {len(cap):,} postcodes, {cap.capacity_kw.sum()/1e6:,.2f} GW installed up to {asof}")

    poa = pd.read_parquet(POA, columns=["poa_code", "state_code", "nem_region", "cross_border"])
    j = cap.merge(poa, on="poa_code", how="left", indicator=True)

    orphan = j[j._merge == "left_only"]
    if len(orphan):
        share = orphan.capacity_kw.sum() / j.capacity_kw.sum()
        print(f"\n  {len(orphan)} CER postcodes have no ABS Postal Area "
              f"({share:.2%} of capacity), e.g. {orphan.nlargest(5, 'capacity_kw').poa_code.tolist()}")
        print("  (typically PO-box-only or post-2021 postcodes; left out of the map, logged here)")

    rooftop = j[j._merge == "both"].drop(columns="_merge")
    print("\nRooftop capacity by NEM region (MW):")
    by = rooftop.groupby(rooftop.nem_region.fillna("not NEM")).capacity_kw.sum() / 1e3
    print(by.round(0).sort_values(ascending=False).to_string())

    REF_DIR.mkdir(parents=True, exist_ok=True)
    base = REF_DIR / f"rooftop_capacity_poa_{asof.strftime('%Y%m')}"
    rooftop.to_parquet(base.with_suffix(".parquet"), index=False)
    rooftop.to_csv(base.with_suffix(".csv"), index=False)
    print(f"\n-> {base}.parquet / .csv")


if __name__ == "__main__":
    main()
