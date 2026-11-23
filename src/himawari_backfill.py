"""Backfill Himawari-9 cloud, one scan every 10 minutes, over a time range.

For each 10-minute slot it reads ONLY the NEM part of the NOAA cloud file
(partial S3 read, ~5 MB instead of 345 MB) and writes:

  1. Pixel cloud table (same as himawari_to_parquet.py), per scan
       data/interim/himawari/cloud/trading_day=YYYY-MM-DD/cloud_YYYYMMDD_HHMM.parquet  (+ .manifest.json)
       scan_time, pixel_id, cloud_prob_pct (0-100), cloud_mask (0-3)
  2. Region features, one CSV per trading day, all scans of that day (5 rows per scan)
       data/interim/himawari/region_features/trading_day=YYYY-MM-DD/region_features_YYYYMMDD.csv
       same columns as the CaféBot pipeline output (Total_By_Region):
       scan_time, nem_region, rooftop_mw_total, rooftop_mw_cloud, rooftop_cloud_share,
       farm_mw_total, farm_mw_cloud, farm_cloud_share (0 when a region has no farms),
       capacity_with_cloud_data

Trading day = AEMO's 04:00-04:00 NEM time (UTC+10), same folders as dispatchprice/.
Times on the command line and in the files are UTC; scan_time is the nominal 10-minute slot.

Resumable: a scan whose pixel file already exists is skipped (its region rows are
recomputed from that file), so you can stop with Ctrl+C and run the same command again.
Missing scans on NOAA are listed at the end, not filled.

Run from the project root (~/nemcast):
    python src/himawari_backfill.py --start 2026-11-12T18:00            # = trading day 13 Nov, to now
    python src/himawari_backfill.py --start 2026-11-12T18:00 --end 2026-11-13T18:00 --workers 4
    python src/himawari_backfill.py --start ... --no-pixels             # region features only (no 760k-row files)
"""
import argparse
import json
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

BUCKET, PRODUCT = "noaa-himawari9", "AHI-L2-FLDK-Clouds"
PIXELS = Path("data/reference/himawari9_pixels_nem.parquet")
CAPACITY = Path("data/reference/capacity_grid_202601.parquet")
CLOUD_DIR = Path("data/interim/himawari/cloud")
FEAT_DIR = Path("data/interim/himawari/region_features")
NEM_TZ = timezone(timedelta(hours=10))


def trading_day(t_utc: datetime) -> str:
    return (t_utc.astimezone(NEM_TZ).replace(tzinfo=None) - timedelta(hours=4, microseconds=1)).strftime("%Y-%m-%d")


def slots(start: datetime, end: datetime):
    t = start.replace(minute=start.minute - start.minute % 10, second=0, microsecond=0)
    while t <= end:
        yield t
        t += timedelta(minutes=10)


def pixel_path(t: datetime) -> Path:
    return CLOUD_DIR / f"trading_day={trading_day(t)}" / f"cloud_{t:%Y%m%d_%H%M}.parquet"


# ---------- worker: one scan ----------
_GRID = None


def _grid():
    global _GRID
    if _GRID is None:
        _GRID = pd.read_parquet(PIXELS, columns=["pixel_id", "row", "col"])
    return _GRID


def open_scan(t: datetime):
    """Return (xarray Dataset, file name) for slot t, or (None, None) if NOAA has no file."""
    import s3fs
    import xarray as xr
    fs = s3fs.S3FileSystem(anon=True)
    folder = f"{BUCKET}/{PRODUCT}/{t:%Y/%m/%d/%H%M}/"
    try:
        keys = [k for k in fs.ls(folder) if "CMSK" in k]
    except FileNotFoundError:
        return None, None
    if not keys:
        return None, None
    f = fs.open(keys[0], "rb", block_size=2**20, cache_type="none")   # 'none': no read-ahead, ~5 MB per scan
    return xr.open_dataset(f, engine="h5netcdf"), Path(keys[0]).name


