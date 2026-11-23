"""Build the RAW training set (steps 1-7): one row per region x T (every 5 min), point-in-time.

Each row answers: standing at time T in region R, what class will the 5-min spot price be at T + 1 h and T + 4 h?
  negative < $0 · normal · spike > $300
Every feature uses only data AEMO had published by T. Derived features (lags, rolling, margins...) come later
in a separate script (step 8).

Steps (columns added)
  1  spot price      region, T, split, label_1h, label_4h, target_rrp_1h, target_rrp_4h, rrp_NSW..rrp_VIC
  2  regionsum       demand, avail_gen, dispatch_gen, net_interchange, solar/wind uigf, solar/wind cleared (own region)
  3  predispatch     pd_rrp_1h, pd_rrp_4h
  4  pd regionsum    pd_demand / pd_avail_gen / pd_solar_uigf / pd_wind_uigf  x  _1h, _4h
  5  PDPASA          pa_lor / pa_spare / pa_lor1_level  x  _1h, _4h
  6  interconnectors ic_<link>_flow / _export_limit / _import_limit for 6 links (same on every region's row)
  7  calendar        cal_weekend / cal_holiday / cal_school_hol / cal_dst  x  _1h, _4h (region's LOCAL date)

Point-in-time rules
  * Dispatch tables (price, regionsum, interconnectors): the interval ending at T (published ~4 s after it starts).
  * Forecast tables (predispatch, PDPASA): the latest run whose LASTCHANGED <= T (+ --forecast-lag-min),
    then its half hour containing T + h (half hour labelled by its end = ceil(T + h, 30 min)).
  * Calendar: T + h converted to the region's own time zone (Sydney/Melbourne/Hobart/Adelaide DST; Brisbane none).
  * target_rrp_* and label_* come from AFTER T: they are the answers, never model inputs.

Split by date of T (trading days)                                   rows within 4 h before a boundary -> "gap"
  train      2023-01-01 .. 2025-03-31     validation 2025-04-01 .. 2025-09-30     test 2025-10-01 .. 2026-09-30

Usage (from ~/nemcast, venv active)
  python src/build_training_set.py
  -> data/processed/training_set/training_raw_v1.parquet  (+ check report on screen)
"""
import argparse
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

REGIONS = ["NSW1", "QLD1", "SA1", "TAS1", "VIC1"]
TZ = {"NSW1": "Australia/Sydney", "QLD1": "Australia/Brisbane", "SA1": "Australia/Adelaide",
      "TAS1": "Australia/Hobart", "VIC1": "Australia/Melbourne"}
LINKS = ["NSW1-QLD1", "N-Q-MNSP1", "VIC1-NSW1", "V-SA", "V-S-MNSP1", "T-V-MNSP1"]   # NSW1-SA1 only from Oct 2026
HORIZONS = {"1h": 60, "4h": 240}
SPIKE, NEG = 300.0, 0.0
HIST = "{root}/{t}/{t}_20230101_20261031.parquet"
NEM = "Etc/GMT-10"            # fixed UTC+10 (note the inverted sign convention of Etc/ zones)


# ---------------------------------------------------------------- helpers
def nem_naive(s):
    """Timestamps -> naive NEM time (UTC+10). Accepts aware or already-naive."""
    s = pd.to_datetime(s)
    return s.dt.tz_convert(NEM).dt.tz_localize(None) if s.dt.tz is not None else s


def read(root, table, cols, time_cols):
    df = pd.read_parquet(HIST.format(root=root, t=table), columns=cols)
    for c in time_cols:
        df[c] = nem_naive(df[c])
    return df


def price_class(x):
    return pd.Series(np.select([x < NEG, x > SPIKE], ["negative", "spike"], "normal"), index=x.index).where(x.notna())


def half_hour_end(t):
    """Half hour containing an interval ending at t, labelled by its end: 05:05 -> 05:30, 05:30 -> 05:30."""
    return t.dt.ceil("30min")


def tick(msg, t0):
    print(f"  {msg}  ({time.time() - t0:.0f} s)")


