#!/usr/bin/env python3
"""
Column descriptions for the AEMO MMS data model, from AEMO's own HTML report.

    python src/mms_dictionary.py --inspect     # structure, before trusting it
    python src/mms_dictionary.py               # build data/mms_columns.csv

WHY HTML AND NOT THE PDF
------------------------
The MMS Data Model Report is published two ways. The PDF runs to 1,160 pages
and its tables have to be reconstructed from text positions, which is lossy
in exactly the place it matters — a description wrapping across a page break.
NEMWEB also serves the same report as HTML:

    Reports/Current/MMSDataModelReport/Electricity/ElectricityDataModelReport.htm
    Reports/Current/MMSDataModelReport/Electricity/ElectricityDataModelReport_files/

Tables in HTML are explicit. A row is a row.

HOW THE REPORT IS LAID OUT
--------------------------
113 pages named Elec1.htm to Elec82_9.htm, framed by a frameset, indexed by
ElectricityDataModelReport_toc.htm. Pages are not one per table: Elec15.htm
documents 40 billing tables on its own.

The table of contents carries the hierarchy, in document order:

    Elec3.htm   Package: CONFIGURATION
    Elec4.htm   Table: MMS_DATA_MODEL_AUDIT
    Elec5.htm   Package: ANCILLARY_SERVICES

so walking it while remembering the last Package: heading gives every
table's package and page. Within a page, each "Table: X" heading owns the
column table that follows it. Both of those are document-order facts, which
is why this parses in order rather than by page or by position.

Each column table has the same header:

    Name | Data Type | Mandatory | Comment

WHAT THIS JOINS TO
------------------
nemweb_inventory.py reads the schema AEMO actually publishes — 190 tables,
3,513 columns, from the I rows of the files themselves. That says what exists
and where to fetch it, but nothing about meaning. This supplies the meaning,
keyed the same way, so the two join on (package, table, column):

    nemweb_columns.csv   report, package, table, position, column
    mms_columns.csv      package, table, column, data_type, mandatory, comment

They stay separate files. They have different authorities: one is what the
feed contains today, the other is what the specification says it means. Where
they disagree — published but undocumented, documented but never published —
that is a finding, and merging them at extraction time would hide it. The
--inspect run already shows why the sets differ in size: 7,599 documented
columns against 3,513 published ones, because the model specifies settlement
and billing tables a non-participant never receives.
"""

import argparse
import csv
import re
import sys
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

import requests

ROOT = "https://nemweb.com.au/Reports/Current/MMSDataModelReport/"

# Two reports, same format. Electricity alone leaves the gas tables
# unmatched — GSH, STTM, GBB, VicGas, DWGM are all in your inventory and all
# documented in the gas model, which is why parsing only Electricity found
# no counterpart for GSH.BENCHMARK_PRICE and a dozen like it.
MODELS = ("Electricity", "Gas")

TIMEOUT = 30
UA = {"User-Agent": "nemcast-dictionary/1.0"}

OUT = Path("data/mms_columns.csv")
PUBLISHED = Path("data/nemweb_columns.csv")   # from nemweb_inventory.py
MAP_OUT = Path("data/table_map.csv")          # how the two name the same table
CACHE = Path("data/mms_cache")

# A column-definition table is identified by its header, not its position.
# AEMO's pages carry several tables each — disclaimer, navigation, notes,
# index definitions — and Elec1.htm has five of them, none a column list.
# A parser taking "table 0" or "the largest table" would emit rows from the
# disclaimer page and never complain.
NAME_HINTS = {"name", "column", "column name", "field"}
TYPE_HINTS = {"data type", "datatype", "type", "format"}
MAND_HINTS = {"mandatory", "nulls", "null?", "required"}
NOTE_HINTS = {"comment", "comments", "description"}


