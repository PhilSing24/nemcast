"""Rank candidate demo days: recent trading days with spikes (> $300) or negative prices.

Reads the dispatch price history (no download). Days from 21 Sep 2026 also have live market notices.

Usage (from ~/nemcast)
  python src/find_demo_days.py
  python src/find_demo_days.py --start 2026-07-01 --end 2026-10-31 --top 15
"""
import argparse
from pathlib import Path

import pandas as pd

NOTICES_FROM = pd.Timestamp("2026-09-21")
REGIONS = ["NSW1", "QLD1", "SA1", "TAS1", "VIC1"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="data/processed/dispatchprice/dispatchprice_20230101_20261031.parquet")
    ap.add_argument("--start", default="2026-07-01")
    ap.add_argument("--end", default="2026-10-31")
    ap.add_argument("--top", type=int, default=15)
    a = ap.parse_args()

    df = pd.read_parquet(Path(a.file), columns=["SETTLEMENTDATE", "REGIONID", "INTERVENTION", "RRP", "MARKETSUSPENDEDFLAG"])
    df = df[(df.INTERVENTION == 0) & (df.MARKETSUSPENDEDFLAG == 0)].copy()
    t = df.SETTLEMENTDATE.dt.tz_localize(None) if df.SETTLEMENTDATE.dt.tz is None else df.SETTLEMENTDATE.dt.tz_convert("Etc/GMT-10").dt.tz_localize(None)
    df["day"] = (t - pd.Timedelta(minutes=5) - pd.Timedelta(hours=4)).dt.normalize()     # trading day 04:00-04:00
    df = df[(df.day >= pd.Timestamp(a.start)) & (df.day <= pd.Timestamp(a.end))]
    df["spike"] = df.RRP > 300
    df["neg"] = df.RRP < 0

    g = df.groupby(["day", "REGIONID"]).agg(spike=("spike", "sum"), neg=("neg", "sum"), mx=("RRP", "max"), mn=("RRP", "min"))
    rows = []
    for day, d in g.groupby(level=0):
        d = d.droplevel(0)
        rows.append({
            "day": day,
            "notices": "yes" if day >= NOTICES_FROM else "no",
            "spike_int": int(d.spike.sum()),
            "neg_int": int(d.neg.sum()),
            "spike_regions": ",".join(r for r in REGIONS if r in d.index and d.loc[r, "spike"] > 0) or "-",
            "neg_regions": ",".join(r for r in REGIONS if r in d.index and d.loc[r, "neg"] > 0) or "-",
            "max_price": f"{d.mx.max():,.0f} {d.mx.idxmax()}",
            "min_price": f"{d.mn.min():,.0f} {d.mn.idxmin()}",
        })
    days = pd.DataFrame(rows)
    # both kinds of event on one day is the best demo; then the most spike intervals
    days["both"] = (days.spike_int > 0) & (days.neg_int > 0)
    days = days.sort_values(["both", "spike_int", "neg_int"], ascending=False)

    pd.set_option("display.width", 200)
    print(f"Trading days {a.start} .. {a.end}: {len(days)} days, "
          f"{int((days.spike_int > 0).sum())} with a spike, {int((days.neg_int > 0).sum())} with negative prices, "
          f"{int(days.both.sum())} with both  (5-min intervals counted across all regions)\n")
    print("Top days overall:")
    print(days.head(a.top).drop(columns="both").to_string(index=False))
    print("\nTop days with live notices (from 21 Sep 2026):")
    print(days[days.notices == "yes"].head(a.top).drop(columns="both").to_string(index=False))


if __name__ == "__main__":
    main()
