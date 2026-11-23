"""School holidays per state, 2023-2027, derived from official term dates.

Education departments publish TERM dates (when students are at school); the
holidays are simply the days in between. So this script holds the term dates,
with their source, and derives the holiday periods from the gaps. Weekends
inside a holiday period are counted as holiday too (is_weekend is separate).

Output: data/reference/school_holidays_au.csv  (state,start,end,source_url)
        -> read by build_calendar.py, which fills is_school_holiday.

Run from the project root (~/nemcast):
    python src/school_holidays.py
    python src/build_calendar.py --years 2023 2027

Notes
  * Government schools only; Catholic and independent schools vary by a few days.
  * NSW: Eastern division (Western division starts Term 1 a week later; small
    share of NSW1 demand). Department term dates include school development days.
  * VIC: Term 1 starts on the first day for students (staff start a day earlier).
  * Holidays before Term 1 of the first year and after Term 4 of the last year
    are cut at 1 Jan / 31 Dec of the range, which is all the calendar needs.
  * source "secondary": not found on the department's own site any more, taken
    from a school or aggregator page and cross-checked against a second one.
"""
import argparse
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

OUT = Path("data/reference/school_holidays_au.csv")

SRC = {
    "NSW": "https://education.nsw.gov.au/schooling/calendars/future-and-past-nsw-term-and-vacation-dates.html",
    "NSW_2026": "https://education.nsw.gov.au/schooling/calendars/2026",
    "VIC": "https://www.vic.gov.au/school-term-dates-and-holidays-victoria",
    "QLD": "https://education.qld.gov.au/about-us/calendar/term-dates",
    "QLD_future": "https://education.qld.gov.au/about-us/calendar/future-dates",
    "QLD_2024": "https://centheigshs.eq.edu.au/CalendarAndNews/TermDates",
    "QLD_2023": "https://www.goodschools.com.au/start-here/at-school-and-beyond/2023-and-2024-school-term-dates/school-term-dates-queensland",
    "SA": "https://www.education.sa.gov.au/teaching/term-dates",
    "TAS": "https://decyp.tas.gov.au/learning/term-dates/",
    "TAS_2025": "https://decyp.tas.gov.au/about-us/term-dates",
    "TAS_old": "https://www.goodschools.com.au/start-here/at-school-and-beyond/2023-and-2024-school-term-dates/school-term-dates-tasmania",
}

# state: {year: ([(term start, term end) x 4], source key, official?)}  dates as "MM-DD"
TERMS = {
    "NSW": {
        2023: (["01-27", "04-06", "04-24", "06-30", "07-17", "09-22", "10-09", "12-19"], "NSW", True),
        2024: (["01-30", "04-12", "04-29", "07-05", "07-22", "09-27", "10-14", "12-20"], "NSW", True),
        2025: (["01-31", "04-11", "04-28", "07-04", "07-21", "09-26", "10-13", "12-19"], "NSW", True),
        2026: (["02-02", "04-02", "04-22", "07-03", "07-21", "09-25", "10-13", "12-17"], "NSW_2026", True),
        2027: (["01-28", "04-09", "04-27", "07-02", "07-19", "09-24", "10-11", "12-17"], "NSW", True),
    },
    "VIC": {
        2023: (["01-30", "04-06", "04-24", "06-23", "07-10", "09-15", "10-02", "12-20"], "VIC", True),
        2024: (["01-30", "03-28", "04-15", "06-28", "07-15", "09-20", "10-07", "12-20"], "VIC", True),
        2025: (["01-29", "04-04", "04-22", "07-04", "07-21", "09-19", "10-06", "12-19"], "VIC", True),
        2026: (["01-28", "04-02", "04-20", "06-26", "07-13", "09-18", "10-05", "12-18"], "VIC", True),
        2027: (["01-28", "03-25", "04-12", "06-25", "07-12", "09-17", "10-04", "12-17"], "VIC", True),
    },
    "QLD": {
        2023: (["01-23", "03-31", "04-17", "06-23", "07-10", "09-15", "10-03", "12-08"], "QLD_2023", False),
        2024: (["01-22", "03-28", "04-15", "06-21", "07-08", "09-13", "09-30", "12-13"], "QLD_2024", False),
        2025: (["01-28", "04-04", "04-22", "06-27", "07-14", "09-19", "10-07", "12-12"], "QLD", False),
        2026: (["01-27", "04-02", "04-20", "06-26", "07-13", "09-18", "10-06", "12-11"], "QLD", True),
        2027: (["01-27", "03-25", "04-12", "06-25", "07-12", "09-17", "10-05", "12-10"], "QLD_future", True),
    },
    "SA": {
        2023: (["01-30", "04-14", "05-01", "07-07", "07-24", "09-29", "10-16", "12-15"], "SA", True),
        2024: (["01-29", "04-12", "04-29", "07-05", "07-22", "09-27", "10-14", "12-13"], "SA", True),
        2025: (["01-28", "04-11", "04-28", "07-04", "07-21", "09-26", "10-13", "12-12"], "SA", True),
        2026: (["01-27", "04-10", "04-27", "07-03", "07-20", "09-25", "10-12", "12-11"], "SA", True),
        2027: (["01-27", "04-09", "04-26", "07-02", "07-19", "09-24", "10-11", "12-10"], "SA", True),
    },
    "TAS": {
        2023: (["02-08", "04-05", "04-26", "07-07", "07-25", "09-29", "10-16", "12-21"], "TAS_old", False),
        2024: (["02-08", "04-12", "04-29", "07-05", "07-22", "09-27", "10-14", "12-19"], "TAS_old", False),
        2025: (["02-06", "04-11", "04-28", "07-04", "07-21", "09-26", "10-13", "12-18"], "TAS_2025", True),
        2026: (["02-05", "04-17", "05-04", "07-10", "07-27", "10-02", "10-19", "12-18"], "TAS", True),
        2027: (["02-04", "04-09", "04-26", "07-02", "07-19", "09-24", "10-11", "12-16"], "TAS", True),
    },
}


