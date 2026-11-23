"""Run the frozen model (full_v2) on demo-day candidates and show what it would have said, live.

Needs the October rows built with the SAME pipeline as training (steps 1-8), e.g.:
  python src/build_training_set.py --first-day 2026-09-01 --last-day 2026-10-31 \
         --out data/processed/training_set/live_raw_oct.parquet
  python src/build_derived_features.py --raw data/processed/training_set/live_raw_oct.parquet \
         --out data/processed/training_set/live_v2_oct.parquet
(September is there only as warm-up for the 7- and 30-day features; nothing was trained on these rows.)

Then
  python src/score_demo_days.py --days 2026-10-09 2026-10-12 2026-10-13
  -> on screen: per day and region, every spike episode with what the model and AEMO said 1 h and 4 h before
  -> reports/demo_<day>_full_v2.html: price, AEMO's 1 h forecast, and the model's risk of a spike / a negative
     price, each plotted at the time it is ABOUT (made 1 h or 4 h earlier).
"""
import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

REGIONS = ["NSW1", "QLD1", "SA1", "TAS1", "VIC1"]
CLASSES = ["negative", "normal", "spike"]
HORIZONS = {"1h": 60, "4h": 240}
SPIKE, NEG = 300.0, 0.0
H_COLOR = {"1h": "#3A55B4", "4h": "#E0245F"}
H_DASH = {"1h": "solid", "4h": "dash"}
INK, MUTED, GRID, AEMO_GREY = "#1A1A2E", "#6B7280", "#E3E7F1", "#9AA0B8"


def load(data, tag):
    m = json.loads(Path(f"reports/metrics_{tag}.json").read_text())
    feats = m["features"]
    df = pd.read_parquet(data)
    df["T"] = pd.to_datetime(df["T"])
    df["now"] = np.select([df.region == r for r in REGIONS], [df[f"rrp_{r[:-1]}"] for r in REGIONS], np.nan)
    df["region"] = pd.Categorical(df.region, categories=REGIONS)
    for h in HORIZONS:
        model = lgb.Booster(model_file=f"models/lgbm_{h}_{tag}.txt")
        prob = model.predict(df[feats])
        for i, c in enumerate(CLASSES):
            df[f"p_{c}_{h}"] = prob[:, i]
        th = m[h]["thresholds"]
        df[f"pred_{h}"] = np.where(df[f"p_spike_{h}"] >= th["spike"], "spike",
                                   np.where(df[f"p_negative_{h}"] >= th["negative"], "negative", "normal"))
    df["region"] = df.region.astype(str)
    return df, {h: m[h]["thresholds"] for h in HORIZONS}


def about(df, h):
    """Re-key forecasts made at T to the interval they are about: T + h."""
    m = HORIZONS[h]
    out = df[["region", "T", f"p_spike_{h}", f"p_negative_{h}", f"pred_{h}", f"pd_rrp_{h}"]].copy()
    out["T"] = out["T"] + timedelta(minutes=m)
    return out


def day_view(df, day):
    lo = datetime.strptime(day, "%Y-%m-%d").replace(hour=4)          # trading day 04:05 .. 04:00 next day
    hi = lo + timedelta(days=1)
    actual = df[["region", "T", "now"]]
    v = actual[(actual["T"] > lo) & (actual["T"] <= hi)]
    for h in HORIZONS:
        v = v.merge(about(df, h), on=["region", "T"], how="left")
    return v.sort_values(["region", "T"])


def episodes(g):
    """Runs of consecutive spike intervals (> $300) in one region."""
    s = (g.now > SPIKE).astype(int).values
    starts = np.flatnonzero(np.diff(np.r_[0, s]) == 1)
    ends = np.flatnonzero(np.diff(np.r_[s, 0]) == -1)
    return [(g.iloc[a], g.iloc[b], b - a + 1) for a, b in zip(starts, ends)]


def text_report(v, day, th):
    print(f"\n===================== {day}  (thresholds: spike 1h {th['1h']['spike']}, 4h {th['4h']['spike']})")
    for r in REGIONS:
        g = v[v.region == r]
        if g.empty:
            continue
        neg = (g.now < NEG).sum()
        print(f"\n{r}: max ${g.now.max():,.0f}, min ${g.now.min():,.0f}, spike intervals {(g.now > SPIKE).sum()}, "
              f"negative intervals {neg}")
        if neg:
            hit = {h: ((g.now < NEG) & (g[f"pred_{h}"] == "negative")).sum() / neg for h in HORIZONS}
            print(f"  negatives flagged: 1 h before {hit['1h']:.0%}, 4 h before {hit['4h']:.0%}")
        for a, b, n in episodes(g):
            peak = g[(g["T"] >= a["T"]) & (g["T"] <= b["T"])].now.max()
            print(f"  spike {a['T']:%H:%M}-{b['T']:%H:%M} ({n} intervals, peak ${peak:,.0f}). At its start:")
            for h in HORIZONS:
                print(f"     forecast {h} before: model p(spike) {a[f'p_spike_{h}']:.2f} -> {a[f'pred_{h}']:8s} "
                      f"| AEMO ${a[f'pd_rrp_{h}']:,.0f}")
            for h in HORIZONS:                    # earliest alarm in the 4 h running up to the start
                w = g[(g["T"] <= a["T"]) & (g["T"] > a["T"] - timedelta(hours=4))]
                al = w[w[f"pred_{h}"] == "spike"]
                if len(al):
                    print(f"     first {h}-ahead alarm for an interval in the run-up: about {al['T'].iloc[0]:%H:%M} "
                          f"(raised at {al['T'].iloc[0] - timedelta(minutes=HORIZONS[h]):%H:%M})")


