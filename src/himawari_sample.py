"""Source 1, step 1 — fetch ONE Himawari-9 cloud-mask file, inspect it,
derive the pixel grid over the NEM, and save a quick-look plot.

Run from the project root (~/nemcast):

    python src/himawari_sample.py --list
        -> shows the bucket's top-level product folders (discovery)

    python src/himawari_sample.py --time 2026-01-15T03:00
        -> time is UTC. 03:00 UTC is around midday on the east coast,
           so the scene is in daylight.

Outputs
    data/raw/himawari/cmsk/<original file>.nc        raw, unchanged
    data/raw/himawari/cmsk/<original file>.meta.json sidecar: key, size, etag, downloaded_at
    data/reference/himawari9_grid_nem.parquet        row, col, lat, lon for pixels in the NEM box
    data/interim/himawari/cmsk_quicklook_<time>.png  plot with state boundaries
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
import numpy as np
from botocore import UNSIGNED
from botocore.config import Config

BUCKET = "noaa-himawari9"
RAW_DIR = Path("data/raw/himawari/cmsk")
REF_DIR = Path("data/reference")
OUT_DIR = Path("data/interim/himawari")
STATES = (REF_DIR / "au_states_fixed.geojson"
          if (REF_DIR / "au_states_fixed.geojson").exists()
          else REF_DIR / "au_states.geojson")

# Rough box around the NEM states (QLD, NSW, VIC, SA, TAS). Clipped to state
# polygons in the next step; the box keeps this first pass cheap.
NEM_BBOX = dict(lon_min=129.0, lon_max=154.5, lat_min=-44.0, lat_max=-9.0)

s3 = boto3.client("s3", config=Config(signature_version=UNSIGNED))


# ---------------------------------------------------------------- discovery
def list_prefixes(prefix: str = "") -> list[str]:
    resp = s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix, Delimiter="/")
    return [p["Prefix"] for p in resp.get("CommonPrefixes", [])]


def list_keys(prefix: str) -> list[dict]:
    objs, token = [], None
    while True:
        kw = dict(Bucket=BUCKET, Prefix=prefix)
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        objs += resp.get("Contents", [])
        if not resp.get("IsTruncated"):
            return objs
        token = resp["NextContinuationToken"]


def find_cloud_mask(t: datetime) -> dict:
    """Locate the cloud-mask (CMSK) file for timestamp t without hard-coding
    the product folder name: look for folders mentioning clouds, then the
    YYYY/MM/DD/HHMM layout used across NOAA's Himawari buckets."""
    top = list_prefixes()
    candidates = [p for p in top if "cloud" in p.lower()] or top
    for product in candidates:
        prefix = f"{product}{t:%Y/%m/%d/%H%M}/"
        hits = [o for o in list_keys(prefix) if "CMSK" in o["Key"]]
        if hits:
            return hits[0]
    # Nothing found: show what exists for that day to help pick a time.
    print(f"No CMSK file at {t:%Y-%m-%d %H:%M} UTC. Product folders:")
    for p in top:
        print("  ", p)
    for product in candidates:
        times = list_prefixes(f"{product}{t:%Y/%m/%d}/")
        if times:
            print(f"Times available under {product} for that day:",
                  ", ".join(x.rstrip('/').split('/')[-1] for x in times[:20]), "...")
    sys.exit(1)


# ---------------------------------------------------------------- download
def download(obj: dict) -> Path:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    local = RAW_DIR / Path(obj["Key"]).name
    if not local.exists():
        print(f"Downloading s3://{BUCKET}/{obj['Key']} ({obj['Size']/1e6:.1f} MB)")
        s3.download_file(BUCKET, obj["Key"], str(local))
    meta = {
        "bucket": BUCKET,
        "key": obj["Key"],
        "size_bytes": obj["Size"],
        "etag": obj["ETag"].strip('"'),
        "last_modified": obj["LastModified"].isoformat(),
        "downloaded_at": datetime.now(timezone.utc).isoformat(),
    }
    local.with_suffix(".meta.json").write_text(json.dumps(meta, indent=2))
    return local


# ---------------------------------------------------------------- inspect
def inspect_raw(path: Path) -> None:
    import xarray as xr
    with xr.open_dataset(path) as ds:
        print("\n=== Raw file contents (xarray) ===")
        print(ds)


