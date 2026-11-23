"""Step 8: derived features, computed from the RAW training set (steps 1-7). No new data is read.

    python src/build_derived_features.py
    -> data/processed/training_set/training_v2.parquet  (raw columns + 52 derived, + check report)

Every feature on row (region, T) uses only values at or before T:
  * history features read the region's own 5-min series on a regular grid, shifted or rolled BACKWARD
    (a window "1h" = the 12 intervals ending at T, T included);
  * forecast features use the pd_* / pa_* columns already picked point-in-time in steps 3-5;
  * AEMO's recent error only uses half hours that had fully ended by T.
Gaps in the 5-min grid (suspensions, missing files) stay as NaN: never filled from the future.

SET 1 (general time series, 32)                   SET 2 (from the QED reports, 20)
  rrp_lag_5m/_30m/_1h/_24h/_7d                       import_headroom, headroom_drop
  rrp_mom_30m, rrp_mom_1h                            peak_am_1h/_4h, peak_pm_1h/_4h, midday_low_1h/_4h
  rrp_mean_1h, rrp_std_1h, rrp_max_1h, rrp_mean_24h  solar_ratio_1h/_4h
  n_spike_1h, n_spike_24h, n_neg_24h,                wind_share, wind_drop, wind_share_ahead_1h/_4h
  min_since_spike, min_since_neg                     solar_drop_1h/_4h
  spike_rate_hod_30d, neg_rate_hod_30d               lor1_margin_1h/_4h, margin_chg_1h
  pd_jump_1h/_4h, pd_slope, aemo_err_3h,             demand_chg_30m
  demand_ahead_1h/_4h
  nbr_max_rrp, nem_mean_rrp, rrp_gap_nbr, n_regions_spiking
  hour_sin, hour_cos, doy_sin, doy_cos
"""
import argparse
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

REGIONS = ["NSW1", "QLD1", "SA1", "TAS1", "VIC1"]
SHORT = {r: r[:-1] for r in REGIONS}
TZ = {"NSW1": "Australia/Sydney", "QLD1": "Australia/Brisbane", "SA1": "Australia/Adelaide",
      "TAS1": "Australia/Hobart", "VIC1": "Australia/Melbourne"}
NEM = "Etc/GMT-10"
HORIZONS = {"1h": 60, "4h": 240}
SPIKE, NEG = 300.0, 0.0
STEP = pd.Timedelta(minutes=5)
DAY = 288                                       # 5-min intervals per day
MIN_MW = 100.0                                  # floor on demand in ratios (SA demand can go to ~0 or below)

# Connected regions (NSW1-SA1 link exists only from Oct 2026, so left out).
NEIGHBOURS = {"NSW1": ["QLD1", "VIC1"], "QLD1": ["NSW1"], "VIC1": ["NSW1", "SA1", "TAS1"],
              "SA1": ["VIC1"], "TAS1": ["VIC1"]}
# Links into each region. AEMO flow sign: positive = from the first-named region to the second
# (NSW1-QLD1, N-Q-MNSP1: NSW->QLD; VIC1-NSW1: VIC->NSW; V-SA, V-S-MNSP1: VIC->SA; T-V-MNSP1: TAS->VIC).
# EXPORTLIMIT caps the positive direction (>= 0), IMPORTLIMIT the negative one (<= 0).
# Headroom INTO the region: "to" side = export_limit - flow ; "from" side = flow - import_limit.
INTO = {"NSW1": [("NSW1_QLD1", "from"), ("N_Q_MNSP1", "from"), ("VIC1_NSW1", "to")],
        "QLD1": [("NSW1_QLD1", "to"), ("N_Q_MNSP1", "to")],
        "VIC1": [("VIC1_NSW1", "from"), ("V_SA", "from"), ("V_S_MNSP1", "from"), ("T_V_MNSP1", "to")],
        "SA1": [("V_SA", "to"), ("V_S_MNSP1", "to")],
        "TAS1": [("T_V_MNSP1", "from")]}

SET2_PREFIXES = ["import_headroom", "headroom_drop", "peak_", "midday_low_", "solar_ratio_", "wind_share",
                 "wind_drop", "solar_drop_", "lor1_margin_", "margin_chg_", "demand_chg_"]


def grid(df):
    """Regular 5-min grid covering the data (NEM time, naive)."""
    return pd.date_range(df["T"].min(), df["T"].max(), freq=STEP)


def on_grid(df, col, g):
    """Wide table: grid x region for one column (NaN where a (region, T) row is missing)."""
    w = df.set_index(["T", "region"])[col].unstack("region")
    return w.reindex(index=g, columns=REGIONS).astype("float64")


def back(w, n):
    """Value n intervals BEFORE T (n > 0)."""
    assert n > 0
    return w.shift(n)


def roll(w, n, fn, min_frac=0.5):
    """Rolling window of the n intervals ending at T (T included)."""
    r = w.rolling(n, min_periods=max(1, int(n * min_frac)))
    return getattr(r, fn)()


