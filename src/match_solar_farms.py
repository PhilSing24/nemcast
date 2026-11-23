"""Sources 3 + 4 — find a location for every AEMO solar farm.

Source of truth for WHICH farms exist (DUID, station, region, MW): AEMO
registration list. AEMO has no coordinates, so locations come from:
  * GA  — Geoscience Australia Major Power Stations (official, partial coverage)
  * OSM — OpenStreetMap power=plant, plant:source=solar (community, wider coverage)

Each source is matched to AEMO independently, with the same method:
  1. blocking   : same NEM region, solar only, named sites only
  2. name       : fuzzy similarity of cleaned names (token_set + token_sort,
                  minus a penalty when the names carry different numbers)
  3. capacity   : similarity of MW, as a tie-breaker
  4. sites      : a site may serve several AEMO stations (stages); the first
                  claim can be auto-accepted, later claims go to review
  5. decision   : accepted / review / unmatched, by thresholds
  6. overrides  : human decisions (per source) applied first, never re-asked

Then the two results are combined (--prefer decides which wins when both
have a location) and compared (distance between GA and OSM for the same farm).

Inputs
  data/raw/aemo_registry/*Registration*Exemption*.xlsx
  data/raw/ga/major_power_stations.geojson
  data/raw/osm/solar_plants_au.json
  data/reference/abs_ste_2021.parquet            (to put OSM sites in regions)
  data/reference/osm_duid_crosswalk.csv          (optional: exact DUID -> OSM location, used first)
  data/reference/solar_farm_overrides.csv        (GA decisions: aemo_name,region,ga_id,note)
  data/reference/solar_farm_overrides_osm.csv    (OSM decisions: aemo_name,region,osm_id,note)

Outputs (data/reference/)
  solar_farm_matches_{ga,osm}.csv   every AEMO station vs that source
  solar_farm_review_{ga,osm}.csv    stations needing a human look, top-3 candidates
  solar_farms_duid.parquet/.csv     ALL AEMO solar DUIDs, with lat/lon where found,
                                    location_source (ga / osm / missing), scores,
                                    and ga_osm_distance_km where both found it

Run from the project root (~/nemcast):
    python src/match_solar_farms.py                 # combined, GA preferred
    python src/match_solar_farms.py --prefer osm    # combined, OSM preferred
"""
import argparse
import glob
import json
import math
import re
from pathlib import Path

import geopandas as gpd
import pandas as pd
from rapidfuzz import fuzz

AEMO_GLOB = "data/raw/aemo_registry/*Registration*Exemption*.xlsx"
AEMO_SHEET = "PU and Scheduled Loads"
GA_FILE = Path("data/raw/ga/major_power_stations.geojson")
OSM_FILE = Path("data/raw/osm/solar_plants_au.json")
STATES = Path("data/reference/abs_ste_2021.parquet")
OVERRIDES = {"ga": Path("data/reference/solar_farm_overrides.csv"),
             "osm": Path("data/reference/solar_farm_overrides_osm.csv")}
OVERRIDE_ID = {"ga": "ga_id", "osm": "osm_id"}
OUT = Path("data/reference")
CROSSWALK = Path("data/reference/osm_duid_crosswalk.csv")   # from fetch_osm_duid_catalogue.py

AUTO, REVIEW = 85, 60
W_NAME, W_CAP = 0.8, 0.2
STATE_TO_REGION = {"NSW": "NSW1", "ACT": "NSW1", "VIC": "VIC1", "QLD": "QLD1",
                   "SA": "SA1", "TAS": "TAS1"}
STOPWORDS = {"solar", "farm", "park", "pv", "plant", "power", "station", "project",
             "energy", "hub", "facility", "generator", "generation", "pty", "ltd",
             "the", "and", "of", "sf", "spf", "photovoltaic", "array"}
NUMBERS = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5",
           "one": "1", "two": "2", "three": "3", "four": "4", "five": "5"}


# ---------------------------------------------------------------- helpers
def clean(name: str) -> str:
    s = re.sub(r"[^a-z0-9 ]", " ", str(name).lower())
    words = [NUMBERS.get(w, w) for w in s.split()]
    return " ".join(w for w in words if w not in STOPWORDS)


def name_similarity(a: str, b: str) -> float:
    score = (fuzz.token_set_ratio(a, b) + fuzz.token_sort_ratio(a, b)) / 2
    na, nb = set(re.findall(r"\d+", a)), set(re.findall(r"\d+", b))
    if na and nb and na != nb:
        score -= 40
    return max(score, 0.0)


def cap_similarity(a, b) -> float:
    if pd.isna(a) or pd.isna(b) or max(a, b) == 0:
        return 50.0
    return 100.0 * (1 - abs(a - b) / max(a, b))


