"""How good is AEMO's own predispatch forecast at predicting the 3 price classes? (test year)

    python src/check_aemo_baseline.py

For each lead (60, 120, 180, 240 min): recall and precision of 'spike' (> $300) and 'negative' (< $0),
comparing AEMO's forecast for each 30-min period with the actual 5-min prices inside that period.
"""
import pandas as pd

TEST = ("2025-07-01 04:00+10:00", "2026-07-01 04:00+10:00")

act = pd.read_parquet("data/processed/dispatchprice/dispatchprice_20230101_20261031.parquet")
act = act[(act.INTERVENTION == 0) & (act.MARKETSUSPENDEDFLAG == 0)]
act = act[(act.SETTLEMENTDATE > TEST[0]) & (act.SETTLEMENTDATE <= TEST[1])]
act["DATETIME"] = act.SETTLEMENTDATE.dt.ceil("30min")      # the 30-min period each 5-min interval falls in

pdp = pd.read_parquet("data/processed/predispatchprice/predispatchprice_20230101_20261031.parquet")
pdp = pdp[pdp.INTERVENTION == 0]


def cls(p):
    return pd.cut(p, [-1e9, 0, 300, 1e9], labels=["negative", "normal", "spike"], right=False)


print(f"Test year {TEST[0][:10]} .. {TEST[1][:10]}, all regions")
for lead in (60, 120, 180, 240):
    m = act.merge(pdp[pdp.LEAD_MIN == lead][["REGIONID", "DATETIME", "RRP"]],
                  on=["REGIONID", "DATETIME"], suffixes=("", "_f"))
    a, f = cls(m.RRP), cls(m.RRP_f)
    out = []
    for c in ("spike", "negative"):
        tp = ((a == c) & (f == c)).sum()
        out.append(f"{c}: recall {tp / max((a == c).sum(), 1):5.1%}  precision {tp / max((f == c).sum(), 1):5.1%}")
    print(f"  lead {lead:3d} min   " + "   ".join(out))
