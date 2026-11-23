"""Show what is inside a cached AEMO zip: its table headers, row counts and the values of a few key columns.

Usage (from ~/nemcast)
  python src/inspect_aemo_file.py data/raw/aemo_cache/mmsdm/PUBLIC_DVD_PDPASA_REGIONSOLUTION_202301010000.zip
"""
import csv
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from nem_dispatch_common import iter_csv_texts

WATCH = ("RUNTYPE", "REGIONID", "LORCONDITION")


def main(path):
    data = Path(path).read_bytes()
    print(f"{path}  ({len(data) / 1e6:.1f} MB)")
    for member, txt in iter_csv_texts(data, Path(path).name):
        print(f"\n== member: {member}")
        header, tag, n = None, None, Counter()
        values = {}
        first, last = {}, {}
        for rec in csv.reader(txt):
            if not rec:
                continue
            if rec[0] == "I":
                header, tag = [c.strip().upper() for c in rec[4:]], (rec[1], rec[2], rec[3])
                print(f"  I row: {rec[1]},{rec[2]},version {rec[3]}  {len(header)} columns:")
                print("    " + ", ".join(header))
                values[tag] = {c: Counter() for c in WATCH if c in header}
            elif rec[0] == "D" and header:
                n[tag] += 1
                row = dict(zip(header, rec[4:]))
                for c in values[tag]:
                    values[tag][c][row[c].strip()] += 1
                if "RUN_DATETIME" in row:
                    first.setdefault(tag, row["RUN_DATETIME"])
                    last[tag] = row["RUN_DATETIME"]
                if n[tag] == 1:
                    print("  first D row: " + ", ".join(f"{k}={v}" for k, v in list(row.items())[:12]))
        for t, k in n.items():
            print(f"\n  {t[0]},{t[1]}: {k:,} D rows   RUN_DATETIME first {first.get(t)}  last {last.get(t)}")
            for c, cnt in values[t].items():
                print(f"    {c}: " + ", ".join(f"{v!r} -> {x:,}" for v, x in cnt.most_common(8)))


if __name__ == "__main__":
    main(sys.argv[1])
