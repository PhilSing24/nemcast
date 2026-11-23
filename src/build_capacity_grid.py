"""Capacity grid: put rooftop solar (postcodes, kW) and solar farms (points, MW)
onto the Himawari-9 pixel grid, then (optionally) weight one cloud image by it.

Rooftop (CER kW per postcode, ABS Postal Area polygons)
  * each pixel centre is assigned to the postcode polygon it falls in
  * a postcode's kW is spread equally over its pixels (pixels are near-equal
    area locally, so this is an area-weighted spread)
  * small postcodes containing no pixel centre (dense cities) give their kW
    to the pixel nearest their centre, so no capacity is lost
  * capacity keeps its postcode's NEM region

Farms (AEMO DUIDs with a location from match_solar_farms.py)
  * each located DUID goes to its nearest pixel; distance is reported
  * DUIDs without a location are counted, not dropped silently

Output
  data/reference/capacity_grid_<asof>.parquet / .csv
      pixel_id, nem_region, rooftop_kw, farm_mw
  Conservation check: the grid's totals must equal the inputs' totals.

With --cloud <cloud parquet>: the 'weighted sum' step for that timestamp.
  data/interim/himawari/region_features_<YYYYMMDD_HHMM>.parquet / .csv
      per region: rooftop / farm capacity, capacity under cloud (expected
      MW = capacity x cloud probability), share under cloud, coverage

Run from the project root (~/nemcast):
    python src/build_capacity_grid.py --asof 202601 \
        --cloud data/interim/himawari/cloud/2026-01-15/cloud_20260115_0300.parquet
"""
import argparse
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd

REF = Path("data/reference")
PIXELS = REF / "himawari9_pixels_nem.parquet"
POA = REF / "abs_poa_2021.parquet"
FARMS = REF / "solar_farms_duid.parquet"
FEATURES_DIR = Path("data/interim/himawari")
METRIC_CRS = "EPSG:9473"   # GDA2020 Australian Albers: metres, equal area


def load_pixels() -> gpd.GeoDataFrame:
    p = pd.read_parquet(PIXELS)
    return gpd.GeoDataFrame(p, geometry=gpd.points_from_xy(p.lon, p.lat), crs="EPSG:4326").to_crs(METRIC_CRS)


def rooftop_on_grid(pix: gpd.GeoDataFrame, asof: str) -> pd.DataFrame:
    cap = pd.read_parquet(REF / f"rooftop_capacity_poa_{asof}.parquet")
    cap = cap[cap.nem_region.notna() & (cap.capacity_kw > 0)][["poa_code", "capacity_kw", "nem_region"]]
    poa = gpd.read_parquet(POA)[["poa_code", "geometry"]].to_crs(METRIC_CRS)
    poa = poa.merge(cap, on="poa_code")
    print(f"Rooftop: {len(poa):,} NEM postcodes with capacity, {poa.capacity_kw.sum()/1e6:,.2f} GW")

    hit = gpd.sjoin(pix[["pixel_id", "geometry"]], poa[["poa_code", "geometry"]], predicate="within", how="inner")
    hit = hit.drop_duplicates("pixel_id")           # a pixel on a shared border: keep one
    n_pix = hit.groupby("poa_code").size().rename("n_pix")
    a = hit[["pixel_id", "poa_code"]].merge(n_pix, on="poa_code").merge(cap, on="poa_code")
    a["rooftop_kw"] = a.capacity_kw / a.n_pix

    # Postcodes too small to contain a pixel centre: nearest pixel to their centre.
    small = poa[~poa.poa_code.isin(n_pix.index)].copy()
    if len(small):
        small["geometry"] = small.geometry.representative_point()
        near = gpd.sjoin_nearest(small, pix[["pixel_id", "geometry"]], how="left", distance_col="dist_m")
        near = near.drop_duplicates("poa_code")
        print(f"  {len(small)} postcodes contain no pixel centre ({small.capacity_kw.sum()/1e3:,.0f} MW); "
              f"assigned to nearest pixel (median {near.dist_m.median()/1e3:.1f} km away)")
        a = pd.concat([a, near.assign(rooftop_kw=near.capacity_kw)[["pixel_id", "poa_code", "nem_region", "rooftop_kw"]]])

    out = a.groupby(["pixel_id", "nem_region"], as_index=False).rooftop_kw.sum()
    print(f"  spread over {out.pixel_id.nunique():,} pixels")
    return out