def parse_mw(v) -> float:
    """OSM capacity tags: '120 MW', '120MWp', '5000 kW', '1.2 GW', 'yes'..."""
    m = re.match(r"\s*([\d.,]+)\s*([kMG]?)W", str(v), re.I)
    if not m:
        return float("nan")
    x = float(m.group(1).replace(",", ""))
    return x * {"k": 1e-3, "": 1e-6, "m": 1.0, "g": 1e3}[m.group(2).lower()]


def km(lat1, lon1, lat2, lon2) -> float:
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


# ---------------------------------------------------------------- load
def load_aemo():
    f = glob.glob(AEMO_GLOB)[0]
    a = pd.read_excel(f, sheet_name=AEMO_SHEET)
    a.columns = [c.strip() for c in a.columns]
    fuel = a["Fuel Source - Primary"].fillna("").str.contains("solar", case=False)
    gen = ~a["Dispatch Type"].fillna("").str.contains("load", case=False)
    units = a[fuel & gen & a["DUID"].notna()].copy()
    units["reg_mw"] = pd.to_numeric(units["Reg Cap generation (MW)"], errors="coerce")
    stations = (units.groupby(["Station Name", "Region"], as_index=False)
                .agg(duids=("DUID", lambda x: ";".join(sorted(set(x)))), aemo_mw=("reg_mw", "sum"))
                .rename(columns={"Station Name": "aemo_name", "Region": "region"}))
    stations["aemo_clean"] = stations.aemo_name.map(clean)
    print(f"AEMO (source of truth): {len(units)} solar DUIDs in {len(stations)} stations, "
          f"{stations.aemo_mw.sum():,.0f} MW")
    return stations, units


def load_ga() -> pd.DataFrame:
    g = gpd.read_file(GA_FILE)
    s = g[g.primary_fuel_type.fillna("").str.contains("solar", case=False)].copy()
    s["region"] = s.state.map(STATE_TO_REGION)
    s = s[s.region.notna()]
    print(f"GA : {len(s)} solar sites in NEM states")
    return pd.DataFrame({"site_id": s.objectid.astype(str), "site_name": s.feature_name,
                         "region": s.region, "site_mw": pd.to_numeric(s.generation_capacity_mw, errors="coerce"),
                         "lat": s.latitude, "lon": s.longitude})


def load_osm() -> pd.DataFrame:
    els = json.loads(OSM_FILE.read_text())["elements"]
    rows = []
    for e in els:
        t = e.get("tags", {})
        lat = e.get("lat", e.get("center", {}).get("lat"))
        lon = e.get("lon", e.get("center", {}).get("lon"))
        rows.append({"site_id": f"{e['type']}/{e['id']}", "site_name": t.get("name"),
                     "site_mw": parse_mw(t.get("plant:output:electricity")), "lat": lat, "lon": lon})
    o = pd.DataFrame(rows)
    named = o[o.site_name.notna() & o.lat.notna()]
    states = gpd.read_parquet(STATES)[["nem_region", "geometry"]]
    pts = gpd.GeoDataFrame(named, geometry=gpd.points_from_xy(named.lon, named.lat), crs="EPSG:4326").to_crs(states.crs)
    j = gpd.sjoin(pts, states, predicate="within", how="left")
    j = j[j.nem_region.notna()].drop_duplicates("site_id").rename(columns={"nem_region": "region"})
    print(f"OSM: {len(o)} solar plants in Australia, {len(named)} named, {len(j)} named in NEM states")
    return pd.DataFrame(j[["site_id", "site_name", "region", "site_mw", "lat", "lon"]])