def load_with_geolocation(path: Path):
    """NOAA's L2 files carry no lat/lon; satpy's ahi_l2_nc reader applies the
    standard Himawari full-disk projection to get them."""
    from satpy import Scene
    scn = Scene(reader="ahi_l2_nc", filenames=[str(path)])
    names = scn.available_dataset_names()
    print("\n=== Datasets satpy can load ===\n", names)
    name = next((n for n in names if "mask" in n.lower()), names[0])
    scn.load([name])
    da = scn[name]
    lons, lats = da.attrs["area"].get_lonlats()
    return name, da.values, lons, lats


# ---------------------------------------------------------------- grid + plot
def crop_to_nem(values, lons, lats):
    b = NEM_BBOX
    inside = (np.isfinite(lons) & np.isfinite(lats)
              & (lons >= b["lon_min"]) & (lons <= b["lon_max"])
              & (lats >= b["lat_min"]) & (lats <= b["lat_max"]))
    rows = np.where(inside.any(axis=1))[0]
    cols = np.where(inside.any(axis=0))[0]
    r0, r1, c0, c1 = rows.min(), rows.max() + 1, cols.min(), cols.max() + 1
    return (r0, c0), values[r0:r1, c0:c1], lons[r0:r1, c0:c1], lats[r0:r1, c0:c1], inside[r0:r1, c0:c1]


def save_grid(offset, lons, lats, inside, product_file: str) -> None:
    import pandas as pd
    r, c = np.nonzero(inside)
    grid = pd.DataFrame({
        "row": (r + offset[0]).astype("int32"),   # row/col in the full-disk array
        "col": (c + offset[1]).astype("int32"),
        "lat": lats[r, c].astype("float32"),
        "lon": lons[r, c].astype("float32"),
    })
    REF_DIR.mkdir(parents=True, exist_ok=True)
    out = REF_DIR / "himawari9_grid_nem.parquet"
    grid.attrs = {"source_file": product_file}
    grid.to_parquet(out, index=False)
    print(f"\nPixel grid in NEM box: {len(grid):,} pixels -> {out}")


def summarise(name, values, inside) -> None:
    v = values[inside]
    v = v[np.isfinite(v)]
    uniq, counts = np.unique(v, return_counts=True)
    print(f"\n=== {name}: value counts inside NEM box ===")
    for u, n in zip(uniq[:20], counts[:20]):
        print(f"  {u:>8}: {n:,}")


def quicklook(values, lons, lats, name: str, t: datetime) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    s = 3  # plot every 3rd pixel: fast and enough for a visual check
    fig, ax = plt.subplots(figsize=(9, 9))
    ax.pcolormesh(lons[::s, ::s], lats[::s, ::s], values[::s, ::s],
                  shading="auto", cmap="Blues_r")
    if STATES.exists():
        try:
            import geopandas as gpd
            # on_invalid="ignore": drop broken rings instead of failing;
            # make_valid repairs what remains.
            states = gpd.read_file(STATES, on_invalid="ignore")
            states = states[states.geometry.notna()]
            bad = (~states.geometry.is_valid).sum()
            if bad:
                print(f"Warning: {bad} invalid state geometries in {STATES}, repaired for plotting")
                states["geometry"] = states.geometry.make_valid()
            states.boundary.plot(ax=ax, color="orange", linewidth=0.8)
        except Exception as e:  # the plot is a check, not a pipeline step
            print(f"Warning: could not draw state boundaries ({e})")
    b = NEM_BBOX
    ax.set_xlim(b["lon_min"], b["lon_max"]); ax.set_ylim(b["lat_min"], b["lat_max"])
    ax.set_title(f"Himawari-9 {name}, {t:%Y-%m-%d %H:%M} UTC")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"cmsk_quicklook_{t:%Y%m%d_%H%M}.png"
    fig.savefig(out, dpi=120, bbox_inches="tight")
    print(f"Quick-look plot -> {out}")


# ---------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="list bucket product folders")
    ap.add_argument("--time", help="UTC timestamp, e.g. 2026-01-15T03:00 (10-min steps)")
    args = ap.parse_args()

    if args.list:
        for p in list_prefixes():
            print(p)
        return
    if not args.time:
        ap.error("give --time or --list")

    t = datetime.fromisoformat(args.time)
    obj = find_cloud_mask(t)
    path = download(obj)
    inspect_raw(path)
    name, values, lons, lats = load_with_geolocation(path)
    offset, v, lo, la, inside = crop_to_nem(values, lons, lats)
    summarise(name, v, inside)
    save_grid(offset, lo, la, inside, obj["Key"])
    quicklook(v, lo, la, name, t)


if __name__ == "__main__":
    main()
