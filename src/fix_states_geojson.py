"""Repair data/reference/au_states.geojson.

Problem: some polygons contain rings with fewer than 4 coordinates (a closed
ring needs at least 4: three corners plus the closing point). shapely refuses
to build those, so geopandas fails or silently drops the whole state.

This script:
  * reads the GeoJSON as plain JSON (no shapely yet), so nothing is lost
  * drops degenerate rings (< 4 points) and reports where they were
  * builds geometries, repairs any remaining invalidity with make_valid
  * checks every feature survives and is valid
  * writes repaired copies next to the original, which is left unchanged:
        data/reference/au_states_fixed.geojson
        data/reference/au_states_fixed.parquet   (GeoParquet)

Run from the project root (~/nemcast):
    python src/fix_states_geojson.py
"""
import json
from pathlib import Path

import geopandas as gpd
from shapely.geometry import shape
from shapely.validation import explain_validity, make_valid

SRC = Path("data/reference/au_states.geojson")
OUT_JSON = SRC.with_name("au_states_fixed.geojson")
OUT_PARQUET = SRC.with_name("au_states_fixed.parquet")


def clean_polygon(rings):
    """rings[0] is the outer ring, the rest are holes."""
    kept = [r for r in rings if len(r) >= 4]
    dropped = len(rings) - len(kept)
    # If the outer ring itself was degenerate, the polygon is gone.
    if not rings or len(rings[0]) < 4:
        return None, dropped
    return kept, dropped


def clean_geometry(geom):
    t, coords = geom["type"], geom["coordinates"]
    dropped = 0
    if t == "Polygon":
        new, dropped = clean_polygon(coords)
        return ({"type": t, "coordinates": new} if new else None), dropped
    if t == "MultiPolygon":
        polys = []
        for p in coords:
            new, d = clean_polygon(p)
            dropped += d
            if new:
                polys.append(new)
        return ({"type": t, "coordinates": polys} if polys else None), dropped
    return geom, 0


def label(props, i):
    for k in ("STE_NAME21", "STE_NAME16", "STATE_NAME", "name", "NAME", "state"):
        if k in props:
            return str(props[k])
    return f"feature {i}"


def main():
    data = json.loads(SRC.read_text())
    feats = data["features"]
    print(f"{SRC}: {len(feats)} features")

    rows, geoms = [], []
    for i, f in enumerate(feats):
        name = label(f.get("properties") or {}, i)
        if not f.get("geometry"):
            print(f"  {name}: no geometry, skipped")
            continue
        g_json, dropped = clean_geometry(f["geometry"])
        if g_json is None:
            print(f"  {name}: ALL rings degenerate, feature lost")
            continue
        g = shape(g_json)
        status = "ok"
        if dropped:
            status = f"dropped {dropped} degenerate ring(s)"
        if not g.is_valid:
            reason = explain_validity(g)
            g = make_valid(g)
            status += f"; repaired ({reason})"
        if status != "ok":
            print(f"  {name}: {status}")
        rows.append(f.get("properties") or {})
        geoms.append(g)

    gdf = gpd.GeoDataFrame(rows, geometry=geoms, crs=data.get("crs", {}).get("properties", {}).get("name") or "EPSG:4326")
    assert gdf.geometry.is_valid.all(), "still invalid geometries"
    print(f"\nKept {len(gdf)}/{len(feats)} features, all valid.")
    print("Area check (degrees², should be non-zero for every state):")
    for i, r in gdf.iterrows():
        print(f"  {label(r.to_dict(), i):<35} {r.geometry.area:10.3f}")

    gdf.to_file(OUT_JSON, driver="GeoJSON")
    gdf.to_parquet(OUT_PARQUET)
    print(f"\nWritten: {OUT_JSON}\n         {OUT_PARQUET}")


if __name__ == "__main__":
    main()
