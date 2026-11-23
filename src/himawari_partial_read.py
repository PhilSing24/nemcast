"""Source 1, step 2 — can we read ONLY the NEM part of one variable straight
from NOAA's S3 bucket, instead of downloading the 345 MB file?

Measures, for one timestamp:
  * how the variable is stored (chunked? compressed?) — decides what's possible
  * how many bytes actually come over the network for the NEM slice
  * how long it takes
  * that the values match the full file already downloaded by himawari_sample.py

Run from the project root (~/nemcast), after himawari_sample.py:

    python src/himawari_partial_read.py --time 2026-01-15T03:00
"""
import argparse
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import psutil
import s3fs
import xarray as xr

BUCKET = "noaa-himawari9"
PRODUCT = "AHI-L2-FLDK-Clouds"
GRID = Path("data/reference/himawari9_grid_nem.parquet")
RAW_DIR = Path("data/raw/himawari/cmsk")


class CountingFile:
    """Wraps the S3 file object and counts the bytes h5py asks for."""

    def __init__(self, f):
        self.f, self.bytes, self.reads = f, 0, 0

    def read(self, n=-1):
        b = self.f.read(n)
        self.bytes += len(b)
        self.reads += 1
        return b

    def readinto(self, buf):
        data = self.read(len(buf))
        buf[: len(data)] = data
        return len(data)

    def seek(self, *a):
        return self.f.seek(*a)

    def tell(self):
        return self.f.tell()

    def seekable(self):
        return True

    def readable(self):
        return True


def nem_slice():
    g = pd.read_parquet(GRID, columns=["row", "col"])
    return slice(g.row.min(), g.row.max() + 1), slice(g.col.min(), g.col.max() + 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--time", required=True, help="UTC, e.g. 2026-01-15T03:00")
    ap.add_argument("--block-mb", type=float, default=1.0, help="S3 read block size")
    ap.add_argument("--cache", default="readahead",
                    help="fsspec cache type: readahead (default), none, bytes, blockcache")
    args = ap.parse_args()
    t = datetime.fromisoformat(args.time)

    fs = s3fs.S3FileSystem(anon=True)
    keys = [k for k in fs.ls(f"{BUCKET}/{PRODUCT}/{t:%Y/%m/%d/%H%M}/") if "CMSK" in k]
    key = keys[0]
    print("File:", key, f"({fs.size(key)/1e6:.1f} MB on S3)")

    rows, cols = nem_slice()
    print(f"NEM slice: rows {rows.start}-{rows.stop}, cols {cols.start}-{cols.stop}")

    net0 = psutil.net_io_counters().bytes_recv
    t0 = time.perf_counter()
    raw = fs.open(key, "rb", block_size=int(args.block_mb * 2**20), cache_type=args.cache)
    print(f"Cache: {args.cache}, block size {args.block_mb} MB")
    f = CountingFile(raw)
    ds = xr.open_dataset(f, engine="h5netcdf")

    # Pick the cloud probability variable without hard-coding its exact name.
    prob_vars = [v for v in ds.data_vars
                 if "prob" in v.lower() and "ice" not in v.lower() and ds[v].ndim == 2]
    print("Probability variables found:", prob_vars)
    var = prob_vars[0]

    enc = ds[var].encoding
    print(f"\n=== How '{var}' is stored ===")
    for k in ("chunksizes", "contiguous", "zlib", "compression", "complevel", "shuffle", "dtype"):
        if k in enc:
            print(f"  {k}: {enc[k]}")

    t1 = time.perf_counter()
    part = ds[var][rows, cols].values
    t2 = time.perf_counter()
    net1 = psutil.net_io_counters().bytes_recv

    print("\n=== Partial read from S3 ===")
    print(f"  slice shape:              {part.shape}")
    print(f"  bytes requested by h5py:  {f.bytes/1e6:.1f} MB in {f.reads} reads")
    print(f"  network bytes received:   {(net1-net0)/1e6:.1f} MB (whole machine, approx.)")
    print(f"  open + metadata:          {t1-t0:.1f} s")
    print(f"  read slice:               {t2-t1:.1f} s")

    local = RAW_DIR / Path(key).name
    if local.exists():
        with xr.open_dataset(local) as full:
            ref = full[var][rows, cols].values
        same = np.array_equal(part, ref, equal_nan=True)
        print(f"\nMatches local full file: {same}")

    v = part[np.isfinite(part)]
    print(f"\n'{var}' in slice: min {v.min():.3f}, max {v.max():.3f}, mean {v.mean():.3f}, "
          f"NaN share {1 - v.size/part.size:.1%}")


if __name__ == "__main__":
    main()
