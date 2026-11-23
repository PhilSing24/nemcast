"""When does each candidate column start carrying real values?

Reads the history parquets already built (no download) and prints, per month,
the share of rows where each column is filled (not null) and non-zero.

    python src/check_column_start.py
"""
import argparse

import pandas as pd

HIST = "{root}/{t}/{t}_20230101_20261031.parquet"
CHECKS = {
    "dispatchregionsum": ["BDU_ENERGY_STORAGE", "BDU_CLEAREDMW_GEN", "BDU_CLEAREDMW_LOAD",
                          "SS_WIND_CLEAREDMW", "SS_SOLAR_CLEAREDMW"],
    "dispatchinterconnectorres": ["MARGINALVALUE", "IMPORTGENCONID"],
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="data/processed")
    a = ap.parse_args()
    for table, cols in CHECKS.items():
        df = pd.read_parquet(HIST.format(root=a.root, t=table), columns=["SETTLEMENTDATE", *cols])
        month = pd.to_datetime(df.SETTLEMENTDATE).dt.strftime("%Y-%m")
        print(f"\n=== {table}: share of rows filled / non-zero, by month")
        out = {}
        for c in cols:
            s = df[c]
            filled = s.notna() & (s.astype(str).str.strip() != "")
            out[f"{c} filled"] = filled.groupby(month).mean()
            if pd.api.types.is_numeric_dtype(s):
                out[f"{c} !=0"] = (filled & (s != 0)).groupby(month).mean()
        res = pd.DataFrame(out).round(2)
        with pd.option_context("display.max_rows", 100, "display.width", 250, "display.max_columns", 20):
            print(res.to_string())
        for c in cols:
            s = df[c]
            ok = s.notna() & ((s != 0) if pd.api.types.is_numeric_dtype(s) else (s.astype(str).str.strip() != ""))
            first = pd.to_datetime(df.SETTLEMENTDATE[ok]).min()
            print(f"  first real value of {c}: {first}")


if __name__ == "__main__":
    main()