# ---------------------------------------------------------------- match one source
def match(src: str, aemo: pd.DataFrame, sites: pd.DataFrame) -> pd.DataFrame:
    sites = sites.copy()
    sites["site_clean"] = sites.site_name.map(clean)

    # Human decisions first.
    fixed = pd.DataFrame()
    ov = OVERRIDES[src]
    if ov.exists():
        o = pd.read_csv(ov, dtype=str)
        idcol = OVERRIDE_ID[src]
        o = o.rename(columns={idcol: "site_id"})[["aemo_name", "region", "site_id"]]
        o = o.merge(aemo, on=["aemo_name", "region"]).merge(sites.drop(columns="region"), on="site_id", how="left")
        o["score"], o["decision"], o["method"] = 100.0, "accepted", "human review"
        o.loc[o.site_id.isna() | (o.site_id == ""), ["decision", "method"]] = ["unmatched", "human review: no site"]
        fixed = o
        print(f"  [{src}] applied {len(o)} human decisions from {ov}")

    done = set(zip(fixed.aemo_name, fixed.region)) if len(fixed) else set()
    todo = aemo[[k not in done for k in zip(aemo.aemo_name, aemo.region)]]
    pairs = todo.merge(sites, on="region")
    pairs["name_score"] = [name_similarity(a, b) for a, b in zip(pairs.aemo_clean, pairs.site_clean)]
    pairs["cap_score"] = [cap_similarity(a, b) for a, b in zip(pairs.aemo_mw, pairs.site_mw)]
    pairs["score"] = (W_NAME * pairs.name_score + W_CAP * pairs.cap_score).round(1)

    used = set(fixed.loc[fixed.decision == "accepted", "site_id"]) if len(fixed) else set()
    rows = []
    for r in pairs.sort_values("score", ascending=False).itertuples():
        key = (r.aemo_name, r.region)
        if key in done or r.score < REVIEW:
            continue
        if r.site_id in used:
            d, m = "review", "auto: shared site? (site already matched)"
        elif r.score >= AUTO:
            d, m = "accepted", "auto: name+capacity"
        else:
            d, m = "review", "auto: below auto threshold"
        rows.append(r._asdict() | {"decision": d, "method": m})
        done.add(key)
        if d == "accepted":
            used.add(r.site_id)

    res = pd.concat([fixed, pd.DataFrame(rows).drop(columns="Index", errors="ignore")], ignore_index=True)
    left = aemo[[k not in done for k in zip(aemo.aemo_name, aemo.region)]].assign(
        decision="unmatched", method="no candidate above threshold")
    res = pd.concat([res, left], ignore_index=True)

    cols = ["region", "aemo_name", "duids", "aemo_mw", "site_id", "site_name", "site_mw",
            "lat", "lon", "name_score", "cap_score", "score", "decision", "method"]
    res = res.reindex(columns=cols).sort_values(["decision", "region", "aemo_name"])
    res.to_csv(OUT / f"solar_farm_matches_{src}.csv", index=False)

    need = res[res.decision.isin(["review", "unmatched"])][["aemo_name", "region"]]
    top3 = (pairs.merge(need, on=["aemo_name", "region"]).sort_values("score", ascending=False)
            .groupby(["aemo_name", "region"]).head(3))
    top3[["region", "aemo_name", "aemo_mw", "site_id", "site_name", "site_mw", "score"]].to_csv(
        OUT / f"solar_farm_review_{src}.csv", index=False)

    s = res.groupby("decision").aemo_mw.agg(["size", "sum"])
    acc_share = s.loc["accepted", "sum"] / res.aemo_mw.sum() if "accepted" in s.index else 0
    print(f"  [{src}] accepted {s.loc['accepted','size'] if 'accepted' in s.index else 0} stations "
          f"({acc_share:.1%} of MW), review {s.loc['review','size'] if 'review' in s.index else 0}, "
          f"unmatched {s.loc['unmatched','size'] if 'unmatched' in s.index else 0}")
    return res