def minutes_since(flag, g):
    """Minutes since the last interval (at or before T) where flag is true; NaN if none yet."""
    t = pd.DataFrame(np.where(flag.values, g.values[:, None], np.datetime64("NaT", "ns")),
                     index=g, columns=flag.columns).ffill()
    return t.rsub(g.to_series(), axis=0).apply(lambda s: s.dt.total_seconds() / 60)


def to_long(w, name):
    try:
        s = w.stack(future_stack=True)
    except TypeError:                                   # pandas < 2.1
        s = w.stack(dropna=False)
    s.index.names = ["T", "region"]
    return s.rename(name)


def set1(df, g):
    out = {}
    rrp = pd.DataFrame({r: on_grid(df, f"rrp_{SHORT[r]}", g)[r] for r in REGIONS})   # same value on every row
    own = rrp                                                                         # own price, by region
    for name, n in (("5m", 1), ("30m", 6), ("1h", 12), ("24h", DAY), ("7d", 7 * DAY)):
        out[f"rrp_lag_{name}"] = back(own, n)
    out["rrp_mom_30m"] = own - back(own, 6)
    out["rrp_mom_1h"] = own - back(own, 12)
    out["rrp_mean_1h"] = roll(own, 12, "mean")
    out["rrp_std_1h"] = roll(own, 12, "std")
    out["rrp_max_1h"] = roll(own, 12, "max")
    out["rrp_mean_24h"] = roll(own, DAY, "mean")

    spike = (own > SPIKE).where(own.notna())
    neg = (own < NEG).where(own.notna())
    out["n_spike_1h"] = roll(spike.astype(float), 12, "sum")
    out["n_spike_24h"] = roll(spike.astype(float), DAY, "sum")
    out["n_neg_24h"] = roll(neg.astype(float), DAY, "sum")
    out["min_since_spike"] = minutes_since(spike.fillna(False).astype(bool), g)
    out["min_since_neg"] = minutes_since(neg.fillna(False).astype(bool), g)

    # same time of day on each of the previous 30 days (T itself excluded)
    for name, f in (("spike_rate_hod_30d", spike), ("neg_rate_hod_30d", neg)):
        s, c = 0, 0
        for k in range(1, 31):
            x = back(f.astype(float), k * DAY)
            s = s + x.fillna(0)
            c = c + x.notna()
        out[name] = (s / c.where(c >= 10))

    # AEMO's recent error: forecast made at T' for the half hour ending ceil(T'+1h), versus that half
    # hour's actual average. Only T' with ceil(T'+1h) <= T - 5 min is used: T' in [T-4h, T-90min].
    pd1 = on_grid(df, "pd_rrp_1h", g)
    hh_mean = roll(own, 6, "mean", min_frac=1.0)                       # at a half-hour end: its 6 intervals
    tgt = (g + pd.Timedelta(minutes=60)).ceil("30min")
    actual = hh_mean.reindex(tgt)
    actual.index = g
    err = actual - pd1
    out["aemo_err_3h"] = roll(back(err, 18), 31, "mean", min_frac=0.3)  # T' from T-240 .. T-90 min
    tmp_dem = on_grid(df, "demand", g)
    for h in HORIZONS:
        out[f"pd_jump_{h}"] = on_grid(df, f"pd_rrp_{h}", g) - own
        out[f"demand_ahead_{h}"] = on_grid(df, f"pd_demand_{h}", g) - tmp_dem
    out["pd_slope"] = on_grid(df, "pd_rrp_4h", g) - pd1

    nem_mean = rrp.mean(axis=1, skipna=True)
    out["nem_mean_rrp"] = pd.DataFrame({r: nem_mean for r in REGIONS})
    out["nbr_max_rrp"] = pd.DataFrame({r: rrp[NEIGHBOURS[r]].max(axis=1) for r in REGIONS})
    out["rrp_gap_nbr"] = pd.DataFrame({r: rrp[r] - rrp[NEIGHBOURS[r]].mean(axis=1) for r in REGIONS})
    nspk = (rrp > SPIKE).sum(axis=1).where(rrp.notna().any(axis=1))
    out["n_regions_spiking"] = pd.DataFrame({r: nspk for r in REGIONS})

    hour, doy = {}, {}
    loc_utc = g.tz_localize(NEM)
    for r in REGIONS:
        loc = loc_utc.tz_convert(TZ[r])
        hour[r] = loc.hour + loc.minute / 60
        doy[r] = loc.dayofyear
    hour, doy = pd.DataFrame(hour, index=g), pd.DataFrame(doy, index=g)
    out["hour_sin"] = np.sin(2 * np.pi * hour / 24)
    out["hour_cos"] = np.cos(2 * np.pi * hour / 24)
    out["doy_sin"] = np.sin(2 * np.pi * doy / 365.25)
    out["doy_cos"] = np.cos(2 * np.pi * doy / 365.25)
    return out


