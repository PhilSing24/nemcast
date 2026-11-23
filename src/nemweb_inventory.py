#!/usr/bin/env python3
"""
What does AEMO actually publish, and what is inside each report?

    python src/nemweb_inventory.py                  # everything, ~100 reports
    python src/nemweb_inventory.py --only Dispatch  # just the matching folders

Writes two files:

    data/nemweb_tables.csv    one row per table   — report, package, version
    data/nemweb_columns.csv   one row per column  — name and position

Separate because they are separate grains, and because a column-level file
leaves room to join AEMO's own column descriptions in later. The thing that
makes the data model searchable is one row per column, not a delimited list.

WHY THIS EXISTS
---------------
The MMS Data Model documents every table AEMO specifies — including settlement
and billing tables a non-participant never receives. NEMWEB publishes files,
organised by report rather than by table, and some of those reports appear in
no data model at all. Neither source tells you which report to fetch to get a
given table.

The files themselves do. Every AEMO CSV declares its own schema.

THE C / I / D FORMAT
--------------------
Each line starts with a record type:

    C,NEMP.WORLD,DISPATCHIS,AEMO,...          comment: file header and footer
    I,DISPATCH,PRICE,3,SETTLEMENTDATE,RUNNO,REGIONID,...   schema
    D,DISPATCH,PRICE,3,"2026/11/13 04:05:00",1,NSW1,...    a row

An I row gives the package, the table, the schema version, and the column
names in order. Everything after it, until the next I row, is data for that
table. So reading only the I rows of one file from each report produces a
complete inventory of what is published and what is in it — without parsing
a single value.

The version number is worth keeping. It changes when AEMO alters a table, and
a bump in a feed you depend on is exactly the sort of thing that breaks a
parser quietly.
"""

import argparse
import csv
import io
import re
import sys
import zipfile
from pathlib import Path

import requests

BASE = "https://nemweb.com.au/Reports/Current/"
TABLES_OUT = Path("data/nemweb_tables.csv")
COLUMNS_OUT = Path("data/nemweb_columns.csv")
# Short, because one slow directory listing should not stall a walk of a
# hundred folders. A failed listing is reported and skipped.
TIMEOUT = 20

# Some reports are large — the bid tables run to hundreds of megabytes. The
# I rows are spread through the file, one before each table's data, so a cap
# truncates the inventory itself: the tables declared after the cap simply
# go missing. Generous, therefore, because requests.get already holds the
# whole file in memory by this point and the cap only saves parse time —
# which is a scan for a two-byte prefix, a second or two for 500 MB. Still
# a cap rather than none, so one pathological file cannot hang the run.
MAX_MB = 500

UA = {"User-Agent": "nemcast-inventory/1.0"}

# An IIS listing gives no clue whether an entry is a file or a directory, so
# the extension has to decide. An allowlist rather than "contains a dot",
# because AEMO's run folders are named RSR_20261101.R009 — dotted, and
# directories. Anything not on this list is treated as a folder and listed;
# the cost of guessing wrong that way is one wasted request, where guessing
# the other way invents a phantom report that reads as retired.
FILE_EXT = (".zip", ".csv", ".pdf", ".doc", ".docx", ".xls", ".xlsx",
            ".txt", ".htm", ".html", ".dat", ".gz", ".xml", ".json")

# Only zip and csv carry C/I/D data. The rest are publications — summer
# outlook PDFs, bulletin spreadsheets — and have no schema to read.
DATA_EXT = (".zip", ".csv")


def is_file(name):
    return name.lower().endswith(FILE_EXT)


def is_data(name):
    return name.lower().endswith(DATA_EXT)


# ------------------------------------------------------------------ listing

def listing(url):
    """Entry names from a NEMWEB directory page.

    The pages are IIS directory listings — plain HTML with one anchor per
    entry — so a regex over the hrefs is enough and avoids a parser
    dependency.

    The hrefs are absolute paths, and the page also carries a link back to
    the parent. Keeping only those below the current path drops it; without
    that filter the parent turns up as a phantom report called "Reports".
    """
    path = url.split("nemweb.com.au", 1)[-1].lower()
    html = requests.get(url, headers=UA, timeout=TIMEOUT).text

    out = []
    for href in re.findall(r'href="([^"?]+)"', html, flags=re.I):
        if not href.lower().startswith(path):
            continue
        name = href.rstrip("/").rsplit("/", 1)[-1]
        if name and not name.startswith("["):
            out.append(name)
    return out


