"""Rebuild the 3 dashboard tables in local ClickHouse with the same SQL as the CaféBot pipelines.

Each CaféBot pipeline becomes a scratch database (nemcast_p_<pipeline>):
  - every input tile is a view with the tile's name (Cloud, Capacity, ...) on the raw table,
  - every query tile is run in order and stored as a table with the tile's name,
  - the last tile is copied to nemcast.<published table>, like CaféBot's publish tile.
So the SQL files in pipelines/ are pasted from CaféBot unchanged.

Usage (from the nemcast project root, after load_raw.py):
  python dashboard/local-copy/build_tables.py                    # all 3 pipelines
  python dashboard/local-copy/build_tables.py --only farm_cloud
"""
import argparse, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from chconn import connect, database  # noqa: E402

PIPELINES = {
    # CaféBot pipeline "Solar exposure by region"
    "region_exposure": {
        "inputs": {"Cloud": "nem_raw_himawari_cloud", "Capacity": "nem_ref_capacity_grid",
                   "Pixels": "nem_ref_himawari_pixels", "Scans": "nem_ref_himawari_scans"},
        "publish": "nem_feat_region_exposure", "expect": 450,
    },
    # CaféBot pipeline "Solar farm cloud vs output"
    "farm_cloud": {
        "inputs": {"Cloud": "nem_raw_himawari_cloud", "Farms": "nem_ref_solar_farms",
                   "Output": "nem_raw_solar_output", "Pixels": "nem_ref_himawari_pixels",
                   "Scans": "nem_ref_himawari_scans"},
        "publish": "nem_feat_farm_cloud", "expect": 22263,
    },
    # CaféBot pipeline "Solar map grid"
    "map_grid": {
        "inputs": {"Pixels": "nem_ref_himawari_pixels", "Capacity": "nem_ref_capacity_grid",
                   "Cloud": "nem_raw_himawari_cloud", "Scans": "nem_ref_himawari_scans"},
        "publish": "nem_feat_map_grid", "expect": 3239460,
    },
}


def tiles(name):
    files = sorted((HERE / "pipelines" / name).glob("*.sql"))
    out = []
    for f in files:
        sql = f.read_text().strip().rstrip(";")
        if not sql or all(l.strip().startswith("--") for l in sql.splitlines()):
            raise SystemExit(f"{f} is empty: paste the CaféBot SQL of this tile first")
        out.append((f.stem.split("_", 1)[1], sql))  # 01_Farm_Pix.sql -> Farm_Pix
    return out


def build(name, cfg, db):
    scratch = f"{db}_p_{name}"
    admin = connect()
    admin.command(f"DROP DATABASE IF EXISTS {scratch}")
    admin.command(f"CREATE DATABASE {scratch}")
    c = connect(scratch)  # tile names resolve inside the scratch database
    for tile, table in cfg["inputs"].items():
        c.command(f"CREATE VIEW {tile} AS SELECT * FROM {db}.{table}")
    last = None
    for tile, sql in tiles(name):
        t0 = time.time()
        c.command(f"CREATE TABLE {tile} ENGINE = MergeTree ORDER BY tuple() AS {sql}")
        n = c.query(f"SELECT count() FROM {tile}").result_rows[0][0]
        print(f"  {name}.{tile}: {n:,} rows ({time.time() - t0:.0f}s)")
        last = tile
    pub = cfg["publish"]
    admin.command(f"DROP TABLE IF EXISTS {db}.{pub}")
    admin.command(f"CREATE TABLE {db}.{pub} ENGINE = MergeTree ORDER BY tuple() AS SELECT * FROM {scratch}.{last}")
    n = admin.query(f"SELECT count() FROM {db}.{pub}").result_rows[0][0]
    flag = "OK" if n == cfg["expect"] else f"CHECK: CaféBot has {cfg['expect']:,}"
    print(f"-> {db}.{pub}: {n:,} rows  [{flag}]")


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--only", nargs="*", choices=list(PIPELINES))
    o = a.parse_args()
    db = database()
    for name, cfg in PIPELINES.items():
        if o.only and name not in o.only:
            continue
        build(name, cfg, db)


if __name__ == "__main__":
    main()
