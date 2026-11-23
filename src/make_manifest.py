"""Write a delivery manifest for the warehouse files, as a data vendor would.

    python src/make_manifest.py

Writes data/warehouse/_manifest.json. For each file: row count, the time range
it covers, its columns and types, size, and a SHA-256 checksum.

The receiving side uses it to reconcile: rows loaded should equal rows listed,
and a file whose checksum differs was altered or truncated in transit. A
manifest written last also signals the delivery is complete — a consumer that
sees it knows every file listed is already in place.
"""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
WAREHOUSE = ROOT / "data" / "warehouse"
TIME_COL = {
    "dispatchprice": "SETTLEMENTDATE",
    "dispatchregionsum": "SETTLEMENTDATE",
    "predispatchprice": "DATETIME",
    "predispatchregionsum": "DATETIME",
}


def sha256(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


def describe(path, time_col):
    meta = pq.ParquetFile(path)
    schema = meta.schema_arrow
    # min and max from one column only, so large files stay cheap to read
    t = pq.read_table(path, columns=[time_col]).column(0)
    import pyarrow.compute as pc
    lo, hi = pc.min_max(t).values()
    return {
        "file": str(path.relative_to(WAREHOUSE)),
        "rows": meta.metadata.num_rows,
        "first_interval": str(lo.as_py()),
        "last_interval": str(hi.as_py()),
        "columns": {f.name: str(f.type) for f in schema},
        "bytes": path.stat().st_size,
        "sha256": sha256(path),
    }


def main():
    tables = {}
    for table, time_col in TIME_COL.items():
        files = sorted((WAREHOUSE / table).glob("*.parquet"))
        entries = [describe(p, time_col) for p in files]
        tables[table] = {
            "time_column": time_col,
            "files": entries,
            "total_rows": sum(e["rows"] for e in entries),
        }
        print(f"{table:22} {len(entries)} files {tables[table]['total_rows']:>12,} rows")

    manifest = {
        "dataset": "nem",
        "created_at": datetime.now(ZoneInfo("Australia/Brisbane")).strftime("%Y-%m-%dT%H:%M:%S"),
        "timezone": "NEM time (AEST, UTC+10, no daylight saving)",
        "tables": tables,
    }
    out = WAREHOUSE / "_manifest.json"
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2))
    tmp.replace(out)                     # atomic: never a half-written manifest
    print(f"\nwritten {out}")


if __name__ == "__main__":
    main()