# ---------------------------------------------------------------- steps
def step1_spine(root, lo, hi, bounds):
    p = read(root, "dispatchprice", ["SETTLEMENTDATE", "REGIONID", "INTERVENTION", "RRP", "MARKETSUSPENDEDFLAG"],
             ["SETTLEMENTDATE"])
    p = p[p.INTERVENTION == 0].drop(columns="INTERVENTION")
    times = np.sort(p.loc[(p.SETTLEMENTDATE > lo) & (p.SETTLEMENTDATE <= hi), "SETTLEMENTDATE"].unique())
    spine = pd.MultiIndex.from_product([REGIONS, times], names=["region", "T"]).to_frame(index=False)

    # split by date of T, with a 4 h gap before each boundary (a label 4 h ahead would cross it)
    val0, test0 = bounds
    gap = timedelta(minutes=max(HORIZONS.values()))
    spine["split"] = np.select(
        [spine["T"] <= val0 - gap, spine["T"] <= val0, spine["T"] <= test0 - gap, spine["T"] <= test0],
        ["train", "gap", "validation", "gap"], "test")

    # labels: the region's own price at T + h (suspended intervals -> no label)
    lab = p.rename(columns={"REGIONID": "region", "SETTLEMENTDATE": "t_target"})
    for h, m in HORIZONS.items():
        spine["t_target"] = spine["T"] + timedelta(minutes=m)
        spine = spine.merge(lab, on=["region", "t_target"], how="left")
        spine[f"target_rrp_{h}"] = spine.RRP.where(spine.MARKETSUSPENDEDFLAG == 0)
        spine[f"label_{h}"] = price_class(spine[f"target_rrp_{h}"])
        spine = spine.drop(columns=["t_target", "RRP", "MARKETSUSPENDEDFLAG"])

    # raw features: the five regions' price at T (pivot: one column per region)
    wide = p.pivot_table(index="SETTLEMENTDATE", columns="REGIONID", values="RRP", aggfunc="first")
    wide.columns = [f"rrp_{c[:-1]}" for c in wide.columns]
    spine = spine.merge(wide, left_on="T", right_index=True, how="left")
    return spine


def step2_regionsum(root, df):
    cols = {"TOTALDEMAND": "demand", "AVAILABLEGENERATION": "avail_gen", "DISPATCHABLEGENERATION": "dispatch_gen",
            "NETINTERCHANGE": "net_interchange", "SS_SOLAR_UIGF": "solar_uigf", "SS_WIND_UIGF": "wind_uigf",
            "SS_SOLAR_CLEAREDMW": "solar_cleared", "SS_WIND_CLEAREDMW": "wind_cleared"}
    r = read(root, "dispatchregionsum", ["SETTLEMENTDATE", "REGIONID", "INTERVENTION", *cols], ["SETTLEMENTDATE"])
    r = r[r.INTERVENTION == 0].drop(columns="INTERVENTION").rename(
        columns={"SETTLEMENTDATE": "T", "REGIONID": "region", **cols})
    return df.merge(r, on=["region", "T"], how="left")


def asof_forecast(df, fc, run_col, time_col, value_cols, prefix, lag_min, report):
    """Point-in-time pick from a forecast table.
    fc: rows (run_col, REGIONID, time_col, values..., LASTCHANGED). For each T: latest run with
    max(LASTCHANGED) + lag <= T; then for each horizon the row whose time_col = half hour containing T + h."""
    runs = (fc.groupby(run_col, as_index=False).LASTCHANGED.max()
              .rename(columns={"LASTCHANGED": "available_at"}))
    runs["available_at"] += timedelta(minutes=lag_min)
    runs = runs.sort_values("available_at")
    ts = pd.DataFrame({"T": np.sort(df["T"].unique())})
    ts = pd.merge_asof(ts, runs, left_on="T", right_on="available_at", direction="backward")
    age = (ts["T"] - ts.available_at).dt.total_seconds() / 60
    report[prefix] = {"run_age_min": age.describe(percentiles=[.5, .95, .99]), "no_run": int(ts[run_col].isna().sum())}
    assert (ts.available_at.isna() | (ts.available_at <= ts["T"])).all(), "forecast published after T"

    fc = fc.rename(columns={"REGIONID": "region"})
    out = df
    for h, m in HORIZONS.items():
        key = ts[["T", run_col]].copy()
        key[time_col] = half_hour_end(key["T"] + timedelta(minutes=m))
        pick = fc[[run_col, "region", time_col, *value_cols]].merge(key, on=[run_col, time_col])
        pick = pick.drop(columns=[run_col, time_col]).rename(columns={c: f"{prefix}_{value_cols[c]}_{h}" for c in value_cols})
        out = out.merge(pick, on=["region", "T"], how="left")
    return out


def step3_predispatch(root, df, lag, report):
    p = read(root, "predispatchprice", ["PREDISPATCHSEQNO", "REGIONID", "INTERVENTION", "DATETIME", "RRP", "LASTCHANGED"],
             ["DATETIME", "LASTCHANGED"])
    p = p[p.INTERVENTION == 0].drop(columns="INTERVENTION")
    return asof_forecast(df, p, "PREDISPATCHSEQNO", "DATETIME", {"RRP": "rrp"}, "pd", lag, report)