# ---------------------------------------------------------------- combine
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefer", choices=["ga", "osm"], default="ga",
                    help="which location wins when both sources found the farm")
    prefer = ap.parse_args().prefer
    other = "osm" if prefer == "ga" else "ga"

    aemo, units = load_aemo()
    res = {"ga": match("ga", aemo, load_ga()), "osm": match("osm", aemo, load_osm())}

    key = ["aemo_name", "region"]
    acc = {s: r[r.decision == "accepted"][key + ["site_id", "site_name", "lat", "lon", "score", "method"]]
              .add_prefix(f"{s}_").rename(columns={f"{s}_aemo_name": "aemo_name", f"{s}_region": "region"})
           for s, r in res.items()}
    st = aemo[key + ["duids", "aemo_mw"]].merge(acc["ga"], on=key, how="left").merge(acc["osm"], on=key, how="left")

    # Exact DUID -> OSM link from the OSM renewable energy catalogue, if fetched.
    st["duid_lat"] = st["duid_lon"] = st["duid_osm"] = None
    if CROSSWALK.exists():
        cw = pd.read_csv(CROSSWALK).dropna(subset=["lat", "lon"])
        cw_by_duid = {d: r for d, r in zip(cw.duid, cw.itertuples())}
        for i, duids in st.duids.items():
            hit = next((cw_by_duid[d] for d in duids.split(";") if d in cw_by_duid), None)
            if hit is not None:
                st.at[i, "duid_lat"], st.at[i, "duid_lon"] = hit.lat, hit.lon
                st.at[i, "duid_osm"] = f"{hit.osm_type}/{hit.osm_id}"
        print(f"\nDUID crosswalk: exact location for {st.duid_lat.notna().sum()} of {len(st)} stations")

    def pick(row):
        if pd.notna(row["duid_lat"]):
            return pd.Series({"location_source": "osm_duid", "lat": row["duid_lat"], "lon": row["duid_lon"],
                              "site_name": row["duid_osm"], "match_score": 100.0,
                              "match_method": "exact: DUID in OSM renewable energy catalogue"})
        for s in (prefer, other):
            if pd.notna(row[f"{s}_lat"]):
                return pd.Series({"location_source": s, "lat": row[f"{s}_lat"], "lon": row[f"{s}_lon"],
                                  "site_name": row[f"{s}_site_name"], "match_score": row[f"{s}_score"],
                                  "match_method": row[f"{s}_method"]})
        return pd.Series({"location_source": "missing", "lat": None, "lon": None,
                          "site_name": None, "match_score": None, "match_method": None})
    st = pd.concat([st, st.apply(pick, axis=1)], axis=1)
    both = st.ga_lat.notna() & st.osm_lat.notna()
    st["ga_osm_distance_km"] = None
    st.loc[both, "ga_osm_distance_km"] = [round(km(a, b, c, d), 2) for a, b, c, d in
                                          st.loc[both, ["ga_lat", "ga_lon", "osm_lat", "osm_lon"]].values]

    farm = (units.rename(columns={"Station Name": "aemo_name", "Region": "region", "DUID": "duid"})
            [["duid", "aemo_name", "region", "reg_mw"]]
            .merge(st[key + ["location_source", "lat", "lon", "site_name", "match_score",
                             "match_method", "ga_osm_distance_km"]], on=key, how="left")
            .rename(columns={"aemo_name": "station_name"}))
    farm.to_parquet(OUT / "solar_farms_duid.parquet", index=False)
    farm.to_csv(OUT / "solar_farms_duid.csv", index=False)

    # ---------------- summary
    tot = st.aemo_mw.sum()
    ga_ok, osm_ok = st.ga_lat.notna(), st.osm_lat.notna()
    print("\n=== Coverage of AEMO solar MW ===")
    for label, mask in [("GA alone", ga_ok), ("OSM alone", osm_ok), ("GA or OSM", ga_ok | osm_ok),
                        ("both (overlap)", ga_ok & osm_ok)]:
        print(f"  {label:<16} {mask.sum():>4} stations  {st.aemo_mw[mask].sum():>8,.0f} MW  "
              f"{st.aemo_mw[mask].sum()/tot:6.1%}")
    print(f"  {'missing':<16} {(~(ga_ok | osm_ok)).sum():>4} stations  "
          f"{st.aemo_mw[~(ga_ok | osm_ok)].sum():>8,.0f} MW")

    if both.any():
        d = st.loc[both, "ga_osm_distance_km"].astype(float)
        print(f"\n=== GA vs OSM location, same farm ({both.sum()} farms) ===")
        print(f"  median {d.median():.2f} km, 90th percentile {d.quantile(.9):.2f} km, max {d.max():.2f} km")
        far = st.loc[both & (st.ga_osm_distance_km.astype(float) > 5), key + ["ga_site_name", "osm_site_name", "ga_osm_distance_km"]]
        if len(far):
            print("  more than 5 km apart (check these):")
            print(far.sort_values("ga_osm_distance_km", ascending=False).to_string(index=False))

    # Fuzzy matching checked against the exact DUID links: same place within 3 km?
    ref = st.duid_lat.notna()
    for s in ("ga", "osm"):
        chk = ref & st[f"{s}_lat"].notna()
        if chk.any():
            d = [km(a, b, c, e) for a, b, c, e in
                 st.loc[chk, ["duid_lat", "duid_lon", f"{s}_lat", f"{s}_lon"]].astype(float).values]
            ok = sum(x <= 3 for x in d)
            print(f"\nFuzzy {s.upper()} matches vs exact DUID links: {ok}/{len(d)} within 3 km "
                  f"(precision {ok/len(d):.0%})")
            bad = st.loc[chk].assign(dist_km=[round(x, 1) for x in d]).query("dist_km > 3")
            if len(bad):
                print(bad[key + [f"{s}_site_name", "dist_km"]].to_string(index=False))
    cov = ref | ga_ok | osm_ok
    print(f"\nWith the DUID crosswalk: {cov.sum()} stations, "
          f"{st.aemo_mw[cov].sum()/tot:.1%} of MW located")

    print(f"\nLocation source used (prefer {prefer}):")
    print(st.groupby("location_source").aemo_mw.agg(["size", "sum"]).round(0).to_string())
    miss = st[st.location_source == "missing"].nlargest(10, "aemo_mw")[key + ["aemo_mw"]]
    if len(miss):
        print("\nLargest farms still without a location:")
        print(miss.to_string(index=False))
    print(f"\nFarm table: {len(farm)} DUIDs (all AEMO solar) -> {OUT}/solar_farms_duid.parquet")


if __name__ == "__main__":
    main()
