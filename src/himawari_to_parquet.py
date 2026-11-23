"""Source 1, step 3 — turn one Himawari-9 cloud file into two Parquet tables
for manual upload to the platform.

  1. Pixel grid (reference, built once)
       data/reference/himawari9_pixels_nem.parquet
       pixel_id, row, col, lat, lon, state_code, nem_region
     - starts from the NEM box grid made by himawari_sample.py
     - keeps only pixels inside a NEM state (ABS full-detail boundaries)
     - pixel_id = row * 5500 + col: stable, because the satellite grid is fixed

  2. Cloud (one per timestamp)
       data/interim/himawari/cloud/YYYY-MM-DD/cloud_YYYYMMDD_HHMM.parquet
       scan_time, pixel_id, cloud_prob_pct (0-100), cloud_mask (0-3)
       + cloud_YYYYMMDD_HHMM.manifest.json (NOAA scan start/end, product created)

Timestamps
  scan_time   : nominal scan time (the 10-minute slot), the join key
  ingested_at : NOT written to the file: the platform stamps it at load.
                --simulate-ingested adds scan_time + --lag-min instead, flagged in
                the manifest, for platforms that cannot stamp load time.

Also checks that the lat/lon stored in the file agree with the ones satpy
computed (the grid we saved earlier).

Run from the project root (~/nemcast), after himawari_sample.py and
fetch_abs_boundaries.py:

    python src/himawari_to_parquet.py --time 2026-01-15T03:00
"""
import argparse
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import xarray as xr

FULL_DISK = 5500
LAG_MIN = 20          # overwritten by --lag-min
SIMULATE_INGESTED = False
BOX_GRID = Path("data/reference/himawari9_grid_nem.parquet")
STATES = Path("data/reference/abs_ste_2021.parquet")
PIXELS = Path("data/reference/himawari9_pixels_nem.parquet")
RAW_DIR = Path("data/raw/himawari/cmsk")
CLOUD_DIR = Path("data/interim/himawari/cloud")


def find_raw(t: datetime) -> Path:
    hits = sorted(RAW_DIR.glob(f"AHI-CMSK_*_s{t:%Y%m%d%H%M}*.nc"))
    if not hits:
        raise FileNotFoundError(f"No local CMSK file for {t:%Y-%m-%d %H:%M} in {RAW_DIR}; "
                                "run himawari_sample.py --time ... first")
    return hits[0]


def build_pixel_grid() -> pd.DataFrame:
    if PIXELS.exists():
        print(f"Pixel grid already built: {PIXELS}")
        return pd.read_parquet(PIXELS)

    box = pd.read_parquet(BOX_GRID)
    print(f"Box grid: {len(box):,} pixels")
    states = gpd.read_parquet(STATES)
    nem = states[states.nem_region.notna()][["state_code", "nem_region", "geometry"]]

    pts = gpd.GeoDataFrame(box, geometry=gpd.points_from_xy(box.lon, box.lat), crs="EPSG:4326")
    pts = pts.to_crs(nem.crs)   # GDA2020; differs from WGS84 by ~1-2 m, irrelevant at 2 km
    print("Assigning pixels to NEM states (point in polygon, may take a minute)...")
    joined = gpd.sjoin(pts, nem, predicate="within", how="inner")

    grid = pd.DataFrame({
        "pixel_id": (joined.row.astype("int64") * FULL_DISK + joined.col).astype("int32"),
        "row": joined.row.astype("int16"),
        "col": joined.col.astype("int16"),
        "lat": joined.lat.astype("float32"),
        "lon": joined.lon.astype("float32"),
        "state_code": joined.state_code.astype(str),
        "nem_region": joined.nem_region.astype(str),
    }).drop_duplicates("pixel_id").sort_values("pixel_id").reset_index(drop=True)

    PIXELS.parent.mkdir(parents=True, exist_ok=True)
    grid.to_parquet(PIXELS, index=False)
    print(f"Pixel grid: {len(grid):,} pixels inside NEM states -> {PIXELS}")
    print(grid.nem_region.value_counts().to_string())
    return grid


def check_geolocation(ds: xr.Dataset, grid: pd.DataFrame) -> None:
    """Compare lat/lon stored in the file with the satpy-derived grid."""
    sample = grid.sample(min(5000, len(grid)), random_state=0)
    r = xr.DataArray(sample.row.values, dims="p")
    c = xr.DataArray(sample.col.values, dims="p")
    lat_f = ds["Latitude"].isel(Rows=r, Columns=c).values
    lon_f = ds["Longitude"].isel(Rows=r, Columns=c).values
    dlat = np.nanmax(np.abs(lat_f - sample.lat.values))
    dlon = np.nanmax(np.abs(lon_f - sample.lon.values))
    print(f"Geolocation check ({len(sample):,} pixels): max |Δlat| {dlat:.4f}°, max |Δlon| {dlon:.4f}° "
          f"(~{max(dlat, dlon) * 111:.2f} km)")