# How many children to look at when diagnosing a folder with --probe.
TRY_PARTITIONS = 3


def is_dir(url):
    """Is this a directory? Decided by HTTP, not by the name.

    AEMO suffixes run files with a version — RSR_20261101.R009,
    NEMITWEB1_MKTNOTICE_20261113.R146304 — and no extension allowlist can
    tell those from a folder. Guessing from the name produced 1,341 phantom
    directories that each listed empty and were reported as retired feeds.

    Asked with a trailing slash, the server is unambiguous: a directory
    returns 200 text/html, a file returns 404 because that path never was a
    directory. Without the slash both return 200 and the distinction is lost,
    which is why the slash is required here.

    One request settles a whole sibling set, because AEMO names children
    uniformly within a folder — so this costs one request per report, not
    one per entry.
    """
    try:
        r = requests.get(url, headers=UA, timeout=TIMEOUT, stream=True)
    except requests.RequestException:
        return False
    r.close()
    return (r.status_code == 200
            and r.headers.get("Content-Type", "").lower().startswith("text/html"))


def _data_files(url, label):
    """Data files directly under url, or None if the listing failed."""
    try:
        return [n for n in listing(url) if is_data(n)]
    except requests.RequestException as exc:
        print(f"\n  ! {label}: {exc}", file=sys.stderr)
        return None


def reports_under(base, only=None):
    """Report folders as (report, path, files).

    `report` is the label for the inventory, `path` is where the files
    actually live under base — the two differ for a partitioned report —
    and `files` are the data files found there.

    An entry whose extension is recognised needs no request. Everything else
    is ambiguous, and one is_dir() call per report resolves the whole set:

      ROOFTOP_PV/{ACTUAL,FORECAST}        directories — genuinely separate
                                          datasets, recorded one report each
      Market_Notice/NEMITWEB1_*.R146304   files with a version suffix —
                                          one report, newest file sampled
    """
    out = []
    for name in listing(base):
        if is_file(name):
            continue
        # Filter during the walk, not after it. Filtering the result still
        # crawls every folder, which is most of the time spent.
        if only and only.lower() not in name.lower():
            continue

        url = f"{base}{name}/"
        print(f"\r  listing {name[:44]:44}", end="", flush=True)
        try:
            inner = listing(url)
        except requests.RequestException as exc:
            print(f"\n  ! {name}: {exc}", file=sys.stderr)
            continue

        data = [n for n in inner if is_data(n)]
        unknown = [n for n in inner if not is_file(n)]

        # Recognisable data files here, or nothing at all below: done.
        if data or not unknown:
            out.append((name, name, data))
            continue

        # Newest by name. Within a folder AEMO's names share a prefix and a
        # date, so this is the latest run; the run number is only compared
        # lexicographically, which is good enough to pick a sample.
        if not is_dir(f"{url}{sorted(unknown)[-1]}/"):
            # Version-suffixed files. The schema does not change between
            # runs of one report, so the newest is a sufficient sample and
            # there is nothing to gain from listing the other 1,101.
            out.append((name, name, [sorted(unknown)[-1]]))
            continue

        for sub in sorted(unknown):
            sub_files = _data_files(f"{url}{sub}/", f"{name}/{sub}")
            if sub_files is None:
                continue
            out.append((f"{name}/{sub}", f"{name}/{sub}", sub_files))
    return out


