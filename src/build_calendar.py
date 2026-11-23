"""Calendar reference table for the NEM: one row per region per LOCAL date.

Human behaviour follows each region's local civil clock, not NEM time
(fixed UTC+10) and not the 04:00 trading day. So every column here is keyed
to the region's own date and time zone.

Sources
  * public holidays : python `holidays` library, per state (covers any year)
  * school holidays : data/reference/school_holidays_au.csv, maintained by hand
                      from each state's education department (template is
                      written on first run if missing)
  * time zones      : IANA time-zone database (Python zoneinfo)
  * optional check  : data.gov.au "Australian Public Holidays" CSV (2021-2025)
                      via --datagov <file>; differences are logged, not fixed

Rules (stated, so they can be challenged)
  * NSW1 uses NSW holidays (ACT, ~2% of NSW1 demand, is not modelled separately)
  * is_xmas_period : 24 Dec - 2 Jan inclusive (industry shutdown)
  * is_bridge_day  : a working weekday whose previous AND next day are
                     non-working, with at least one of them a public holiday
  * time-zone fields use local noon of the date (unambiguous on DST change days)

Output
  data/reference/nem_calendar.parquet / .csv  (+ .manifest.json)

Run from the project root (~/nemcast):
    pip install holidays
    python src/build_calendar.py --years 2022 2027
    python src/build_calendar.py --years 2022 2027 --datagov data/raw/calendar/australian_public_holidays.csv
"""
import argparse
import hashlib
import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import holidays
import pandas as pd

REF = Path("data/reference")
SCHOOL = REF / "school_holidays_au.csv"
OUT = REF / "nem_calendar"

REGIONS = {   # region: (state used for holidays, IANA time zone)
    "NSW1": ("NSW", "Australia/Sydney"),
    "VIC1": ("VIC", "Australia/Melbourne"),
    "QLD1": ("QLD", "Australia/Brisbane"),
    "SA1":  ("SA",  "Australia/Adelaide"),
    "TAS1": ("TAS", "Australia/Hobart"),
}
NEM_OFFSET_H = 10.0


def school_holidays(years) -> pd.DataFrame:
    if not SCHOOL.exists():
        SCHOOL.parent.mkdir(parents=True, exist_ok=True)
        SCHOOL.write_text(
            "state,start,end,source_url\n"
            "# one row per holiday period, dates inclusive (YYYY-MM-DD); delete this line\n"
            "# VIC,2025-12-20,2026-01-27,https://www.vic.gov.au/school-term-dates-and-holidays-victoria\n")
        print(f"  WARNING: {SCHOOL} did not exist: template written. "
              "Fill it in and rerun; is_school_holiday left empty for now.")
        return pd.DataFrame(columns=["state", "start", "end"])
    s = pd.read_csv(SCHOOL, comment="#", parse_dates=["start", "end"])
    s["state"] = s.state.str.upper().str.strip()
    bad = s[s.end < s.start]
    if len(bad):
        raise ValueError(f"school holiday periods ending before they start:\n{bad}")
    covered = {(st, y) for st, a, b in zip(s.state, s.start, s.end) for y in range(a.year, b.year + 1)}
    missing = [(st, y) for st, _ in REGIONS.values() for y in years if (st, y) not in covered]
    if missing:
        print(f"  WARNING: no school holidays entered for {len(missing)} state-years, e.g. {missing[:5]}"
              " -> is_school_holiday empty there")
    return s


def build(years) -> pd.DataFrame:
    days = pd.date_range(f"{years[0]}-01-01", f"{years[-1]}-12-31", freq="D").date
    school = school_holidays(years)
    rows = []
    for region, (state, tzname) in REGIONS.items():
        hol = holidays.Australia(subdiv=state, years=range(years[0] - 1, years[-1] + 2))
        tz = ZoneInfo(tzname)
        sch = school[school.state == state]
        covered_years = {y for a, b in zip(sch.start, sch.end) for y in range(a.year, b.year + 1)}
        for d in days:
            noon = datetime.combine(d, time(12), tz)
            off_h = noon.utcoffset().total_seconds() / 3600
            in_school = None
            if d.year in covered_years:
                in_school = bool(((sch.start.dt.date <= d) & (sch.end.dt.date >= d)).any())
            rows.append({
                "date_local": d, "nem_region": region, "state": state, "time_zone": tzname,
                "day_of_week": d.strftime("%a"), "is_weekend": d.weekday() >= 5,
                "is_public_holiday": d in hol, "holiday_name": hol.get(d),
                "is_school_holiday": in_school,
                "is_xmas_period": (d.month == 12 and d.day >= 24) or (d.month == 1 and d.day <= 2),
                "dst_active": bool(noon.dst()), "utc_offset_h": off_h,
                "offset_vs_nem_min": int(round((off_h - NEM_OFFSET_H) * 60)),
            })
    cal = pd.DataFrame(rows)

    # Bridge days: working weekday squeezed between non-working days, one of them a holiday.
    cal["is_working"] = ~(cal.is_weekend | cal.is_public_holiday)
    parts = []
    for region, g in cal.groupby("nem_region", sort=False):
        g = g.sort_values("date_local").copy()
        prev_w, next_w = g.is_working.shift(1, fill_value=True), g.is_working.shift(-1, fill_value=True)
        prev_h = g.is_public_holiday.shift(1, fill_value=False)
        next_h = g.is_public_holiday.shift(-1, fill_value=False)
        g["is_bridge_day"] = g.is_working & ~prev_w & ~next_w & (prev_h | next_h)
        parts.append(g)
    cal = pd.concat(parts).drop(columns="is_working")
    cal["is_school_holiday"] = cal.is_school_holiday.astype("boolean")
    cal["date_local"] = pd.to_datetime(cal.date_local).dt.date
    return cal


