#!/usr/bin/env python3
"""
Fetch one Himawari-9 observation from NOAA's public bucket and sample the
cloud signal over a list of solar farms.

    pip install satpy
    python himawari_fetch.py --list          # what times are available
    python himawari_fetch.py --time 20261111_0300

No AWS account needed: the bucket is public and read anonymously.

Uses boto3 with unsigned requests rather than s3fs. s3fs pulls in aiobotocore,
which pins botocore below the version boto3 needs, so installing it breaks the
S3 delivery job in the same environment.

LAYOUT
------
Bucket: noaa-himawari9, us-east-1, anonymous read.

    AHI-L1b-FLDK/2026/11/11/0300/HS_H09_20261111_0300_B13_FLDK_R20_S0710.DAT.bz2
                 └ year/month/day/HHMM ┘ └ band ┘        └res┘ └segment┘

  AHI-L1b-FLDK      full disk, every 10 minutes, 16 bands, raw radiances
  AHI-L2-FLDK-Clouds  derived cloud products (mask, optical depth, top height)
  AHI-L1b-Japan       Japan region, every 2.5 minutes — not useful here
  AHI-L1b-Target      small roaming box, follows weather events

The full disk is split into ten horizontal segments, S0110 to S1010. Australia
sits in the lower half, so segments 7 to 10 cover it; downloading all ten to
sample a few pixels wastes bandwidth and time.

BANDS
-----
  B03  0.64 um visible, 0.5 km  — clearest cloud signal, daylight only
  B13  10.4 um infrared, 2 km   — cloud top temperature, works at night

B13 is the usual starting point because it behaves the same all day. For solar
specifically, B03 reflectance during daylight is more directly related to how
much light is reaching the panels, so the two are worth comparing.

Consider AHI-L2-FLDK-Clouds before deriving your own: it publishes cloud
optical thickness and a clear-sky mask as NetCDF, already calibrated. For a
solar feature that is closer to what you actually want than raw radiance.
"""

import argparse
import bz2
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BUCKET = "noaa-himawari9"
PRODUCT = "AHI-L1b-FLDK"
BAND = "B13"
RESOLUTION = "R20"                    # R05 for B03, R10, R20 for B13
SEGMENTS = ["S{:02d}10".format(n) for n in range(7, 11)]   # southern segments
CACHE = Path("data/himawari")

# A few solar farms, for sampling. Build the real list from Geoscience
# Australia's Major Power Stations dataset and key it by DUID, so the feature
# joins to AEMO's five-minute output for the same plant.
FARMS = {
    "BROKENH1": (141.3, -31.9),       # Broken Hill, NSW
    "NYNGAN1":  (146.9, -31.6),       # Nyngan, NSW
    "BUNGALA1": (137.5, -32.4),       # Bungala, SA
}

WINDOW = 3                            # pixels either side of the farm


def latest_slot(now=None):
    """Himawari observes every 10 minutes; allow ~20 min for publication."""
    now = now or datetime.now(timezone.utc)
    t = now - timedelta(minutes=20)
    return t.replace(minute=t.minute // 10 * 10, second=0, microsecond=0)


def keys_for(slot):
    base = f"{PRODUCT}/{slot:%Y/%m/%d/%H%M}"
    return [f"{base}/HS_H09_{slot:%Y%m%d_%H%M}_{BAND}_FLDK_{RESOLUTION}_{s}.DAT.bz2"
            for s in SEGMENTS]


def client():
    """Anonymous S3 client.

    UNSIGNED matters here: the environment holds NEMCAST's own AWS keys, and
    signing a request to someone else's public bucket with them fails.
    """
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config

    return boto3.client("s3", region_name="us-east-1",
                        config=Config(signature_version=UNSIGNED))


def exists(s3, key):
    from botocore.exceptions import ClientError
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        return True
    except ClientError:
        return False


def fetch(s3, keys):
    """Download and decompress, skipping anything already cached."""
    out = []
    for key in keys:
        dest = CACHE / Path(key).name.replace(".bz2", "")
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            print(f"  {Path(key).name}")
            # Decompress on the way in: satpy's reader wants plain .DAT, and
            # the compressed segments are ~10 MB each.
            body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
            dest.write_bytes(bz2.decompress(body))
        out.append(str(dest))
    return out


def sample(files):
    """Mean brightness temperature in a window around each farm."""
    from satpy import Scene

    scn = Scene(reader="ahi_hsd", filenames=files)
    scn.load([BAND])
    data = scn[BAND]
    area = data.attrs["area"]
    values = data.values

    rows = []
    for duid, (lon, lat) in FARMS.items():
        col, row = area.get_array_indices_from_lonlat(lon, lat)
        # A single pixel is 2 km at nadir and larger over southern Australia,
        # so average a window covering the farm plus a buffer.
        box = values[row - WINDOW:row + WINDOW + 1,
                     col - WINDOW:col + WINDOW + 1]
        rows.append((duid, float(box.mean())))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--time", metavar="YYYYMMDD_HHMM",
                    help="observation slot; default is the latest published")
    ap.add_argument("--list", action="store_true",
                    help="list the slots available for today and exit")
    args = ap.parse_args()

    s3 = client()

    if args.list:
        today = datetime.now(timezone.utc)
        prefix = f"{PRODUCT}/{today:%Y/%m/%d}/"
        pages = s3.get_paginator("list_objects_v2").paginate(
            Bucket=BUCKET, Prefix=prefix, Delimiter="/")
        slots = [p["Prefix"].rstrip("/").rsplit("/", 1)[-1]
                 for page in pages for p in page.get("CommonPrefixes", [])]
        if not slots:
            print(f"nothing under s3://{BUCKET}/{prefix}")
        for s in slots[-12:]:
            print(s)
        return

    slot = (datetime.strptime(args.time, "%Y%m%d_%H%M").replace(tzinfo=timezone.utc)
            if args.time else latest_slot())
    print(f"slot {slot:%Y-%m-%d %H:%M} UTC  ({BAND}, segments {SEGMENTS[0]}..{SEGMENTS[-1]})")

    keys = keys_for(slot)
    if not exists(s3, keys[0]):
        sys.exit(f"not published yet: {keys[0]}\n"
                 f"try --list to see what exists for today")

    files = fetch(s3, keys)
    for duid, value in sample(files):
        print(f"  {duid:10} {value:8.2f} K")


if __name__ == "__main__":
    main()
