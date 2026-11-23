"""Sources 6 + 7 — ABS boundaries (ASGS Edition 3, 2021, GDA2020).

Replaces the simplified data/reference/au_states.geojson with the ABS
full-detail state layer, and adds Postal Areas (postcode polygons) mapped to
NEM regions.

Steps
  1. Download the two official zips, unchanged, to data/raw/abs/
     (+ a .meta.json sidecar: url, size, sha256, downloaded_at).
  2. Read straight from the zips; drop the ABS non-spatial rows
     (e.g. "Migratory - Offshore - Shipping", "No usual address").
  3. Check validity; repair with make_valid only if needed (should be rare).
  4. States -> NEM region (ACT is part of NSW1; WA, NT, Other Territories
     are not in the NEM).
  5. Postal Areas -> state, by area overlap. Postcodes crossing a state
     border keep their main state and are flagged, with the share recorded.

Outputs (data/reference/)
  abs_ste_2021.parquet       GeoParquet, state polygons + nem_region
  abs_poa_2021.parquet       GeoParquet, postcode polygons + state + nem_region
  abs_poa_2021_region.csv    no geometry: the postcode -> region mapping,
                             ready for the platform (CSV-only ingestion)

Run from the project root (~/nemcast):
    python src/fetch_abs_boundaries.py
"""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import geopandas as gpd
import pandas as pd
import requests

BASE = ("https://www.abs.gov.au/statistics/standards/"
        "australian-statistical-geography-standard-asgs/"
        "edition-3-july-2021-june-2026/access-and-downloads/digital-boundary-files/")
FILES = {
    "ste": "STE_2021_AUST_SHP_GDA2020.zip",
    "poa": "POA_2021_AUST_GDA2020_SHP.zip",
}
RAW_DIR = Path("data/raw/abs")
REF_DIR = Path("data/reference")

AREA_CRS = "EPSG:9473"   # GDA2020 / Australian Albers: equal-area, for overlaps
NEM_REGION = {           # ABS state code -> NEM region
    "1": "NSW1",  # New South Wales
    "2": "VIC1",  # Victoria
    "3": "QLD1",  # Queensland
    "4": "SA1",   # South Australia
    "5": None,    # Western Australia (not NEM)
    "6": "TAS1",  # Tasmania
    "7": None,    # Northern Territory (not NEM)
    "8": "NSW1",  # Australian Capital Territory (within NSW1)
    "9": None,    # Other Territories
}