def probe_url(url):
    """Status, type and size of a URL, without downloading the body.

    A streamed GET rather than HEAD: IIS answers HEAD inconsistently for
    directories, and closing the response before reading costs the same as
    a HEAD would. What matters is the pair of facts — 200 with text/html is
    a directory listing, 200 with anything else is a file, 404 means the
    path was never a directory in the first place.
    """
    try:
        r = requests.get(url, headers=UA, timeout=TIMEOUT, stream=True)
    except requests.RequestException as exc:
        return f"  !!  {url}: {exc}"
    r.close()
    ctype = r.headers.get("Content-Type", "?").split(";")[0]
    size = r.headers.get("Content-Length", "?")
    tail = url[len(BASE):] if url.startswith(BASE) else url
    return f"{r.status_code}  {ctype:26} {size:>12}  {tail}"


def probe(report):
    """What is actually inside one report folder, and one level below it.

    The walk makes two judgments per entry — file or directory, dataset or
    run partition — from a name alone. When a report comes back with no data
    file, that is either a retired feed or a misjudgment, and the listing is
    the only thing that tells them apart. Hence a flag rather than a
    throwaway one-liner: this question recurs every time the inventory is
    rerun against a tree AEMO has reorganised.
    """
    url = f"{BASE}{report}/"
    inner = listing(url)
    data = [n for n in inner if is_data(n)]
    other = [n for n in inner if is_file(n) and not is_data(n)]
    subdirs = [n for n in inner if not is_file(n)]

    print(f"{url}\n  {len(inner)} entries: {len(data)} data, "
          f"{len(other)} other files, {len(subdirs)} folders\n")
    for label, names in (("data", data), ("other", other), ("dir", subdirs)):
        for n in sorted(names)[-6:]:
            print(f"  {label:6} {n}")

    # The newest few, because that is exactly what the walk looks at.
    for sub in sorted(subdirs, reverse=True)[:TRY_PARTITIONS]:
        try:
            sub_inner = listing(f"{url}{sub}/")
        except requests.RequestException as exc:
            print(f"\n  ! {sub}: {exc}")
            continue
        n_data = sum(1 for n in sub_inner if is_data(n))
        print(f"\n  {sub}/  {len(sub_inner)} entries, {n_data} data")
        for n in sorted(sub_inner)[-6:]:
            print(f"      {n}")

    if subdirs:
        # An empty listing is ambiguous: a directory with nothing in it and
        # a 404 page for something that was never a directory both yield no
        # hrefs. Only the response distinguishes them, so ask for it.
        print("\n  as requested two ways (file, then folder):")
        for sub in sorted(subdirs, reverse=True)[:TRY_PARTITIONS]:
            for suffix in ("", "/"):
                print(f"    {probe_url(f'{url}{sub}{suffix}')}")


# ------------------------------------------------------------------ reading

def csvs_in(content, name):
    """Yield (filename, bytes) for every member, unwrapping nested zips.

    Reports/Current usually holds a zip containing one CSV, but the daily
    bundles in Reports/Archive are zips of zips, so this recurses.

    Dispatch is by magic bytes rather than extension, because the files that
    carry a version suffix instead of an extension carry no hint of what
    they are. Anything that is not a zip is handed to schemas(), which finds
    no I rows in a file that holds none — a market notice in plain text
    costs one pass over a couple of kilobytes and reports zero tables,
    which is the right answer.
    """
    if content[:2] == b"PK":
        try:
            zf = zipfile.ZipFile(io.BytesIO(content))
        except zipfile.BadZipFile:
            return
        for info in zf.infolist():
            yield from csvs_in(zf.read(info), info.filename)
        return
    yield name, content


def schemas(content, name):
    """Every I row in a file, as (package, table, version, columns).

    Decoded line by line rather than all at once: a few of these files are
    large, and only a handful of lines are of any interest.
    """
    found, truncated, seen = [], False, 0
    for raw in io.BytesIO(content):
        # Actual bytes consumed. The old estimate assumed 200 bytes a line,
        # and a bid row is several times that, so the cap fired at a fraction
        # of its nominal size and dropped the tables declared after it.
        seen += len(raw)
        if seen > MAX_MB * 1_000_000:
            truncated = True
            break
        if not raw.startswith(b"I,"):
            continue
        parts = next(csv.reader([raw.decode("utf-8", "replace")]))
        if len(parts) >= 5:
            found.append((parts[1], parts[2], parts[3], parts[4:]))
    return found, truncated