def process_scan(t: datetime, keep_pixels: bool, opener=None):
    """Read the NEM part of one scan and return the pixel table (or None if missing)."""
    out = pixel_path(t)
    if out.exists():
        return {"t": t, "status": "skipped", "cloud": pd.read_parquet(out, columns=["pixel_id", "cloud_prob_pct"])}
    opener = opener or open_scan
    for attempt in range(3):
        try:
            ds, name = opener(t)
            break
        except Exception as e:   # network hiccup: retry
            if attempt == 2:
                return {"t": t, "status": "error", "error": str(e)}
            time.sleep(5 * (attempt + 1))
    if ds is None:
        return {"t": t, "status": "missing"}
    g = _grid()
    r0, r1, c0, c1 = int(g.row.min()), int(g.row.max()) + 1, int(g.col.min()), int(g.col.max()) + 1
    try:
        prob = ds["CloudProbability"].isel(Rows=slice(r0, r1), Columns=slice(c0, c1)).values
        mask = ds["CloudMask"].isel(Rows=slice(r0, r1), Columns=slice(c0, c1)).values if keep_pixels else None
    finally:
        ds.close()
    rr, cc = g.row.values - r0, g.col.values - c0
    p = prob[rr, cc].astype("float64")
    # Valid probabilities are 0-1. Anything else (a fill value NOAA did not flag as missing,
    # e.g. -999 or 65535 in some files) is treated as missing, never cast into a wrong 0-255 value.
    bad_p = ~np.isfinite(p) | (p < 0) | (p > 1.0001)
    pct = np.where(bad_p, np.nan, np.clip(np.rint(p * 100), 0, 100))
    cloud = pd.DataFrame({
        "scan_time": pd.Timestamp(t.replace(tzinfo=None)),
        "pixel_id": g.pixel_id.values,
        "cloud_prob_pct": pd.array(pct, dtype="Float64").astype("UInt8"),
    })
    invalid_share = float((bad_p & np.isfinite(p)).mean())   # out-of-range values, not plain NaN
    if keep_pixels:
        m = mask[rr, cc].astype("float64")
        m = np.where(np.isfinite(m) & (m >= 0) & (m <= 3), np.rint(m), np.nan)
        cloud["cloud_mask"] = pd.array(m, dtype="Float64").astype("UInt8")
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        cloud.to_parquet(tmp, index=False)
        tmp.replace(out)                       # complete file or nothing
        out.with_suffix(".manifest.json").write_text(json.dumps({
            "scan_time": t.isoformat(), "rows": len(cloud), "noaa_file": name,
            "missing_share": round(float(cloud.cloud_prob_pct.isna().mean()), 4),
            "out_of_range_share": round(invalid_share, 4),
            "ingested_at": "not in file: stamped by the platform at load",
            "built_at": datetime.now(timezone.utc).isoformat()}, indent=2))
    return {"t": t, "status": "done", "cloud": cloud[["pixel_id", "cloud_prob_pct"]],
            "missing_share": float(cloud.cloud_prob_pct.isna().mean()), "out_of_range": invalid_share}


# ---------- region features ----------
def region_rows(t: datetime, cloud: pd.DataFrame, cap: pd.DataFrame) -> pd.DataFrame:
    d = cap.merge(cloud, on="pixel_id", how="left")
    d["p"] = d.cloud_prob_pct.astype("float") / 100
    ok = d.p.notna()
    d["roof_c"] = np.where(ok, d.rooftop_kw * d.p, 0.0) / 1e3
    d["farm_c"] = np.where(ok, d.farm_mw * d.p, 0.0)
    d["roof"], d["cap_ok"] = d.rooftop_kw / 1e3, np.where(ok, d.rooftop_kw / 1e3 + d.farm_mw, 0.0)
    s = d.groupby("nem_region").agg(roof=("roof", "sum"), roof_c=("roof_c", "sum"), farm=("farm_mw", "sum"),
                                    farm_c=("farm_c", "sum"), cap_ok=("cap_ok", "sum")).reset_index()
    return pd.DataFrame({
        "scan_time": pd.Timestamp(t.replace(tzinfo=None)), "nem_region": s.nem_region,
        "rooftop_mw_total": s.roof.round(1), "rooftop_mw_cloud": s.roof_c.round(1),
        "rooftop_cloud_share": (s.roof_c / s.roof).where(s.roof > 0, 0).round(3),
        "farm_mw_total": s.farm.round(1), "farm_mw_cloud": s.farm_c.round(1),
        "farm_cloud_share": (s.farm_c / s.farm).where(s.farm > 0, 0).round(3),
        "capacity_with_cloud_data": (s.cap_ok / (s.roof + s.farm)).round(3),
    })