def get(url, cache=True):
    """Page text, decoded by trying encodings rather than trusting the header.

    These pages are served as text/html with no charset, so requests defaults
    to ISO-8859-1 per the HTTP spec. The files are actually UTF-8, and that
    default turns every apostrophe into "â€™" and every © into "Â©" —
    silently, in the description text, which is the one thing this collects.

    Strict decoding with fall-through gets it right: UTF-8 rejects most byte
    sequences that are not UTF-8, so a successful strict decode is strong
    evidence. cp1252 before latin-1 because these are Windows-era exports.
    The replace pass runs only if all three fail, and costs one character
    rather than a page.

    Cached on disk because a full build fetches 113 pages and the report
    changes a few times a year. Delete data/mms_cache to refetch.
    """
    name = url.rsplit("/", 1)[-1]
    path = CACHE / name
    if cache and path.exists():
        return path.read_text(encoding="utf-8")

    r = requests.get(url, headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            text = r.content.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = r.content.decode("utf-8", "replace")

    if cache:
        CACHE.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return text


def listing(url):
    """Entry names from a NEMWEB directory page."""
    path = url.split("nemweb.com.au", 1)[-1].lower()
    out = []
    for href in re.findall(r'href="([^"?]+)"', get(url, cache=False),
                           flags=re.I):
        if not href.lower().startswith(path):
            continue
        name = href.rstrip("/").rsplit("/", 1)[-1]
        if name and not name.startswith("["):
            out.append(name)
    return out


# ------------------------------------------------------------------- parsing

class Page(HTMLParser):
    """Headings and tables of a page, in document order.

    Order is the whole point: a page holds many tables, and the only thing
    tying a column table to its table name is the heading that precedes it.
    A parser that collected headings and tables into separate lists could
    not pair them once a page held more than one of each.

    stdlib rather than BeautifulSoup — one dependency fewer in an
    environment where installing the wrong thing has already broken boto3
    once, and a table is too shallow a structure to need a real DOM.

    Nested tables are common in exported HTML and these pages use them for
    layout, so only the innermost table collects cells. Without that, a
    layout table swallows every real row on the page into one cell.
    """

    CELL = ("td", "th")
    HEAD = ("h1", "h2", "h3", "h4")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []          # ("heading", str) | ("table", rows)
        self._stack = []
        self._row = None
        self._cell = None
        self._head = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._row = []
        elif tag in self.CELL and self._stack:
            self._cell = []
        elif tag in self.HEAD:
            self._head = []

    def handle_endtag(self, tag):
        if tag == "table" and self._stack:
            table = self._stack.pop()
            if table:
                self.items.append(("table", table))
        elif tag == "tr" and self._stack and self._row is not None:
            self._stack[-1].append(self._row)
            self._row = None
        elif tag in self.CELL and self._cell is not None:
            if self._row is None:
                self._row = []
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag in self.HEAD and self._head is not None:
            text = " ".join("".join(self._head).split())
            if text:
                self.items.append(("heading", text))
            self._head = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)
        if self._head is not None:
            self._head.append(data)


def parse(html):
    p = Page()
    p.feed(html)
    return p.items


def tables_in(html):
    return [v for kind, v in parse(html) if kind == "table"]


def header_of(table):
    """Index of the row that looks like a column-definition header, or None."""
    for i, row in enumerate(table[:4]):
        cells = {c.strip().lower() for c in row}
        if cells & NAME_HINTS and cells & TYPE_HINTS:
            return i
    return None


def field_map(header):
    """Which cell holds what, read off the header rather than assumed.

    Positional assumptions are what silently misalign a dictionary: shift
    the Comment column one place and every description belongs to the wrong
    field, with nothing downstream to catch it.
    """
    idx = {}
    for i, cell in enumerate(header):
        key = cell.strip().lower()
        for name, hints in (("column", NAME_HINTS), ("data_type", TYPE_HINTS),
                            ("mandatory", MAND_HINTS), ("comment", NOTE_HINTS)):
            if key in hints and name not in idx:
                idx[name] = i
    return idx


def links_in(html):
    """(href, link text) for every anchor, in document order."""
    out = []
    for m in re.finditer(r'<a\b[^>]*href="([^"#?]+)[^"]*"[^>]*>(.*?)</a>',
                         html, flags=re.I | re.S):
        text = " ".join(re.sub(r"<[^>]+>", " ", m.group(2)).split())
        out.append((m.group(1).rsplit("/", 1)[-1], text))
    return out


