"""Compare trained versions on the TEST year, including what matters for a trader: spikes that START.

    python src/compare_models.py                       # raw_v1 set1_v2 full_v2
    python src/compare_models.py --tags raw_v1 full_v2

Persistence ("the class now") is hard to beat on spike F1 because SA spikes come in long runs: once a spike
is under way, "spike in 1 h" is usually right. It can never warn BEFORE a spike starts. So, per horizon:
  all rows    spike recall / precision / F1 for each model, AEMO and persistence
  onsets      rows where the price NOW is not a spike but the label (T + h) is: the warnings that matter.
              recall = share of these caught; precision = share of alarms raised while not spiking that came true.
Uses the predictions written by train_model.py and the prices in training_v2.parquet.
"""
import argparse

import numpy as np
import pandas as pd

REGIONS = ["NSW1", "QLD1", "SA1", "TAS1", "VIC1"]
SPIKE = 300.0


def prf(y, p):
    tp = (y & p).sum()
    rec = tp / max(y.sum(), 1)
    pre = tp / max(p.sum(), 1)
    f1 = 2 * rec * pre / (rec + pre) if rec + pre else 0.0
    return rec, pre, f1, int(y.sum())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tags", nargs="+", default=["raw_v1", "set1_v2", "full_v2"])
    ap.add_argument("--data", default="data/processed/training_set/training_v2.parquet")
    ap.add_argument("--split", default="test")
    a = ap.parse_args()

    base = pd.read_parquet(a.data, columns=["region", "T", "split", "pd_rrp_1h", "pd_rrp_4h",
                                            *[f"rrp_{r[:-1]}" for r in REGIONS]])
    base = base[base.split == a.split]
    base["now"] = np.select([base.region == r for r in REGIONS], [base[f"rrp_{r[:-1]}"] for r in REGIONS], np.nan)
    base = base[["region", "T", "now", "pd_rrp_1h", "pd_rrp_4h"]]

    for h in ("1h", "4h"):
        print(f"\n================ {h}  ({a.split})")
        rows = []
        merged = None
        for tag in a.tags:
            p = pd.read_parquet(f"data/processed/predictions/pred_{tag}.parquet")
            p = p[(p.horizon == h) & (p.split == a.split)][["region", "T", "label", "pred"]]
            p = p.rename(columns={"pred": tag})
            merged = p if merged is None else merged.merge(p.drop(columns="label"), on=["region", "T"])
        d = merged.merge(base, on=["region", "T"])
        y = (d.label == "spike").values
        onset = (d.now <= SPIKE).values                    # not spiking now
        preds = {tag: (d[tag] == "spike").values for tag in a.tags}
        preds["AEMO"] = (d[f"pd_rrp_{h}"] > SPIKE).values
        preds["persistence"] = (d.now > SPIKE).values
        print(f"{'':14s} {'all rows: recall precision F1':>34s}   {'onsets: recall precision F1':>32s}")
        for name, p in preds.items():
            r1, p1, f1, n1 = prf(y, p)
            r2, p2, f2, n2 = prf(y & onset, p & onset)
            print(f"{name:14s} {r1:10.1%} {p1:9.1%} {f1:6.3f}      {r2:10.1%} {p2:9.1%} {f2:6.3f}")
        print(f"(spike rows {n1:,}; of which onsets {n2:,} = {n2 / max(n1, 1):.0%})")
        on = y & onset
        reg = pd.DataFrame({"region": d.region[on], **{t: preds[t][on] for t in (*a.tags, "AEMO")}})
        print("onset recall by region:")
        print((reg.groupby("region").mean() * 100).round(0).astype(int).assign(n=reg.groupby("region").size()).to_string())


if __name__ == "__main__":
    main()
