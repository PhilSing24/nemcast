"""Load the raw NEMCast solar/cloud files into a local ClickHouse server.

Creates one table per CaféBot data object, with the same name, in the database
`nemcast` (all columns Nullable, as in CaféBot, so the pipeline SQL runs unchanged).

Usage (from the nemcast project root):
  pip install clickhouse-connect pyarrow pandas
  python dashboard/local-copy/load_raw.py                 # all tables
  python dashboard/local-copy/load_raw.py --only nem_ref_himawari_scans

Connection comes from dashboard/.env (or the environment):
  CLICKHOUSE_HOST=localhost  CLICKHOUSE_PORT=8124
  CLICKHOUSE_USER=nemcast    CLICKHOUSE_PASSWORD=...   CLICKHOUSE_DATABASE=nemcast
"""
import argparse, glob, os, sys, time
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parent))
from chconn import connect, database  # noqa: E402

# CaféBot data object -> local file (paths relative to the nemcast project root)
SOURCES = {
    "nem_raw_himawari_cloud":  "data/**/cloud_solarday_20261113_v6.parquet",
    "nem_ref_capacity_grid":   "data/reference/capacity_grid_202609.parquet",
    "nem_ref_himawari_pixels": "data/reference/himawari9_pixels_nem_rowfrac_geom.parquet",
    "nem_ref_himawari_scans":  "data/reference/himawari_scans_20261113.parquet",
    "nem_ref_solar_farms":     "data/reference/solar_farms_duid.csv",
    "nem_raw_solar_output":    "data/processed/solar_output/solar_output_20261113.parquet",
}
BATCH = 2_000_000


def find(pattern):
    hits = sorted(glob.glob(pattern, recursive=True))
    if not hits:
        raise SystemExit(f"File not found: {pattern}  (edit SOURCES in {__file__})")
    return hits[0]


def ch_type(t: pa.DataType) -> str:
    if pa.types.is_boolean(t):
        return "Nullable(UInt8)"
    if pa.types.is_integer(t):
        return "Nullable(Int64)"
    if pa.types.is_floating(t) or pa.types.is_decimal(t):
        return "Nullable(Float64)"
    if pa.types.is_timestamp(t):
        return "Nullable(DateTime64(6, 'UTC'))"
    if pa.types.is_date(t):
        return "Nullable(Date32)"
    return "Nullable(String)"


def normalise(tbl: pa.Table) -> pa.Table:
    """Cast to the types used in the CREATE TABLE (int64, float64, us timestamps, strings)."""
    cols = []
    for f, col in zip(tbl.schema, tbl.columns):
        t = f.type
        if pa.types.is_dictionary(t):
            col, t = col.cast(t.value_type), t.value_type
        if pa.types.is_boolean(t):
            col = col.cast(pa.uint8())
        elif pa.types.is_integer(t):
            col = col.cast(pa.int64())
        elif pa.types.is_floating(t) or pa.types.is_decimal(t):
            col = col.cast(pa.float64())
        elif pa.types.is_timestamp(t):
            col = col.cast(pa.timestamp("us"))
        elif not (pa.types.is_date(t) or pa.types.is_string(t)):
            col = col.cast(pa.string())
        cols.append(col)
    return pa.table(cols, names=tbl.column_names)


def batches(path):
    if path.endswith(".csv"):
        df = pd.read_csv(path)
        yield pa.Table.from_pandas(df, preserve_index=False)
        return
    pf = pq.ParquetFile(path)
    for b in pf.iter_batches(batch_size=BATCH):
        yield pa.Table.from_batches([b])


def load(client, db, name, path):
    t0, n, created = time.time(), 0, False
    for tbl in batches(path):
        tbl = normalise(tbl)
        if not created:
            cols = ", ".join(f"`{f.name}` {ch_type(f.type)}" for f in tbl.schema)
            client.command(f"DROP TABLE IF EXISTS {db}.{name}")
            client.command(f"CREATE TABLE {db}.{name} ({cols}) ENGINE = MergeTree ORDER BY tuple()")
            created = True
        client.insert_arrow(f"{db}.{name}", tbl)
        n += tbl.num_rows
        print(f"  {name}: {n:,} rows", end="\r", flush=True)
    got = client.query(f"SELECT count() FROM {db}.{name}").result_rows[0][0]
    print(f"  {name}: {got:,} rows from {path}  ({time.time() - t0:.0f}s)")


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--only", nargs="*", help="load only these tables")
    o = a.parse_args()
    client, db = connect(), database()
    client.command(f"CREATE DATABASE IF NOT EXISTS {db}")
    for name, pattern in SOURCES.items():
        if o.only and name not in o.only:
            continue
        load(client, db, name, find(pattern))
    print("done")


if __name__ == "__main__":
    main()