def step4_pd_regionsum(root, df, lag, report):
    cols = {"TOTALDEMAND": "demand", "AVAILABLEGENERATION": "avail_gen", "SS_SOLAR_UIGF": "solar_uigf",
            "SS_WIND_UIGF": "wind_uigf"}
    p = read(root, "predispatchregionsum", ["PREDISPATCHSEQNO", "REGIONID", "INTERVENTION", "DATETIME", *cols, "LASTCHANGED"],
             ["DATETIME", "LASTCHANGED"])
    p = p[p.INTERVENTION == 0].drop(columns="INTERVENTION")
    sub = {}
    out = asof_forecast(df, p, "PREDISPATCHSEQNO", "DATETIME", cols, "pd", lag, sub)
    report["pd_regionsum"] = sub["pd"]
    return out


def step5_pdpasa(root, df, lag, report):
    cols = {"LORCONDITION": "lor", "MAXSPARECAPACITY": "spare", "CALCULATEDLOR1LEVEL": "lor1_level"}
    p = read(root, "pdpasaregionsolution", ["RUN_DATETIME", "REGIONID", "INTERVAL_DATETIME", *cols, "LASTCHANGED"],
             ["RUN_DATETIME", "INTERVAL_DATETIME", "LASTCHANGED"])
    p["LORCONDITION"] = p.LORCONDITION.astype("float32")
    return asof_forecast(df, p, "RUN_DATETIME", "INTERVAL_DATETIME", cols, "pa", lag, report)


def step6_interconnectors(root, df):
    ic = read(root, "dispatchinterconnectorres",
              ["SETTLEMENTDATE", "INTERCONNECTORID", "INTERVENTION", "MWFLOW", "EXPORTLIMIT", "IMPORTLIMIT"], ["SETTLEMENTDATE"])
    ic = ic[(ic.INTERVENTION == 0) & ic.INTERCONNECTORID.isin(LINKS)]
    wide = ic.pivot_table(index="SETTLEMENTDATE", columns="INTERCONNECTORID",
                          values=["MWFLOW", "EXPORTLIMIT", "IMPORTLIMIT"], aggfunc="first")
    name = {"MWFLOW": "flow", "EXPORTLIMIT": "export_limit", "IMPORTLIMIT": "import_limit"}
    wide.columns = [f"ic_{link.replace('-', '_')}_{name[v]}" for v, link in wide.columns]
    order = [f"ic_{l.replace('-', '_')}_{v}" for l in LINKS for v in ("flow", "export_limit", "import_limit")]
    wide = wide.reindex(columns=order)
    return df.merge(wide, left_on="T", right_index=True, how="left")


def step7_calendar(cal_path, df):
    cal = pd.read_parquet(cal_path, columns=["date_local", "nem_region", "is_weekend", "is_public_holiday",
                                             "is_school_holiday", "dst_active"])
    cal["date_local"] = pd.to_datetime(cal.date_local).dt.strftime("%Y-%m-%d")
    cal = cal.rename(columns={"nem_region": "region", "is_weekend": "weekend", "is_public_holiday": "holiday",
                              "is_school_holiday": "school_hol", "dst_active": "dst"})
    for c in ("weekend", "holiday", "school_hol", "dst"):
        cal[c] = cal[c].astype("int8")
    for h, m in HORIZONS.items():
        target = (df["T"] + timedelta(minutes=m)).dt.tz_localize(NEM)
        date = pd.Series(index=df.index, dtype="object")
        for reg in REGIONS:                                 # each region on its own clock
            mask = df.region == reg
            date[mask] = target[mask].dt.tz_convert(TZ[reg]).dt.strftime("%Y-%m-%d")
        df["_date"] = date
        add = cal.rename(columns={c: f"cal_{c}_{h}" for c in ("weekend", "holiday", "school_hol", "dst")})
        df = df.merge(add, left_on=["region", "_date"], right_on=["region", "date_local"], how="left").drop(
            columns=["_date", "date_local"])
    return df