# ---------------------------------------------------------------- download
def download(name: str) -> Path:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    url, local = BASE + name, RAW_DIR / name
    if not local.exists():
        print(f"Downloading {url}")
        with requests.get(url, stream=True, timeout=120,
                          headers={"User-Agent": "nemcast/1.0"}) as r:
            r.raise_for_status()
            with open(local, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
    sha = hashlib.sha256(local.read_bytes()).hexdigest()
    meta = {"url": url, "size_bytes": local.stat().st_size, "sha256": sha,
            "downloaded_at": datetime.now(timezone.utc).isoformat()}
    local.with_suffix(".meta.json").write_text(json.dumps(meta, indent=2))
    print(f"  {name}: {meta['size_bytes']/1e6:.1f} MB, sha256 {sha[:12]}…")
    return local


# ---------------------------------------------------------------- read + clean
def col(gdf, prefix):
    """Shapefile field names are truncated (e.g. STE_CODE21); find by prefix."""
    hits = [c for c in gdf.columns if c.upper().startswith(prefix)]
    if not hits:
        raise KeyError(f"no column starting with {prefix}: {list(gdf.columns)}")
    return hits[0]


def read_clean(path: Path, label: str) -> gpd.GeoDataFrame:
    gdf = gpd.read_file(f"zip://{path}")
    n = len(gdf)
    empty = gdf.geometry.isna() | gdf.geometry.is_empty
    if empty.any():
        print(f"  {label}: dropping {empty.sum()} non-spatial rows")
    gdf = gdf[~empty].copy()
    bad = ~gdf.geometry.is_valid
    if bad.any():
        print(f"  {label}: repairing {bad.sum()} invalid geometries")
        gdf.loc[bad, "geometry"] = gdf.loc[bad, "geometry"].make_valid()
    print(f"  {label}: {len(gdf)}/{n} rows kept, CRS {gdf.crs}")
    return gdf


# ---------------------------------------------------------------- states
def build_states(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    out = gpd.GeoDataFrame({
        "state_code": gdf[col(gdf, "STE_CODE")].astype(str),
        "state_name": gdf[col(gdf, "STE_NAME")],
        "area_sqkm": gdf[col(gdf, "AREASQKM")].astype(float),
    }, geometry=gdf.geometry, crs=gdf.crs)
    out["nem_region"] = out.state_code.map(NEM_REGION)
    print("\nStates:")
    for _, r in out.iterrows():
        print(f"  {r.state_code} {r.state_name:<30} {r.area_sqkm:>12,.0f} km²  -> {r.nem_region}")
    return out


# ---------------------------------------------------------------- postcodes
def build_postcodes(poa: gpd.GeoDataFrame, ste: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    p = gpd.GeoDataFrame({
        "poa_code": poa[col(poa, "POA_CODE")].astype(str),
        "area_sqkm": poa[col(poa, "AREASQKM")].astype(float),
    }, geometry=poa.geometry, crs=poa.crs)

    # Which states does each postcode touch? Cheap for the ~95% inside one state.
    hits = gpd.sjoin(p, ste[["state_code", "geometry"]], predicate="intersects", how="left")
    n_states = hits.groupby("poa_code").state_code.nunique()
    single = n_states[n_states == 1].index
    multi = n_states[n_states > 1].index
    none = n_states[n_states == 0].index
    print(f"\nPostal Areas: {len(p)} total, {len(single)} in one state, "
          f"{len(multi)} touching several, {len(none)} in none")

    rows = []
    one = hits[hits.poa_code.isin(single)].drop_duplicates("poa_code")
    rows += [{"poa_code": r.poa_code, "state_code": r.state_code, "state_share": 1.0}
             for r in one.itertuples()]

    # Border postcodes: measure the overlap in an equal-area projection.
    if len(multi):
        pa = p[p.poa_code.isin(multi)].to_crs(AREA_CRS)
        sa = ste.to_crs(AREA_CRS)
        inter = gpd.overlay(pa[["poa_code", "geometry"]], sa[["state_code", "geometry"]],
                            how="intersection", keep_geom_type=True)
        inter["a"] = inter.geometry.area
        inter["share"] = inter.a / inter.groupby("poa_code").a.transform("sum")
        main = inter.sort_values("share", ascending=False).drop_duplicates("poa_code")
        rows += [{"poa_code": r.poa_code, "state_code": r.state_code, "state_share": r.share}
                 for r in main.itertuples()]
        # Shares below ~1% are usually boundary noise, not real cross-border postcodes.
        real = main[main.share < 0.99]
        if len(real):
            print(f"  {len(real)} postcodes genuinely span a state border, e.g.:")
            for r in real.head(5).itertuples():
                print(f"    {r.poa_code}: {r.share:.0%} in state {r.state_code}")

    m = pd.DataFrame(rows)
    out = p.merge(m, on="poa_code", how="left")
    out["nem_region"] = out.state_code.map(NEM_REGION)
    out["cross_border"] = out.state_share < 0.99
    unmatched = out.state_code.isna().sum()
    if unmatched:
        print(f"  WARNING: {unmatched} postcodes matched no state")
    print("\nPostcodes per NEM region:")
    print(out.nem_region.fillna("not NEM").value_counts().to_string())
    return out


# ---------------------------------------------------------------- main
def main():
    print("Downloading ABS boundaries")
    ste_zip, poa_zip = download(FILES["ste"]), download(FILES["poa"])

    print("\nReading and cleaning")
    ste = build_states(read_clean(ste_zip, "states"))
    poa = build_postcodes(read_clean(poa_zip, "postal areas"), ste)

    REF_DIR.mkdir(parents=True, exist_ok=True)
    ste.to_parquet(REF_DIR / "abs_ste_2021.parquet")
    poa.to_parquet(REF_DIR / "abs_poa_2021.parquet")
    poa.drop(columns="geometry").to_csv(REF_DIR / "abs_poa_2021_region.csv", index=False)
    print(f"\nWritten to {REF_DIR}/: abs_ste_2021.parquet, abs_poa_2021.parquet, "
          f"abs_poa_2021_region.csv")


if __name__ == "__main__":
    main()