def set2(df, g):
    out = {}
    # import headroom: same link columns on every region's row -> take them from any row of T
    first = df.drop_duplicates("T").set_index("T").reindex(g)
    head = {}
    for r in REGIONS:
        tot = 0
        for link, side in INTO[r]:
            f = first[f"ic_{link}_flow"]
            h = (first[f"ic_{link}_export_limit"] - f) if side == "to" else (f - first[f"ic_{link}_import_limit"])
            tot = tot + h.clip(lower=0)
        head[r] = tot
    head = pd.DataFrame(head, index=g)
    out["import_headroom"] = head
    out["headroom_drop"] = head - roll(head, 7 * DAY, "median", min_frac=0.1)

    loc_utc = g.tz_localize(NEM)
    for h, m in HORIZONS.items():
        hr = pd.DataFrame({r: (loc_utc + pd.Timedelta(minutes=m)).tz_convert(TZ[r]).hour for r in REGIONS}, index=g)
        off = (on_grid(df, f"cal_weekend_{h}", g).fillna(0) + on_grid(df, f"cal_holiday_{h}", g).fillna(0)) > 0
        out[f"peak_am_{h}"] = ((hr >= 6) & (hr < 9)).astype("float32")
        out[f"peak_pm_{h}"] = ((hr >= 17) & (hr < 21)).astype("float32")
        out[f"midday_low_{h}"] = ((hr >= 10) & (hr < 15) & off).astype("float32")

    dem = on_grid(df, "demand", g)
    wind = on_grid(df, "wind_cleared", g)
    solar_now = on_grid(df, "solar_uigf", g)
    out["wind_share"] = wind / dem.clip(lower=MIN_MW)
    out["wind_drop"] = wind - roll(wind, 7 * DAY, "median", min_frac=0.1)
    for h in HORIZONS:
        pdd = on_grid(df, f"pd_demand_{h}", g).clip(lower=MIN_MW)
        pds = on_grid(df, f"pd_solar_uigf_{h}", g)
        out[f"solar_ratio_{h}"] = pds / pdd
        out[f"wind_share_ahead_{h}"] = on_grid(df, f"pd_wind_uigf_{h}", g) / pdd
        out[f"solar_drop_{h}"] = pds - solar_now
        out[f"lor1_margin_{h}"] = on_grid(df, f"pa_spare_{h}", g) - on_grid(df, f"pa_lor1_level_{h}", g)
    out["margin_chg_1h"] = out["lor1_margin_1h"] - back(out["lor1_margin_1h"], 12)
    out["demand_chg_30m"] = dem - back(dem, 6)
    return out


def build(df):
    df = df.copy()
    df["T"] = pd.to_datetime(df["T"])
    g = grid(df)
    feats = {**set1(df, g), **set2(df, g)}
    long = pd.concat([to_long(w.astype("float32"), k) for k, w in feats.items()], axis=1).reset_index()
    out = df.merge(long, on=["T", "region"], how="left")
    s2 = [k for k in feats if k.startswith(tuple(SET2_PREFIXES))]
    s1 = [k for k in feats if k not in s2]
    return out, s1, s2


def report(df, s1, s2):
    print(f"\nderived: set 1 {len(s1)}, set 2 {len(s2)}  ->  {df.shape[1]} columns")
    miss = df[s1 + s2].isna().mean().mul(100).sort_values(ascending=False)
    print("missing % (top 12):")
    print(miss.head(12).round(2).to_string())
    d = df[(df.split != "gap") & df.label_1h.notna()]
    print("\nmean of a few features by label_1h (sanity: spikes should differ):")
    cols = ["rrp_mom_1h", "n_spike_24h", "pd_jump_1h", "import_headroom", "wind_share", "lor1_margin_1h", "peak_pm_1h"]
    print(d.groupby("label_1h")[cols].mean().round(2).to_string())
    row = df[(df.region == "SA1")].iloc[DAY * 30]
    print(f"\nSA1 row at {row['T']} (spot check):")
    print(row[s1 + s2].to_string())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw", default="data/processed/training_set/training_raw_v1.parquet")
    ap.add_argument("--out", default="data/processed/training_set/training_v2.parquet")
    a = ap.parse_args()
    t0 = time.time()
    raw = pd.read_parquet(a.raw)
    print(f"raw: {len(raw):,} rows x {raw.shape[1]} columns  ({time.time() - t0:.0f} s)")
    df, s1, s2 = build(raw)
    print(f"built  ({time.time() - t0:.0f} s)")
    report(df, s1, s2)
    out = Path(a.out)
    df.to_parquet(out, index=False)
    out.with_suffix(".features.json").write_text(json.dumps({"set1": s1, "set2": s2}, indent=1))
    print(f"\nWritten {len(df):,} rows x {df.shape[1]} columns -> {out}  ({time.time() - t0:.0f} s)")
    print(f"feature lists -> {out.with_suffix('.features.json')}")


if __name__ == "__main__":
    main()