def write_day_files(rows: list) -> list:
    df = pd.concat(rows).sort_values(["scan_time", "nem_region"])
    df["trading_day"] = [trading_day(t.to_pydatetime().replace(tzinfo=timezone.utc)) for t in df.scan_time]
    written = []
    for day, g in df.groupby("trading_day"):
        out = FEAT_DIR / f"trading_day={day}" / f"region_features_{day.replace('-', '')}.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():   # merge with what an earlier run wrote for the same day
            old = pd.read_csv(out, parse_dates=["scan_time"])
            g = pd.concat([old, g.drop(columns="trading_day")]).drop_duplicates(["scan_time", "nem_region"], keep="last")
        g = g.drop(columns="trading_day", errors="ignore").sort_values(["scan_time", "nem_region"])
        g.to_csv(out, index=False, date_format="%Y-%m-%d %H:%M:%S")
        written.append((out, g.scan_time.nunique()))
    return written


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", required=True, help="UTC, e.g. 2026-11-12T18:00 (= start of trading day 13 Nov)")
    ap.add_argument("--end", help="UTC, default: 30 min ago (NOAA publishes ~20 min after the scan)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--capacity", default=str(CAPACITY))
    ap.add_argument("--no-pixels", action="store_true", help="skip the per-scan pixel files (region features only)")
    a = ap.parse_args()
    start = datetime.fromisoformat(a.start).replace(tzinfo=timezone.utc)
    end = (datetime.fromisoformat(a.end).replace(tzinfo=timezone.utc) if a.end
           else datetime.now(timezone.utc) - timedelta(minutes=30))
    todo = list(slots(start, end))
    for p in (PIXELS, Path(a.capacity)):
        if not p.exists():
            sys.exit(f"Missing {p}: run the reference scripts first")
    cap = pd.read_parquet(a.capacity, columns=["pixel_id", "nem_region", "rooftop_kw", "farm_mw"])
    print(f"{len(todo)} scans from {todo[0]:%Y-%m-%d %H:%M} to {todo[-1]:%Y-%m-%d %H:%M} UTC, "
          f"{a.workers} workers, capacity {a.capacity}")

    rows, status, t0 = [], {"done": 0, "skipped": 0, "missing": [], "error": [], "odd": []}, time.time()
    try:
        with ProcessPoolExecutor(max_workers=a.workers) as ex:
            futs = {ex.submit(process_scan, t, not a.no_pixels): t for t in todo}
            for i, fut in enumerate(as_completed(futs), 1):
                try:
                    r = fut.result()
                except Exception as e:      # one bad scan never stops the run
                    r = {"t": futs[fut], "status": "error", "error": f"{type(e).__name__}: {e}"}
                if r.get("out_of_range"):
                    status["odd"].append(f"{r['t']:%H:%M} {r['out_of_range']:.1%}")
                if r["status"] in ("done", "skipped"):
                    status[r["status"]] += 1
                    rows.append(region_rows(r["t"], r["cloud"], cap))
                else:
                    status[r["status"]].append(f"{r['t']:%Y-%m-%d %H:%M}" + (f" ({r['error'][:60]})" if r.get("error") else ""))
                if i % 12 == 0 or i == len(todo):
                    el = time.time() - t0
                    print(f"  {i}/{len(todo)}  done {status['done']}  skipped {status['skipped']}  "
                          f"missing {len(status['missing'])}  errors {len(status['error'])}  "
                          f"elapsed {el/60:.0f} min, ~{el/i*(len(todo)-i)/60:.0f} min left", flush=True)
    except KeyboardInterrupt:
        print("\nStopped: saving what is done. Run the same command again to continue.")
    if rows:
        for out, n in write_day_files(rows):
            print(f"-> {out} ({n} scans)")
    if status["missing"]:
        print(f"\nNot on NOAA ({len(status['missing'])}): {', '.join(status['missing'][:20])}"
              f"{' …' if len(status['missing']) > 20 else ''}")
    if status["odd"]:
        print(f"\nScans with out-of-range values set to missing ({len(status['odd'])}): {', '.join(status['odd'][:12])}")
    if status["error"]:
        print(f"\nErrors, will be retried next run ({len(status['error'])}): {'; '.join(status['error'][:5])}")


if __name__ == "__main__":
    main()