def check_datagov(cal: pd.DataFrame, path: Path) -> None:
    """Compare with data.gov.au (columns Date YYYYMMDD, Holiday Name, Jurisdiction)."""
    g = pd.read_csv(path, dtype=str)
    g.columns = [c.strip().lower() for c in g.columns]
    g["date"] = pd.to_datetime(g["date"], format="%Y%m%d", errors="coerce").dt.date
    g["state"] = g["jurisdiction"].str.upper().str.strip()
    yrs = {d.year for d in g.date.dropna()}
    print(f"\nCheck against data.gov.au ({min(yrs)}-{max(yrs)}):")
    for region, (state, _) in REGIONS.items():
        ours = set(cal[(cal.nem_region == region) & cal.is_public_holiday & cal.date_local.map(lambda d: d.year in yrs)].date_local)
        theirs = set(g[g.state == state].date.dropna())
        only_ours, only_theirs = sorted(ours - theirs), sorted(theirs - ours)
        status = "match" if not (only_ours or only_theirs) else \
            f"only library: {only_ours[:4]}{'…' if len(only_ours) > 4 else ''}  only data.gov.au: {only_theirs[:4]}{'…' if len(only_theirs) > 4 else ''}"
        print(f"  {state}: {status}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", nargs=2, type=int, default=[2022, 2027], metavar=("FROM", "TO"))
    ap.add_argument("--datagov", help="optional data.gov.au public holidays CSV for a cross-check")
    a = ap.parse_args()
    years = list(range(a.years[0], a.years[1] + 1))

    cal = build(years)
    if a.datagov:
        check_datagov(cal, Path(a.datagov))

    OUT.parent.mkdir(parents=True, exist_ok=True)
    cal.to_parquet(OUT.with_suffix(".parquet"), index=False)
    cal.to_csv(OUT.with_suffix(".csv"), index=False)
    man = {
        "rows": len(cal), "years": [years[0], years[-1]],
        "public_holidays": f"python holidays {holidays.__version__}",
        "school_holidays": str(SCHOOL),
        "school_holidays_sha256": hashlib.sha256(SCHOOL.read_bytes()).hexdigest() if SCHOOL.exists() else None,
        "rules": {"NSW1": "NSW holidays (ACT not separate)", "is_xmas_period": "24 Dec - 2 Jan",
                  "is_bridge_day": "working weekday between non-working days, one a holiday",
                  "time_zone_fields": "evaluated at local noon"},
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    OUT.with_suffix(".manifest.json").write_text(json.dumps(man, indent=2))

    print(f"\nCalendar: {len(cal):,} rows ({len(REGIONS)} regions × {cal.date_local.nunique():,} days) -> {OUT}.parquet")
    s = cal.groupby("nem_region").agg(holidays=("is_public_holiday", "sum"), bridge=("is_bridge_day", "sum"),
                                       school_days=("is_school_holiday", "sum"),
                                       dst_days=("dst_active", "sum"))
    print(s.to_string())
    print("\nOffset vs NEM time (minutes), by region and season:")
    print(cal.groupby(["nem_region", "dst_active"]).offset_vs_nem_min.first().unstack().to_string())
    print("\nExample, around Melbourne Cup and Australia Day 2026:")
    ex = cal[cal.date_local.isin([date(2025, 11, 4), date(2026, 1, 26)])][
        ["date_local", "nem_region", "is_public_holiday", "holiday_name"]]
    print(ex.to_string(index=False))


if __name__ == "__main__":
    main()
