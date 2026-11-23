"""Step 8 tests.  python -m pytest tests/test_derived_features.py -q   (from ~/nemcast)

1. No leakage: change every raw value AFTER a cut time -> every derived feature at or before the cut is unchanged.
2. Hand-checked values: lags, momentum, counts, import headroom signs, AEMO error window, peaks, neighbours.
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import build_derived_features as bd  # noqa: E402

LINKS = ["NSW1_QLD1", "N_Q_MNSP1", "VIC1_NSW1", "V_SA", "V_S_MNSP1", "T_V_MNSP1"]


def fake_raw(days=40, seed=0):
    rng = np.random.default_rng(seed)
    T = pd.date_range("2023-01-01 04:05", periods=days * 288, freq="5min")
    n = len(T)
    per_t = {f"rrp_{bd.SHORT[r]}": rng.normal(80, 60, n) + (rng.random(n) < 0.02) * 2000 for r in bd.REGIONS}
    for l in LINKS:
        per_t[f"ic_{l}_flow"] = rng.normal(0, 200, n)
        per_t[f"ic_{l}_export_limit"] = rng.uniform(300, 900, n)
        per_t[f"ic_{l}_import_limit"] = -rng.uniform(300, 900, n)
    base = pd.DataFrame({"T": T, **per_t})
    rows = []
    for r in bd.REGIONS:
        d = base.copy()
        d["region"] = r
        d["split"] = "train"
        for c in ("demand", "wind_cleared", "solar_uigf"):
            d[c] = rng.uniform(200, 3000, n)
        for h in ("1h", "4h"):
            for c in ("pd_rrp", "pd_demand", "pd_solar_uigf", "pd_wind_uigf", "pa_spare", "pa_lor1_level"):
                d[f"{c}_{h}"] = rng.uniform(0, 3000, n)
            d[f"cal_weekend_{h}"] = rng.integers(0, 2, n)
            d[f"cal_holiday_{h}"] = 0
        d["label_1h"] = "normal"
        rows.append(d)
    return pd.concat(rows, ignore_index=True).sort_values(["T", "region"]).reset_index(drop=True)


def test_no_leakage():
    raw = fake_raw()
    cut = raw["T"].iloc[len(raw) // 2]
    a, s1, s2 = bd.build(raw)
    later = raw.copy()
    fut = later["T"] > cut
    num = [c for c in later.columns if c not in ("T", "region", "split", "label_1h")]
    rng = np.random.default_rng(99)
    later[num] = later[num].astype("float64")
    later.loc[fut, num] = rng.uniform(-5000, 5000, (fut.sum(), len(num)))
    b, _, _ = bd.build(later)
    keep = a["T"] <= cut
    for c in s1 + s2:
        x, y = a.loc[keep, c].to_numpy(), b.loc[keep, c].to_numpy()
        same = (x == y) | (np.isnan(x) & np.isnan(y))
        assert same.all(), f"{c} changed before the cut: uses future data"
    assert len(s1) == 32 and len(s2) == 20


def test_values():
    raw = fake_raw(days=35)
    df, _, _ = bd.build(raw)
    sa = df[df.region == "SA1"].set_index("T")
    t = sa.index[288 * 32 + 100]
    p = sa["rrp_SA"]
    assert np.isclose(sa.at[t, "rrp_lag_5m"], p.shift(1)[t])
    assert np.isclose(sa.at[t, "rrp_lag_7d"], p.shift(7 * 288)[t])
    assert np.isclose(sa.at[t, "rrp_mom_30m"], p[t] - p.shift(6)[t])
    assert sa.at[t, "n_spike_1h"] == (p.loc[:t].tail(12) > 300).sum()

    # headroom into SA = (export - flow) on V-SA and Murraylink, clipped at 0
    r = raw[(raw.region == "SA1") & (raw["T"] == t)].iloc[0]
    exp = sum(max(r[f"ic_{l}_export_limit"] - r[f"ic_{l}_flow"], 0) for l in ("V_SA", "V_S_MNSP1"))
    assert np.isclose(sa.at[t, "import_headroom"], exp, rtol=1e-5)
    # into TAS = flow - import_limit on Basslink (TAS is the "from" side)
    tas = df[(df.region == "TAS1") & (df["T"] == t)].iloc[0]
    assert np.isclose(tas.import_headroom, max(r["ic_T_V_MNSP1_flow"] - r["ic_T_V_MNSP1_import_limit"], 0), rtol=1e-5)

    # neighbours of SA = VIC only
    assert np.isclose(sa.at[t, "nbr_max_rrp"], r["rrp_VIC"], rtol=1e-5)

    # AEMO error: T' from T-240 to T-90; target half hour fully ended by T
    pd1 = sa["pd_rrp_1h"]
    errs = []
    for k in range(18, 49):
        tp = t - pd.Timedelta(minutes=5 * k)
        end = (tp + pd.Timedelta(minutes=60)).ceil("30min")
        assert end <= t
        act = p.loc[end - pd.Timedelta(minutes=25):end]
        if len(act) == 6:
            errs.append(act.mean() - pd1[tp])
    assert np.isclose(sa.at[t, "aemo_err_3h"], np.mean(errs), rtol=1e-4)


def test_peak_local_time():
    raw = fake_raw(days=2)
    df, _, _ = bd.build(raw)
    # 2023-01-01 is summer: Sydney = NEM + 1 h, Brisbane = NEM. T = 15:05 NEM -> T + 1 h = 16:05 NEM
    t = pd.Timestamp("2023-01-01 15:05")
    nsw = df[(df.region == "NSW1") & (df["T"] == t)].iloc[0]      # 17:05 Sydney -> evening peak
    qld = df[(df.region == "QLD1") & (df["T"] == t)].iloc[0]      # 16:05 Brisbane -> not yet
    assert nsw.peak_pm_1h == 1 and qld.peak_pm_1h == 0