# --------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="only report folders containing this text")
    ap.add_argument("--probe", metavar="REPORT",
                    help="show what is inside one report folder and exit")
    args = ap.parse_args()

    if args.probe:
        probe(args.probe.strip("/"))
        return

    print("walking the directory tree...")
    reports = reports_under(BASE, only=args.only)
    print("\r" + " " * 60)
    print(f"{len(reports)} report folders\n")

    rows, empty, no_schema = [], [], []
    for report, path, files in reports:
        if not files:
            # No data file at all. That is how a retired report presents
            # itself: the directory survives because participants' paths
            # point at it, but nothing is published and retention swept the
            # last file away. A folder holding only PDFs lands here too —
            # a publication rather than a feed, with no schema to read.
            empty.append(report)
            print(f"  {report:34} (no data file)")
            continue
        name = sorted(files)[-1]

        try:
            content = requests.get(f"{BASE}{path}/{name}",
                                   headers=UA, timeout=TIMEOUT).content
        except requests.RequestException as exc:
            print(f"  ! {report}: {exc}", file=sys.stderr)
            continue

        tables, truncated = [], False
        for csv_name, data in csvs_in(content, name):
            found, cut = schemas(data, csv_name)
            tables += found
            truncated = truncated or cut

        seen = set()
        for package, table, version, columns in tables:
            # The older report format carries a single code where the modern
            # one has package and table, leaving the table field empty —
            # DREGION rather than DISPATCH.REGIONSUM. Those reports are
            # duplicates of a modern equivalent, kept because participants
            # still read them. Recorded and flagged rather than dropped: the
            # inventory should say what AEMO publishes, and "this is the
            # legacy twin of that" is the useful part.
            legacy = not table or "LEGACY" in name.upper()
            if not table:
                table = package

            if (package, table) in seen:        # one I row per table per file
                continue
            seen.add((package, table))
            rows.append({
                "report": report,
                "package": package,
                "table": table,
                "version": version,
                "n_columns": len(columns),
                "legacy": legacy,
                # Where the schema was actually read from. For a partitioned
                # report that is not the report folder, so keeping it means
                # any claim in this inventory can be checked against a URL.
                "sample_path": path,
                "sample_file": name,
                "truncated": truncated,
                "_columns": columns,
            })

        if not seen:
            # Publishes, but not in C/I/D — plain-text market notices, gas
            # bulletin-board formats, HTML summaries. These contribute no
            # rows to either CSV, so without this they would be missing from
            # the output with nothing to say why.
            no_schema.append(report)

        flag = "  (file truncated)" if truncated else ""
        print(f"  {report:34} {len(seen)} tables{flag}")

    # Two files rather than one, because they are two grains. Packing the
    # columns into a delimited string made the single file unsearchable and
    # left nowhere to put a description per column later.
    TABLES_OUT.parent.mkdir(parents=True, exist_ok=True)

    table_fields = ["report", "package", "table", "version", "n_columns",
                    "legacy", "sample_path", "sample_file", "truncated"]
    with TABLES_OUT.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=table_fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    n_cols = 0
    with COLUMNS_OUT.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["report", "package", "table", "position", "column", "legacy"])
        for r in rows:
            for i, col in enumerate(r["_columns"], start=1):
                w.writerow([r["report"], r["package"], r["table"], i, col,
                            r["legacy"]])
                n_cols += 1

    live = len(reports) - len(empty)
    print(f"\n{len(rows)} tables and {n_cols} columns across {live} live reports")

    # One per line. Comma-joined, this was a single unreadable paragraph.
    for label, group in (("no data file", empty),
                         ("data file but no C/I/D schema", no_schema)):
        print(f"\n{len(group)} reports with {label}:")
        for report in group:
            print(f"  {report}")

    n_cut = sum(1 for r in rows if r["truncated"])
    if n_cut:
        print(f"\n{n_cut} tables came from a file cut off at {MAX_MB} MB — "
              f"tables declared after the cut are missing")

    print(f"\nwritten {TABLES_OUT} and {COLUMNS_OUT}")


if __name__ == "__main__":
    main()
