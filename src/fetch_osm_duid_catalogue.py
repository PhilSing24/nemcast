"""OSM Australian Renewable Energy catalogue -> DUID-to-location crosswalk.

The OSM wiki page "Australian Feature Catalogue/Renewable Energy" lists solar
farms with their AEMO DUID and the OSM element that maps them. That gives an
exact DUID -> OSM link, no fuzzy matching needed.

Steps
  1. Download the page's raw wikitext, unchanged -> data/raw/osm/ (+ meta.json)
  2. Parse the solar table: name, state, DUID(s), OSM element (way/relation/node + id)
  3. Fetch coordinates of those OSM elements from Overpass (centre point)
  4. Write data/reference/osm_duid_crosswalk.csv:
       duid, catalogue_name, state, osm_type, osm_id, lat, lon

Licences: OSM wiki text CC BY-SA 2.0; OSM data ODbL. Attribute both.

Run from the project root (~/nemcast):
    python src/fetch_osm_duid_catalogue.py
"""
import hashlib
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests

PAGE = "Australian_Feature_Catalogue/Renewable_Energy"
RAW_URL = f"https://wiki.openstreetmap.org/w/index.php?title={PAGE}&action=raw"
OVERPASS = "https://overpass-api.de/api/interpreter"
RAW = Path("data/raw/osm/au_renewables_catalogue.wiki")
ELEMENTS = Path("data/raw/osm/au_renewables_catalogue_elements.json")
OUT = Path("data/reference/osm_duid_crosswalk.csv")
UA = {"User-Agent": "nemcast/1.0 (data pipeline demo)"}

DUID_RE = re.compile(r"\b[A-Z][A-Z0-9_]{3,11}\b")
OSM_RE = re.compile(r"(way|relation|node)[^0-9]{0,40}?(\d{4,})", re.I)


def download() -> str:
    RAW.parent.mkdir(parents=True, exist_ok=True)
    r = requests.get(RAW_URL, headers=UA, timeout=60)
    r.raise_for_status()
    RAW.write_text(r.text, encoding="utf-8")
    meta = {"url": RAW_URL, "size_bytes": len(r.content),
            "sha256": hashlib.sha256(r.content).hexdigest(),
            "downloaded_at": datetime.now(timezone.utc).isoformat(),
            "licence": "OSM wiki text CC BY-SA 2.0"}
    RAW.with_suffix(".meta.json").write_text(json.dumps(meta, indent=2))
    print(f"Catalogue wikitext: {len(r.text):,} characters -> {RAW}")
    return r.text


def solar_tables(text: str) -> list[str]:
    """Return the wikitext of tables that sit under a heading mentioning solar."""
    tables, heading = [], ""
    for block in re.split(r"(\n=+[^=\n]+=+\s*\n)", text):
        if re.match(r"\n=+[^=\n]+=+\s*\n", block):
            heading = block.strip("=\n ").lower()
            continue
        if "solar" in heading and "rooftop" not in heading:
            tables += re.findall(r"\{\|.*?\n\|\}", block, flags=re.S)
    return tables


def split_cells(row: str) -> list[str]:
    cells = []
    for line in row.strip().split("\n"):
        line = line.strip()
        if line.startswith("|") or line.startswith("!"):
            cells += [c.strip() for c in re.split(r"\|\||!!", line[1:])]
        elif cells:
            cells[-1] += " " + line
    # drop cell attributes like 'style="..." | value'
    return [c.split("|", 1)[1].strip() if re.match(r'^[a-z\-]+=".*?"\s*\|', c) else c for c in cells]


def parse(text: str) -> pd.DataFrame:
    rows = []
    for t in solar_tables(text):
        parts = re.split(r"\n\|-.*", t)
        header = [h.lower() for h in split_cells(next(p for p in parts if "!" in p).split("{|", 1)[-1].split("\n", 1)[-1])]
        idx = {k: next((i for i, h in enumerate(header) if k in h), None)
               for k in ("name", "state", "duid", "osm", "status")}
        for p in parts[1:]:
            c = split_cells(p)
            if len(c) < len(header) - 2 or idx["duid"] is None or idx["osm"] is None:
                continue
            get = lambda k: c[idx[k]] if idx[k] is not None and idx[k] < len(c) else ""
            name = re.sub(r"[\[\]'{}]|\|.*", "", get("name")).strip()
            duids = [d for d in DUID_RE.findall(get("duid")) if not d.isalpha() or len(d) > 4]
            osm = OSM_RE.search(get("osm"))
            if not duids or not osm:
                continue
            for d in duids:
                rows.append({"duid": d, "catalogue_name": name, "state": get("state"),
                             "osm_type": osm.group(1).lower(), "osm_id": int(osm.group(2)),
                             "status": get("status")})
    df = pd.DataFrame(rows).drop_duplicates(["duid", "osm_type", "osm_id"])
    print(f"Solar rows with both a DUID and an OSM element: {len(df)} DUIDs "
          f"({df.osm_id.nunique()} OSM elements)")
    return df


def coordinates(df: pd.DataFrame) -> pd.DataFrame:
    ids = {t: sorted(df[df.osm_type == t].osm_id.unique()) for t in ("node", "way", "relation")}
    q = "[out:json][timeout:120];(" + "".join(
        f"{t}(id:{','.join(map(str, v))});" for t, v in ids.items() if v) + ");out center tags;"
    for attempt in range(3):
        r = requests.post(OVERPASS, data={"data": q}, headers=UA, timeout=180)
        if r.ok and r.text.lstrip().startswith("{"):
            break
        print(f"  Overpass busy (HTTP {r.status_code}), retrying in 20 s...")
        time.sleep(20)
    r.raise_for_status()
    ELEMENTS.write_text(r.text, encoding="utf-8")
    pts = {(e["type"], e["id"]): (e.get("lat", e.get("center", {}).get("lat")),
                                  e.get("lon", e.get("center", {}).get("lon")))
           for e in r.json()["elements"]}
    df["lat"] = [pts.get((t, i), (None, None))[0] for t, i in zip(df.osm_type, df.osm_id)]
    df["lon"] = [pts.get((t, i), (None, None))[1] for t, i in zip(df.osm_type, df.osm_id)]
    missing = df.lat.isna().sum()
    print(f"Coordinates found for {len(df) - missing}/{len(df)} DUIDs"
          + (f" ({missing} OSM elements no longer exist or were not returned)" if missing else ""))
    return df


def main():
    df = coordinates(parse(download()))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUT, index=False)
    print(f"-> {OUT}")
    print(df.head(8).to_string(index=False))


if __name__ == "__main__":
    main()