# --------------------------------------------------------------- the mapping

HEADING = re.compile(r"^(Package|Table):\s*(\S+)", re.I)


def discover(model):
    """(files_url, toc) for a model, by listing rather than by guessing.

    The electricity report's files are ElectricityDataModelReport.htm and
    ElectricityDataModelReport_files/; the gas report presumably follows the
    pattern, but presumably is not knowing. Listing the folder and looking
    for the _files directory and the *_toc.htm inside it costs two requests
    and cannot be wrong about a name.
    """
    base = f"{ROOT}{model}/"
    names = listing(base)
    files = next((n for n in names if n.lower().endswith("_files")), None)
    if not files:
        return None, None
    inner = listing(f"{base}{files}/")
    toc = next((n for n in inner if n.lower().endswith("_toc.htm")), None)
    return f"{base}{files}/", toc


def packages_from_toc(files_url, toc):
    """{table: (package, page)} by walking the TOC in document order."""
    out, package = {}, None
    for href, text in links_in(get(f"{files_url}{toc}")):
        m = HEADING.match(text)
        if not m:
            continue
        kind, name = m.group(1).lower(), m.group(2)
        if kind == "package":
            package = name
        elif name not in out:
            out[name] = (package, href)
    return out


def natural(name):
    """Sort key putting Elec3 before Elec22, and Elec22 before Elec22_2.

    Plain lexicographic order interleaves the pages — Elec10 before Elec2 —
    and a continuation page has to follow the page it continues or the state
    carried between them lands on the wrong table.
    """
    return tuple((0, int(p)) if p.isdigit() else (1, p)
                 for p in re.split(r"(\d+)", name.lower()) if p)


def content_pages(files_url, toc_name):
    """Every content page of a model, in document order.

    Not the TOC's pages. The TOC names the page a table starts on and says
    nothing about where it continues, so building from it fetched 44 of the
    113 pages and silently stopped every wide table at its first 50 columns.
    """
    skip = {(toc_name or "").lower(), "header_blue.html"}
    return sorted(
        (n for n in listing(files_url)
         if n.lower().endswith((".htm", ".html"))
         and n.lower() not in skip
         and "datamodelreport" not in n.lower()),   # the frameset itself
        key=natural)


def columns_in_pages(files_url, pages, progress=True):
    """[(table, header, rows)] across a model, parsed as one document.

    AEMO's report is one document cut into pages at 50 rows, so a long
    column list runs off the end of its page and resumes on the next:
    Elec22.htm carries the first 50 columns of DISPATCHREGIONSUM and
    Elec22_2.htm the remaining 76. The continuation page has no "Table:"
    heading, because the heading is back on the first page.

    Hence one pass over the pages in order, carrying the current table
    across page boundaries and flushing only when a new Table: heading
    arrives. Parsing each page independently is what produced a dictionary
    that was complete for narrow tables and truncated for exactly the wide
    ones the pipeline depends on.
    """
    out, table, header, rows = [], None, None, []

    def flush():
        nonlocal header, rows
        if table and header is not None:
            out.append((table, header, rows))
        header, rows = None, []

    for i, name in enumerate(pages, start=1):
        if progress:
            print(f"\r  {i}/{len(pages)} {name:26}", end="", flush=True)
        try:
            items = parse(get(f"{files_url}{name}"))
        except requests.RequestException as exc:
            print(f"\n  ! {name}: {exc}", file=sys.stderr)
            continue

        for kind, val in items:
            if kind == "heading":
                m = HEADING.match(val)
                if m and m.group(1).lower() == "table":
                    flush()
                    table = m.group(2)
            elif kind == "table" and table:
                j = header_of(val)
                if j is not None:
                    if header is None:
                        header, rows = val[j], list(val[j + 1:])
                    elif val[j] == header:
                        # Continuation that repeats its header.
                        rows += val[j + 1:]
                elif (header is not None and val
                      and all(len(r) == len(header) for r in val)):
                    # Continuation with no header of its own. Matching the
                    # width keeps out the notes, primary-key, index and
                    # navigation tables, which are 1, 2 or 3 cells wide
                    # where a column table is 4.
                    rows += val
    flush()
    if progress:
        print("\r" + " " * 40)
    return out