def figure(v, day, th, tag):
    fig = make_subplots(rows=len(REGIONS) * 2, cols=1, shared_xaxes=True, vertical_spacing=0.012,
                        row_heights=[1.4, 1] * len(REGIONS),
                        subplot_titles=[t for r in REGIONS for t in (f"{r[:-1]} price ($/MWh)",
                                                                       f"{r[:-1]} model risk")])
    for i, r in enumerate(REGIONS):
        g = v[v.region == r]
        rp, rr = 2 * i + 1, 2 * i + 2
        leg = i == 0
        fig.add_trace(go.Scatter(x=g["T"], y=g.now, name="actual price", line=dict(color=INK, width=2),
                                 legendgroup="a", showlegend=leg), rp, 1)
        fig.add_trace(go.Scatter(x=g["T"], y=g["pd_rrp_1h"], name="AEMO forecast made 1 h before",
                                 line=dict(color=AEMO_GREY, width=1.5, shape="hv"), legendgroup="b",
                                 showlegend=leg), rp, 1)
        fig.add_hline(y=SPIKE, line=dict(color="#E0245F", width=1, dash="dot"), row=rp, col=1)
        fig.add_hline(y=0, line=dict(color=MUTED, width=1), row=rp, col=1)
        for h in HORIZONS:
            fig.add_trace(go.Scatter(x=g["T"], y=g[f"p_spike_{h}"], name=f"spike risk, said {h} before",
                                     line=dict(color=H_COLOR[h], width=2, dash=H_DASH[h]), legendgroup=f"s{h}",
                                     showlegend=leg), rr, 1)
            fig.add_trace(go.Scatter(x=g["T"], y=g[f"p_negative_{h}"], name=f"negative risk, said {h} before",
                                     line=dict(color="#1592BD", width=1.5, dash=H_DASH[h]), opacity=0.7,
                                     legendgroup=f"n{h}", showlegend=leg), rr, 1)
        fig.update_yaxes(range=[0, 1], tickformat=".0%", row=rr, col=1)
    fig.update_layout(height=260 * len(REGIONS), width=1300, template="plotly_white", font=dict(color=INK),
                      title=f"NEMCast ({tag}) on {day}: what the model said 1 h and 4 h ahead",
                      legend=dict(orientation="h", y=1.02, x=0), margin=dict(t=110, l=60, r=30, b=40),
                      hovermode="x unified")
    fig.update_xaxes(gridcolor=GRID)
    fig.update_yaxes(gridcolor=GRID)
    out = Path(f"reports/demo_{day.replace('-', '')}_{tag}.html")
    fig.write_html(out, include_plotlyjs="cdn")
    print(f"  -> {out}")


def scan(df, month):
    """Rank days by spike onsets the model flagged (at the start of each spike run) vs AEMO."""
    rows = []
    for d in pd.date_range(f"{month}-01", periods=31, freq="D"):
        if d.strftime("%Y-%m") != month:
            break
        day = d.strftime("%Y-%m-%d")
        v = day_view(df, day)
        for r in REGIONS:
            g = v[v.region == r]
            for a_, b_, n in episodes(g):
                peak = g[(g["T"] >= a_["T"]) & (g["T"] <= b_["T"])].now.max()
                rows.append({"day": day, "region": r[:-1], "start": f"{a_['T']:%H:%M}", "n": n, "peak": round(peak),
                             **{f"model_{h}": int(a_[f"pred_{h}"] == "spike") for h in HORIZONS},
                             **{f"aemo_{h}": int(a_[f"pd_rrp_{h}"] > SPIKE) for h in HORIZONS},
                             **{f"p_{h}": round(a_[f"p_spike_{h}"], 2) for h in HORIZONS}})
    e = pd.DataFrame(rows)
    if e.empty:
        print("no spike in that month")
        return
    big = e[e.peak >= 1000]
    print(f"\nspike runs in {month}: {len(e)};  runs peaking above $1,000: {len(big)}")
    print("\nruns where the model flagged the START and AEMO did not (the demo moments):")
    for h in HORIZONS:
        w = e[(e[f"model_{h}"] == 1) & (e[f"aemo_{h}"] == 0)]
        print(f"  {h}: {len(w)}")
        if len(w):
            print(w[["day", "region", "start", "n", "peak", f"p_{h}"]].to_string(index=False))
    print("\nruns peaking above $1,000 (what each said at the start):")
    print(big.to_string(index=False) if len(big) else "  none")
    per = e.groupby("day").agg(runs=("n", "size"), peak=("peak", "max"),
                               model_1h=("model_1h", "sum"), aemo_1h=("aemo_1h", "sum"),
                               model_4h=("model_4h", "sum"), aemo_4h=("aemo_4h", "sum"))
    print("\nby day (starts flagged):")
    print(per.to_string())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default="data/processed/training_set/live_v2_oct.parquet")
    ap.add_argument("--tag", default="full_v2")
    ap.add_argument("--days", nargs="+", default=["2026-10-09", "2026-10-12", "2026-10-13"])
    ap.add_argument("--scan", default="", help="e.g. 2026-10: rank every day of that month, no report")
    a = ap.parse_args()
    df, th = load(a.data, a.tag)
    if a.scan:
        scan(df, a.scan)
        return
    miss = df[[c for c in df.columns if c.startswith(("pa_", "pd_"))]].isna().mean()
    if (miss > 0.05).any():
        print("WARNING: forecast columns mostly missing in these rows (archive month not published yet?):")
        print(miss[miss > 0.05].round(2).to_string())
    for d in a.days:
        v = day_view(df, d)
        text_report(v, d, th)
        figure(v, d, th, a.tag)


if __name__ == "__main__":
    main()