def term_table() -> pd.DataFrame:
    rows = []
    for state, years in TERMS.items():
        for year, (d, src, official) in years.items():
            for t in range(4):
                s, e = date.fromisoformat(f"{year}-{d[2*t]}"), date.fromisoformat(f"{year}-{d[2*t+1]}")
                rows.append({"state": state, "year": year, "term": t + 1, "start": s, "end": e,
                             "source_url": SRC[src], "official": official})
    return pd.DataFrame(rows).sort_values(["state", "start"]).reset_index(drop=True)


def check(terms: pd.DataFrame) -> None:
    errors = []
    for state, g in terms.groupby("state"):
        for a, b in zip(g.itertuples(), g.iloc[1:].itertuples()):
            if a.end < a.start:
                errors.append(f"{state} {a.year} T{a.term}: ends before it starts")
            if b.start <= a.end:
                errors.append(f"{state}: T{a.term} {a.year} overlaps the next term")
        weeks = (g.end - g.start).map(lambda x: x.days) / 7
        if ((weeks < 7) | (weeks > 12)).any():
            bad = g[(weeks < 7) | (weeks > 12)]
            errors.append(f"{state}: unusual term length {bad[['year', 'term']].values.tolist()}")
    if errors:
        raise ValueError("Term dates look wrong:\n  " + "\n  ".join(errors))


def holidays_from_terms(terms: pd.DataFrame, first: int, last: int) -> pd.DataFrame:
    rows = []
    lo, hi = date(first, 1, 1), date(last, 12, 31)
    for state, g in terms.groupby("state"):
        g = g[(g.year >= first) & (g.year <= last)]
        ends = [lo - timedelta(days=1)] + list(g.end)        # day before each gap
        starts = list(g.start) + [hi + timedelta(days=1)]    # day after each gap
        srcs = list(g.source_url) + [g.source_url.iloc[-1]]  # source of the term dates bounding the gap
        for prev_end, next_start, src in zip(ends, starts, srcs):
            s, e = prev_end + timedelta(days=1), next_start - timedelta(days=1)
            if s <= e:
                rows.append({"state": state, "start": s, "end": e, "days": (e - s).days + 1, "source_url": src})
    return pd.DataFrame(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", nargs=2, type=int, default=[2023, 2027], metavar=("FROM", "TO"))
    a = ap.parse_args()
    terms = term_table()
    check(terms)
    hol = holidays_from_terms(terms, *a.years)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    hol[["state", "start", "end", "source_url"]].to_csv(OUT, index=False)
    terms.to_csv(OUT.with_name("school_terms_au.csv"), index=False)

    print(f"{len(hol)} holiday periods -> {OUT}")
    days = hol.assign(year=pd.to_datetime(hol.start).dt.year).groupby(["state", "year"]).days.sum().unstack()
    print("\nSchool-holiday days per calendar year (incl. weekends):")
    print(days.to_string())
    sec = terms[~terms.official][["state", "year"]].drop_duplicates()
    if len(sec):
        print("\nFrom secondary sources (department page no longer lists them):",
              ", ".join(f"{s} {y}" for s, y in sec.values))
    print("\nNext: python src/build_calendar.py --years", *a.years)


if __name__ == "__main__":
    main()