# ---------------------------------------------------------------- report
def check_report(df, report):
    print("\n================ CHECK REPORT ================")
    print(f"rows {len(df):,}  columns {df.shape[1]}  T {df['T'].min()} .. {df['T'].max()} NEM time")
    print("\nRows per split:  " + ", ".join(f"{k} {v:,}" for k, v in df.split.value_counts().items()))

    d = df[df.split != "gap"]
    for h in HORIZONS:
        print(f"\nlabel_{h} by split (% of rows; missing = suspended or no data):")
        t = pd.crosstab(d.split, d[f"label_{h}"].fillna("missing"), normalize="index") * 100
        print(t.round(2).to_string())
    print("\nlabel_4h spike % by region and split:")
    print((pd.crosstab([d.region], d.split, values=(d.label_4h == "spike"), aggfunc="mean") * 100).round(2).to_string())

    feats = [c for c in df.columns if c not in ("region", "T", "split") and not c.startswith(("label_", "target_"))]
    miss = df[feats].isna().mean().mul(100)
    print(f"\nFeatures: {len(feats)}.  Missing % (only those above 0):")
    print(miss[miss > 0].round(3).sort_values(ascending=False).to_string() if (miss > 0).any() else "  none")

    print("\nForecast runs used (minutes between publication and T; large = a stale run):")
    for k, v in report.items():
        if isinstance(v, dict) and "run_age_min" in v:
            a = v["run_age_min"]
            print(f"  {k}: median {a['50%']:.1f}, 95% {a['95%']:.1f}, 99% {a['99%']:.1f}, max {a['max']:.1f}; T with no run: {v['no_run']}")

    print("\nBaselines on validation and test (recall = share of real events caught; precision = share of alarms right):")
    for h in HORIZONS:
        for name, pred in (("persistence (class now)", None), (f"AEMO predispatch pd_rrp_{h}", price_class(d[f"pd_rrp_{h}"]))):
            if pred is None:
                now = np.select([d.region == r for r in REGIONS], [d[f"rrp_{r[:-1]}"] for r in REGIONS], np.nan)
                pred = price_class(pd.Series(now, index=d.index))
            for sp in ("validation", "test"):
                m = (d.split == sp) & d[f"label_{h}"].notna() & pred.notna()
                y, p = d.loc[m, f"label_{h}"], pred[m]
                out = []
                for cls in ("spike", "negative"):
                    tp = ((y == cls) & (p == cls)).sum()
                    rec = tp / max((y == cls).sum(), 1)
                    pre = tp / max((p == cls).sum(), 1)
                    out.append(f"{cls} recall {rec:5.1%} precision {pre:5.1%}")
                print(f"  {h} {sp:10s} {name:30s} " + " | ".join(out))

    s = df[(df.region == "NSW1")].head(1).T
    print("\nFirst NSW1 row (compare with the step figures):")
    print(s.to_string())


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default="data/processed")
    ap.add_argument("--calendar", default="data/reference/nem_calendar.parquet")
    ap.add_argument("--first-day", default="2023-01-01")
    ap.add_argument("--last-day", default="2026-09-30")
    ap.add_argument("--val-start", default="2025-04-01")
    ap.add_argument("--test-start", default="2025-10-01")
    ap.add_argument("--forecast-lag-min", type=float, default=0.0,
                    help="extra minutes after LASTCHANGED before a forecast counts as available (default 0)")
    ap.add_argument("--out", default="data/processed/training_set/training_raw_v1.parquet")
    a = ap.parse_args()

    four = lambda d: datetime.strptime(d, "%Y-%m-%d").replace(hour=4)
    lo, hi = four(a.first_day), four(a.last_day) + timedelta(days=1)
    bounds = (four(a.val_start), four(a.test_start))
    t0, report = time.time(), {}
    print(f"Raw training set: T in ({lo}, {hi}] NEM time, every 5 min x {len(REGIONS)} regions")

    df = step1_spine(a.root, lo, hi, bounds);               tick(f"step 1 spot price: {len(df):,} rows", t0)
    df = step2_regionsum(a.root, df);                       tick("step 2 regionsum", t0)
    df = step3_predispatch(a.root, df, a.forecast_lag_min, report);  tick("step 3 predispatch price", t0)
    df = step4_pd_regionsum(a.root, df, a.forecast_lag_min, report); tick("step 4 predispatch regionsum", t0)
    df = step5_pdpasa(a.root, df, a.forecast_lag_min, report);       tick("step 5 PDPASA", t0)
    df = step6_interconnectors(a.root, df);                 tick("step 6 interconnectors", t0)
    df = step7_calendar(a.calendar, df);                    tick("step 7 calendar", t0)

    num = df.select_dtypes("float64").columns
    df[num] = df[num].astype("float32")
    df = df.sort_values(["T", "region"]).reset_index(drop=True)
    check_report(df, report)

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out, index=False)
    print(f"\nWritten {len(df):,} rows x {df.shape[1]} columns -> {out}  ({out.stat().st_size / 1e6:.0f} MB, "
          f"{time.time() - t0:.0f} s)")


if __name__ == "__main__":
    main()