# ------------------------------------------------------------------- inspect

def inspect():
    for model in MODELS:
        files_url, toc_name = discover(model)
        print(f"\n=== {model}")
        if not toc_name:
            print("  no table of contents found")
            continue

        names = listing(files_url)
        by_ext = Counter(Path(n).suffix.lower() or "(none)" for n in names)
        print(f"  {len(names)} files: "
              + ", ".join(f"{n}{ext}" for ext, n in by_ext.most_common()))

        toc = packages_from_toc(files_url, toc_name)
        print(f"  {len(toc)} tables in "
              f"{len({p for p, _ in toc.values()})} packages")
        for table, (package, page) in list(toc.items())[:5]:
            print(f"    {package:22} {table:32} {page}")

        pages = content_pages(files_url, toc_name)
        found = columns_in_pages(files_url, pages, progress=False)
        widest = max(found, key=lambda f: len(f[2]), default=None)
        print(f"  {len(found)} column tables, "
              f"{sum(len(d) for _, _, d in found)} rows across "
              f"{len(pages)} pages")
        if widest:
            print(f"  widest: {widest[0]} with {len(widest[2])} columns")


def dump(name):
    """Every heading and table on the page documenting one table.

    For diagnosing how AEMO structures a page rather than inferring it. The
    inference has been wrong twice — once about whether a long column list
    is split at all, once about whether the chunks repeat their header — and
    each wrong guess produced a dictionary that looked complete and was not.
    One row per table here: how many rows, whether a header was recognised,
    and the cell counts, which is everything needed to write the rule.
    """
    for model in MODELS:
        files_url, toc_name = discover(model)
        if not toc_name:
            continue
        toc = packages_from_toc(files_url, toc_name)
        hit = next((t for t in toc if t.upper() == name.upper()), None)
        if not hit:
            continue

        package, page = toc[hit]
        print(f"{model}  {package}.{hit}  {page}\n")
        for kind, val in parse(get(f"{files_url}{page}"))[:80]:
            if kind == "heading":
                print(f"heading  {val[:70]}")
            else:
                i = header_of(val)
                widths = sorted({len(r) for r in val})
                print(f"  table  {len(val):4} rows  header={i}  "
                      f"widths={widths}")
                print(f"         row0={val[0][:5]}")
                if len(val) > 1:
                    print(f"         row1={val[1][:5]}")
        return
    print(f"{name} is not in either table of contents")


# -------------------------------------------------------------------- lookup

def find(text):
    """Columns whose name, table or description mentions text.

    The reason the dictionary is a flat CSV and not an index: a lookup is a
    filter. "What is BDU_LORSURPLUS" and the vaguer "anything about storage"
    are the same operation over 7,000 rows, which is nothing — no embeddings,
    no retrieval, no model in the path, and the answer is AEMO's own wording
    rather than a paraphrase of it.
    """
    if not OUT.exists():
        sys.exit(f"{OUT} not found — run without --find first")

    with OUT.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    # Where each documented table is actually published, so the answer says
    # not just what a column means but which report to fetch it from.
    where = {}
    if MAP_OUT.exists() and PUBLISHED.exists():
        pub = {}
        with PUBLISHED.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                pub.setdefault((r["package"].upper(), r["table"].upper()),
                               set()).add(r["report"])
        with MAP_OUT.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["mms_table"]:
                    where.setdefault(r["mms_table"].upper(), set()).update(
                        pub.get((r["package"].upper(), r["table"].upper()),
                                set()))

    needle = text.lower()
    hits = [r for r in rows
            if needle in r["column"].lower()
            or needle in r["table"].lower()
            or needle in r["comment"].lower()]

    print(f"{len(hits)} columns matching {text!r}\n")
    for r in hits[:40]:
        reports = ", ".join(sorted(where.get(r["table"].upper(), ()))) or "—"
        print(f"{r['table']}.{r['column']}")
        print(f"  {r['data_type']}"
              + ("  mandatory" if r["mandatory"] else "")
              + f"  package {r['package'] or '?'}  in {reports}")
        if r["comment"]:
            print(f"  {r['comment'][:300]}")
        print()

    if len(hits) > 40:
        print(f"...and {len(hits) - 40} more")