def build_cloud(ds: xr.Dataset, grid: pd.DataFrame, t: datetime) -> pd.DataFrame:
    r0, r1 = int(grid.row.min()), int(grid.row.max()) + 1
    c0, c1 = int(grid.col.min()), int(grid.col.max()) + 1
    prob = ds["CloudProbability"].isel(Rows=slice(r0, r1), Columns=slice(c0, c1)).values
    mask = ds["CloudMask"].isel(Rows=slice(r0, r1), Columns=slice(c0, c1)).values

    rr, cc = grid.row.values - r0, grid.col.values - c0
    p, m = prob[rr, cc], mask[rr, cc]

    out = pd.DataFrame({
        "scan_time": pd.Timestamp(t),
        "pixel_id": grid.pixel_id.values,
        "cloud_prob_pct": pd.array(np.where(np.isfinite(p), np.rint(p * 100), np.nan), dtype="UInt8"),
        "cloud_mask": pd.array(np.where(np.isfinite(m), m, np.nan), dtype="UInt8"),
    })
    missing = out.cloud_prob_pct.isna().mean()
    print(f"Cloud table: {len(out):,} rows, missing values {missing:.2%}")
    return out


def summarise(cloud: pd.DataFrame, grid: pd.DataFrame) -> None:
    d = cloud.merge(grid[["pixel_id", "nem_region"]], on="pixel_id")
    s = d.groupby("nem_region").agg(
        pixels=("pixel_id", "size"),
        mean_cloud_prob_pct=("cloud_prob_pct", "mean"),
        share_cloudy=("cloud_mask", lambda x: (x >= 2).mean()),
    )
    print("\nCloud by NEM region (area-based, not yet weighted by solar capacity):")
    print(s.round(2).to_string())


def noaa_times(raw: Path) -> dict:
    """NOAA file names carry s<start> e<end> c<created>, e.g. s202601150300207 (YYYYMMDDhhmmss + tenths)."""
    out = {}
    for key, tag in (("scan_start", "s"), ("scan_end", "e"), ("product_created", "c")):
        m = re.search(rf"_{tag}(\d{{14}})", raw.name)
        if m:
            out[key] = datetime.strptime(m.group(1), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat()
    return out


def write_manifest(out: Path, raw: Path, t: datetime, rows: int) -> None:
    man = {
        "file": out.name, "rows": rows,
        "scan_time": t.isoformat(),
        "noaa": {"source_file": raw.name, **noaa_times(raw)},
        "ingested_at": ({"value": (t + timedelta(minutes=LAG_MIN)).isoformat(), "simulated": True,
                         "rule": f"scan_time + {LAG_MIN} min"} if SIMULATE_INGESTED
                        else "not in file: stamped by the platform at load"),
        "columns": {"scan_time": "timestamp UTC", "pixel_id": "int32",
                    "cloud_prob_pct": "uint8 0-100", "cloud_mask": "uint8 0-3"},
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    out.with_suffix(".manifest.json").write_text(json.dumps(man, indent=2))
    print(f"-> {out.with_suffix('.manifest.json')}")
    print(f"   NOAA scan {man['noaa'].get('scan_start')} -> {man['noaa'].get('scan_end')}, "
          f"product created {man['noaa'].get('product_created')}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--time", required=True, help="UTC, e.g. 2026-01-15T03:00")
    ap.add_argument("--simulate-ingested", action="store_true",
                    help="add a simulated ingested_at column (only if the platform cannot stamp load time)")
    ap.add_argument("--lag-min", type=int, default=20, help="lag used with --simulate-ingested (minutes)")
    args = ap.parse_args()
    global LAG_MIN, SIMULATE_INGESTED
    LAG_MIN, SIMULATE_INGESTED = args.lag_min, args.simulate_ingested
    t = datetime.fromisoformat(args.time).replace(tzinfo=timezone.utc)

    grid = build_pixel_grid()
    raw = find_raw(t)
    print(f"Raw file: {raw.name}")
    with xr.open_dataset(raw) as ds:
        check_geolocation(ds, grid)
        cloud = build_cloud(ds, grid, t)

    out = CLOUD_DIR / f"{t:%Y-%m-%d}" / f"cloud_{t:%Y%m%d_%H%M}.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    if SIMULATE_INGESTED:
        cloud.insert(1, "ingested_at", cloud.scan_time + pd.Timedelta(minutes=LAG_MIN))
    cloud.to_parquet(out, index=False)
    write_manifest(out, raw, t, len(cloud))
    print(f"-> {out} ({out.stat().st_size/1e6:.1f} MB)")
    summarise(cloud, grid)


if __name__ == "__main__":
    main()