def farms_on_grid(pix: gpd.GeoDataFrame) -> pd.DataFrame:
    f = pd.read_parquet(FARMS)
    loc = f[f.lat.notna()].copy()
    miss = f[f.lat.isna()]
    print(f"Farms: {len(f)} DUIDs, {f.reg_mw.sum():,.0f} MW; located {len(loc)} ({loc.reg_mw.sum():,.0f} MW), "
          f"missing {len(miss)} ({miss.reg_mw.sum():,.0f} MW)")
    g = gpd.GeoDataFrame(loc, geometry=gpd.points_from_xy(loc.lon.astype(float), loc.lat.astype(float)),
                         crs="EPSG:4326").to_crs(METRIC_CRS)
    near = gpd.sjoin_nearest(g, pix[["pixel_id", "geometry"]], how="left", distance_col="dist_m").drop_duplicates("duid")
    far = near[near.dist_m > 5000]
    print(f"  nearest pixel: median {near.dist_m.median()/1e3:.1f} km"
          + (f"; {len(far)} DUIDs more than 5 km from any NEM pixel: {far.duid.tolist()}" if len(far) else ""))
    # Capacity keeps the farm's AEMO region (source of truth), not the pixel's.
    return near.groupby(["pixel_id", "region"], as_index=False).reg_mw.sum().rename(
        columns={"region": "nem_region", "reg_mw": "farm_mw"})


def region_features(grid: pd.DataFrame, cloud_path: Path) -> pd.DataFrame:
    c = pd.read_parquet(cloud_path)[["timestamp_utc", "pixel_id", "cloud_prob_pct"]]
    ts = c.timestamp_utc.iloc[0]
    d = grid.merge(c, on="pixel_id", how="left")
    d["p"] = d.cloud_prob_pct.astype("float") / 100
    d["has_cloud"] = d.p.notna()
    rows = []
    for r, g in d.groupby("nem_region"):
        ok = g[g.has_cloud]
        roof, farm = g.rooftop_kw.sum() / 1e3, g.farm_mw.sum()
        roof_c, farm_c = (ok.rooftop_kw * ok.p).sum() / 1e3, (ok.farm_mw * ok.p).sum()
        rows.append({
            "timestamp_utc": ts, "nem_region": r,
            "rooftop_mw": round(roof, 1), "rooftop_mw_under_cloud": round(roof_c, 1),
            "rooftop_cloud_share": round(roof_c / roof, 3) if roof else None,
            "farm_mw": round(farm, 1), "farm_mw_under_cloud": round(farm_c, 1),
            "farm_cloud_share": round(farm_c / farm, 3) if farm else None,
            "capacity_with_cloud_data": round((ok.rooftop_kw.sum() / 1e3 + ok.farm_mw.sum()) / (roof + farm), 3),
        })
    return pd.DataFrame(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof", required=True, help="rooftop snapshot, e.g. 202601")
    ap.add_argument("--cloud", help="cloud parquet for one timestamp (optional)")
    a = ap.parse_args()

    pix = load_pixels()
    print(f"Pixel grid: {len(pix):,} NEM pixels")
    roof = rooftop_on_grid(pix, a.asof)
    farm = farms_on_grid(pix)
    grid = roof.merge(farm, on=["pixel_id", "nem_region"], how="outer").fillna({"rooftop_kw": 0.0, "farm_mw": 0.0})
    grid["rooftop_kw"] = grid.rooftop_kw.round(3)

    # Conservation check: nothing created or lost on the way to the grid.
    roof_in = pd.read_parquet(REF / f"rooftop_capacity_poa_{a.asof}.parquet").query("nem_region.notna()").capacity_kw.sum()
    farm_in = pd.read_parquet(FARMS).dropna(subset=["lat"]).reg_mw.sum()
    print(f"\nConservation check: rooftop {grid.rooftop_kw.sum()/1e3:,.1f} MW on grid vs {roof_in/1e3:,.1f} MW in; "
          f"farms {grid.farm_mw.sum():,.1f} MW vs {farm_in:,.1f} MW in")

    out = REF / f"capacity_grid_{a.asof}"
    grid.to_parquet(out.with_suffix(".parquet"), index=False)
    grid.to_csv(out.with_suffix(".csv"), index=False)
    print(f"Capacity grid: {len(grid):,} rows ({grid.pixel_id.nunique():,} pixels) -> {out}.parquet")
    print("\nCapacity by region on the grid (MW):")
    print((grid.groupby("nem_region").agg(rooftop_mw=("rooftop_kw", lambda x: x.sum() / 1e3), farm_mw=("farm_mw", "sum")))
          .round(0).to_string())

    if a.cloud:
        feats = region_features(grid, Path(a.cloud))
        ts = pd.Timestamp(feats.timestamp_utc.iloc[0])
        fo = FEATURES_DIR / f"region_features_{ts:%Y%m%d_%H%M}"
        feats.to_parquet(fo.with_suffix(".parquet"), index=False)
        feats.to_csv(fo.with_suffix(".csv"), index=False)
        print(f"\n=== Solar under cloud, {ts:%Y-%m-%d %H:%M} UTC ===")
        print(feats.drop(columns="timestamp_utc").to_string(index=False))
        print(f"-> {fo}.parquet")


if __name__ == "__main__":
    main()