# ---------------------------------------------------------------- extraction

def build():
    rows, no_package = [], set()

    for model in MODELS:
        files_url, toc_name = discover(model)
        if not toc_name:
            print(f"{model}: no table of contents found, skipped")
            continue

        toc = packages_from_toc(files_url, toc_name)
        pages = content_pages(files_url, toc_name)
        print(f"{model}: {len(toc)} tables in the TOC, {len(pages)} pages")

        for table, header, data in columns_in_pages(files_url, pages):
            idx = field_map(header)
            if "column" not in idx:
                continue
            package = toc.get(table, (None, None))[0]
            if package is None:
                no_package.add(table)
            for position, row in enumerate(data, start=1):
                def cell(key):
                    j = idx.get(key)
                    return row[j] if j is not None and j < len(row) else ""

                column = cell("column")
                # Column tables end with spanning note rows that have no
                # name. Dropping them keeps one row per column.
                if not column:
                    continue
                rows.append({
                    "model": model,
                    "package": package or "",
                    "table": table,
                    "position": position,
                    "column": column,
                    "data_type": cell("data_type"),
                    "mandatory": "Y" if cell("mandatory").strip() else "",
                    "comment": cell("comment"),
                })

    OUT.parent.mkdir(parents=True, exist_ok=True)
    fields = ["model", "package", "table", "position", "column", "data_type",
              "mandatory", "comment"]
    with OUT.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)

    tables = {r["table"] for r in rows}
    described = sum(1 for r in rows if r["comment"])
    print(f"{len(rows)} columns, {len(tables)} tables")
    print(f"{described} have a description "
          f"({described * 100 // max(len(rows), 1)}%)")
    if no_package:
        print(f"{len(no_package)} tables not in the TOC: "
              f"{', '.join(sorted(no_package)[:5])}")
    print(f"written {OUT}")

    coverage(rows)


MIN_SHARED = 3        # fewer shared columns than this proves nothing
MIN_SCORE = 0.5       # share of the published table's columns that must match


def match_tables(published, documented):
    """{(package, table): (mms_table, score, how)} — how the two name sets meet.

    The two sources name the same table differently. A C/I/D I row declares a
    package and a short table name:

        I,ROOFTOP,ACTUAL,2,...          -> package ROOFTOP, table ACTUAL
        I,DISPATCH,PRICE,3,...          -> package DISPATCH, table PRICE

    while the data model names it in full: ROOFTOP_PV_ACTUAL, DISPATCHPRICE.
    Sometimes concatenation recovers it and sometimes nothing textual does,
    which is why matching on the name alone found 10% of published columns
    and reported LASTCHANGED as undocumented on every table that has it.

    So try the cheap textual keys first, then fall back to the column sets.
    Two tables holding the same columns are the same table, and that is
    evidence rather than a convention — it needs no lookup to maintain and
    it cannot go stale when AEMO renames a package.

    Thresholds are a judgment, so the score and method are written to
    table_map.csv for every match: a mapping you cannot inspect is one you
    should not trust.
    """
    by_norm = {}
    for table in documented:
        by_norm.setdefault(table.replace("_", ""), table)

    out = {}
    for (package, table), cols in published.items():
        for how, key in (("table", table),
                         ("package+table", f"{package}{table}"),
                         ("package_table", f"{package}_{table}")):
            hit = documented.get(key) and key
            if not hit:
                hit = by_norm.get(key.replace("_", ""))
            if hit:
                out[(package, table)] = (hit, 1.0, how)
                break
        else:
            # Nothing textual. Score every documented table by how much of
            # this table's column set it covers, and take the best.
            best, score = None, 0.0
            for cand, cand_cols in documented.items():
                shared = len(cols & cand_cols)
                if shared < MIN_SHARED:
                    continue
                s = shared / len(cols)
                if s > score:
                    best, score = cand, s
            if best and score >= MIN_SCORE:
                out[(package, table)] = (best, score, "columns")
    return out


def coverage(rows):
    """What the published feeds and the specification say about each other.

    The point of keeping the two files separate. Both directions matter and
    mean different things: a published column with no documentation is one
    you are ingesting without knowing what it means, and a documented column
    never published is a table AEMO specifies but does not send you.
    """
    if not PUBLISHED.exists():
        print(f"\n{PUBLISHED} not found — run nemweb_inventory.py to compare")
        return

    published = {}
    with PUBLISHED.open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            key = (r["package"].upper(), r["table"].upper())
            published.setdefault(key, set()).add(r["column"].upper())

    documented = {}
    for r in rows:
        documented.setdefault(r["table"].upper(), set()).add(
            r["column"].upper())

    matched = match_tables(published, documented)

    with MAP_OUT.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["package", "table", "mms_table", "score", "matched_on",
                    "n_columns", "n_documented"])
        for (package, table), cols in sorted(published.items()):
            mms, score, how = matched.get((package, table), ("", 0.0, "none"))
            w.writerow([package, table, mms, f"{score:.2f}", how, len(cols),
                        len(cols & documented.get(mms, set()))])

    by_how = Counter(how for _, _, how in matched.values())
    print(f"\n{len(matched)} of {len(published)} published tables matched "
          f"to a documented one")
    for how, n in by_how.most_common():
        print(f"  {how:14} {n:4}")
    print(f"written {MAP_OUT}")

    # Coverage through the mapping rather than on raw names.
    pub_cols = {(p, t, c) for (p, t), cols in published.items() for c in cols}
    found = {(p, t, c) for (p, t), cols in published.items()
             for c in cols
             if c in documented.get(matched.get((p, t), ("",))[0], set())}

    print(f"\n{len(pub_cols)} published columns, {len(found)} documented "
          f"({len(found) * 100 // max(len(pub_cols), 1)}%)")

    # A matched table whose dictionary entry is missing columns the feed
    # actually carries. The headline percentage hides this: it averages
    # across tables, so one wide table truncated to its first chunk barely
    # moves it. Per-table it is obvious, and it is the shape of every
    # parsing bug this script can have — right table, partial content.
    gaps = []
    for (package, table), cols in published.items():
        mms = matched.get((package, table), ("",))[0]
        if not mms:
            continue
        doc = documented.get(mms, set())
        missing = len(cols - doc)
        if missing:
            gaps.append((missing, package, table, mms, len(cols), len(doc)))

    if gaps:
        gaps.sort(reverse=True)
        print(f"\n{len(gaps)} matched tables are missing columns from the "
              f"dictionary, worst 10:")
        for missing, package, table, mms, n_pub, n_doc in gaps[:10]:
            print(f"  {package}.{table:26} -> {mms:30} "
                  f"{n_doc:4} documented vs {n_pub:4} published, "
                  f"{missing} missing")

    unmatched = sorted(t for t in published if t not in matched)
    if unmatched:
        print(f"\n{len(unmatched)} published tables with no documented "
              f"counterpart, first 10:")
        for package, table in unmatched[:10]:
            print(f"  {package}.{table}")

    missing = sorted(pub_cols - found)
    if missing:
        print(f"\n{len(missing)} published columns undocumented, first 15:")
        for package, table, column in missing[:15]:
            print(f"  {package}.{table}.{column}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inspect", action="store_true",
                    help="report the reports' structure and exit")
    ap.add_argument("--find", metavar="TEXT",
                    help="look up columns by name, table or description")
    ap.add_argument("--dump", metavar="TABLE",
                    help="show the raw structure of one table's page")
    args = ap.parse_args()

    if args.inspect:
        inspect()
    elif args.find:
        find(args.find)
    elif args.dump:
        dump(args.dump)
    else:
        build()


if __name__ == "__main__":
    main()
