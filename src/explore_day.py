"""One-page HTML dashboard for one AEMO trading day: what happened, region by region.

Reads the history Parquet files you already built (no download), plus that day's market notices
from NEMWeb (only available from 21 Sep 2026; cached after the first run).

Sections
  1. Headline per region: max / min price, spike (> $300) and negative intervals
  2. Spot price, 5 regions, with notice markers underneath (full scale / zoom buttons)
  3. Actual price vs AEMO's forecast made 1 h and 4 h before, per region
  4. Demand, supply margin (available generation - demand), solar and wind output
  5. Interconnector flows with their import / export limits
  6. Reserve: MW above the LOR1 trigger, forecast 1 h ahead (PDPASA)
  7. Market notices of the day (routine "prices unchanged" ones counted, not listed)

Usage (from ~/nemcast, venv active)
  pip install plotly
  python src/explore_day.py --day 2026-10-09
  -> reports/day_20261009.html   (open it in your browser)
"""
import argparse
import html
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import requests
from plotly.subplots import make_subplots

REGIONS = ["NSW1", "QLD1", "SA1", "TAS1", "VIC1"]
# validated categorical palette (deck colours adjusted to pass the lightness check) + dash as second cue
COLOR = {"NSW1": "#3A55B4", "QLD1": "#C97A0A", "SA1": "#E0245F", "TAS1": "#1592BD", "VIC1": "#8A5AC9"}
DASH = {"NSW1": "solid", "QLD1": "solid", "SA1": "solid", "TAS1": "dot", "VIC1": "dash"}
INK, MUTED, GRID = "#1A1A2E", "#6B7280", "#E3E7F1"
NOTICES_URL = "https://nemweb.com.au/Reports/Current/Market_Notice/"
NOTICE_FILE_RE = re.compile(r"NEMITWEB1_MKTNOTICE_(\d{8})\.R(\d+)", re.I)
HEADERS = {"User-Agent": "nemcast-explore-day/1.0 (research)"}
ROUTINE = {"PRICES UNCHANGED"}
HIST = "data/processed/{t}/{t}_20230101_20261031.parquet"


# ---------- data ----------
def nem_naive(s):
    """Aware timestamps -> naive NEM time (UTC+10), for plotting."""
    return s.dt.tz_convert("Etc/GMT-10").dt.tz_localize(None)


def load(table, tcol, lo, hi, cols=None, extra=None):
    df = pd.read_parquet(HIST.format(t=table), columns=cols)
    df[tcol] = nem_naive(df[tcol])
    df = df[(df[tcol] > lo) & (df[tcol] <= hi)]
    if "INTERVENTION" in df:
        df = df[df.INTERVENTION == 0]
    return df if extra is None else extra(df)


def parse_notice(text):
    """Header 'Key : value' lines, then the free text after 'Reason :' (same rules as market_notices_app.py)."""
    keys = {"notice id": "notice_id", "notice type id": "type_id", "external reference": "title",
            "creation date": "created"}
    rec, lines = {}, text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    at = None
    for i, line in enumerate(lines):
        if re.match(r"^\s*Reason\s*:", line, re.I):
            at = i
            break
        m = re.match(r"^\s*([A-Za-z][A-Za-z ]+?)\s*:\s*(.*)$", line)
        if m and m.group(1).strip().lower() in keys:
            rec[keys[m.group(1).strip().lower()]] = re.sub(r"\s+", " ", m.group(2)).strip()
    body = []
    if at is not None:
        first = re.sub(r"^\s*Reason\s*:\s*", "", lines[at], flags=re.I)
        body = ([first] if first.strip() else []) + lines[at + 1:]
    body = [l.rstrip() for l in body if not re.fullmatch(r"\s*-{5,}\s*", l) and l.strip().upper() != "END OF REPORT"]
    rec["text"] = "\n".join(body).strip()
    m = re.match(r"(\d{2}/\d{2}/\d{4})\s+(\d{2}:\d{2}:\d{2})", rec.get("created", ""))
    rec["created"] = datetime.strptime(" ".join(m.groups()), "%d/%m/%Y %H:%M:%S") if m else None
    return rec


def load_notices(day, lo, hi, cache):
    """Notices created in the trading day, from NEMWeb's Current folder (kept ~2 months)."""
    if day < datetime(2026, 9, 21):
        return None, "No public notices before 21 Sep 2026 (AEMO archive gap)."
    cache.mkdir(parents=True, exist_ok=True)
    s = requests.Session()
    try:
        listing = s.get(NOTICES_URL, headers=HEADERS, timeout=60).text
    except requests.RequestException as e:
        return None, f"Could not list NEMWeb notices: {e}"
    want = {day.strftime("%Y%m%d"), (day + timedelta(days=1)).strftime("%Y%m%d")}
    names = sorted({m.group(0) for m in NOTICE_FILE_RE.finditer(listing) if m.group(1) in want})
    if not names:
        return None, "No notice files for this day in NEMWeb's Current folder (it keeps about 2 months)."
    rows = []
    for n in names:
        p = cache / n
        if not p.exists():
            r = s.get(NOTICES_URL + n, headers=HEADERS, timeout=60)
            r.raise_for_status()
            p.write_text(r.text, encoding="utf-8")
            time.sleep(0.3)
        rec = parse_notice(p.read_text(encoding="utf-8"))
        if rec["created"] and lo < rec["created"] <= hi:
            rows.append(rec)
    df = pd.DataFrame(rows)
    return (df.sort_values("created") if len(df) else df), None


# ---------- charts ----------
def style(fig, height, ytitle=None):
    fig.update_layout(height=height, margin=dict(l=60, r=20, t=30, b=40), plot_bgcolor="white",
                      paper_bgcolor="white", font=dict(family="Calibri, Arial, sans-serif", size=12, color=INK),
                      hovermode="x unified", legend=dict(orientation="h", y=1.08, x=0))
    fig.update_xaxes(showgrid=False, linecolor=GRID, tickformat="%H:%M", hoverformat="%H:%M")
    fig.update_yaxes(gridcolor=GRID, zerolinecolor="#C9D3EA", title=ytitle)
    return fig


def region_lines(fig, df, tcol, ycol, row=None, fmt=",.0f", unit="", show_legend=True):
    for reg in REGIONS:
        d = df[df.REGIONID == reg]
        if d.empty:
            continue
        kw = dict(row=row, col=1) if row else {}
        fig.add_trace(go.Scatter(x=d[tcol], y=d[ycol], name=reg[:-1], legendgroup=reg, showlegend=show_legend,
                                 line=dict(color=COLOR[reg], width=2, dash=DASH[reg]),
                                 hovertemplate=f"{reg[:-1]} %{{y:{fmt}}}{unit}<extra></extra>"), **kw)


def price_chart(price, notices):
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.85, 0.15], vertical_spacing=0.03)
    region_lines(fig, price, "SETTLEMENTDATE", "RRP", row=1, unit=" $/MWh")
    for y, name in ((300, "Spike threshold $300"), (0, "$0")):
        fig.add_hline(y=y, line=dict(color=MUTED, width=1, dash="dot"), row=1, col=1,
                      annotation_text=name, annotation_position="top left", annotation_font_color=MUTED)
    if notices is not None and len(notices):
        n = notices[~notices.type_id.isin(ROUTINE)]
        fig.add_trace(go.Scatter(x=n.created, y=[0] * len(n), mode="markers", name="Market notice",
                                 marker=dict(symbol="line-ns-open", size=14, color=INK, line=dict(width=2)),
                                 customdata=n[["notice_id", "type_id", "title"]].fillna(""),
                                 hovertemplate="%{customdata[1]} #%{customdata[0]}<br>%{customdata[2]}<extra></extra>"),
                      row=2, col=1)
    fig.update_yaxes(visible=False, row=2, col=1)
    lo, hi = price.RRP.min(), price.RRP.max()
    full = [min(lo, 0) * 1.05 - 10, hi * 1.05 + 10]
    zoom = [max(lo, -300) - 20, 600]
    fig.update_layout(updatemenus=[dict(type="buttons", direction="left", x=1, xanchor="right", y=1.16, showactive=True,
                                        buttons=[dict(label="Zoom −$300 to $600", method="relayout", args=[{"yaxis.range": zoom}]),
                                                 dict(label="Full scale", method="relayout", args=[{"yaxis.range": full}])])])
    style(fig, 460, "$/MWh")
    fig.update_yaxes(range=zoom, row=1, col=1)
    fig.update_xaxes(title="NEM time (UTC+10)", row=2, col=1)
    return fig


def forecast_chart(price, pd_price):
    fig = make_subplots(rows=5, cols=1, shared_xaxes=True, vertical_spacing=0.025,
                        subplot_titles=[r[:-1] for r in REGIONS])
    for i, reg in enumerate(REGIONS, 1):
        a = price[price.REGIONID == reg]
        fig.add_trace(go.Scatter(x=a.SETTLEMENTDATE, y=a.RRP, name="Actual (5 min)", legendgroup="a", showlegend=i == 1,
                                 line=dict(color=COLOR[reg], width=2), hovertemplate="Actual %{y:,.0f}<extra></extra>"),
                      row=i, col=1)
        for lead, colr, nm in ((60, "#6B7280", "AEMO 1 h ahead"), (240, "#B4B8C2", "AEMO 4 h ahead")):
            f = pd_price[(pd_price.REGIONID == reg) & (pd_price.LEAD_MIN == lead)].sort_values("DATETIME")
            fig.add_trace(go.Scatter(x=f.DATETIME, y=f.RRP, name=nm, legendgroup=nm, showlegend=i == 1,
                                     line=dict(color=colr, width=2, shape="vh", dash="dash" if lead == 240 else "solid"),
                                     hovertemplate=f"{nm} %{{y:,.0f}}<extra></extra>"), row=i, col=1)
    style(fig, 900, None)
    fig.update_yaxes(title="$/MWh")
    return fig


def small_chart(df, tcol, ycol, ytitle, unit, height=320):
    fig = go.Figure()
    region_lines(fig, df, tcol, ycol, unit=unit)
    return style(fig, height, ytitle)


def interconnector_chart(ic):
    links = sorted(ic.INTERCONNECTORID.unique())
    rows = (len(links) + 1) // 2
    fig = make_subplots(rows=rows, cols=2, shared_xaxes=True, vertical_spacing=0.07, horizontal_spacing=0.08,
                        subplot_titles=links)
    for k, link in enumerate(links):
        r, c = k // 2 + 1, k % 2 + 1
        d = ic[ic.INTERCONNECTORID == link]
        for col, nm, colr, dash in (("EXPORTLIMIT", "Export limit", "#AEB8D9", "dash"),
                                    ("IMPORTLIMIT", "Import limit", "#AEB8D9", "dot"),
                                    ("MWFLOW", "Flow", "#1D2D70", "solid")):
            fig.add_trace(go.Scatter(x=d.SETTLEMENTDATE, y=d[col], name=nm, legendgroup=nm, showlegend=k == 0,
                                     line=dict(color=colr, width=2 if col == "MWFLOW" else 1.5, dash=dash),
                                     hovertemplate=f"{nm} %{{y:,.0f}} MW<extra></extra>"), row=r, col=c)
        bind = d[d.MARGINALVALUE.fillna(0) != 0]
        fig.add_trace(go.Scatter(x=bind.SETTLEMENTDATE, y=bind.MWFLOW, mode="markers", name="Constrained",
                                 legendgroup="bind", showlegend=k == 0, marker=dict(color="#E0245F", size=5),
                                 hovertemplate="Constrained, flow %{y:,.0f} MW<extra></extra>"), row=r, col=c)
    style(fig, 230 * rows, None)
    fig.update_yaxes(title="MW")
    return fig


# ---------- page ----------
def money(v):
    return f"\u2212${abs(v):,.0f}" if v < 0 else f"${v:,.0f}"


def headline(price):
    cells = []
    for reg in REGIONS:
        d = price[price.REGIONID == reg]
        if d.empty:
            continue
        mx, mn = d.loc[d.RRP.idxmax()], d.loc[d.RRP.idxmin()]
        cells.append(f"""<div class="tile" style="border-top:4px solid {COLOR[reg]}">
          <div class="reg">{reg[:-1]}</div>
          <div class="big">{money(mx.RRP)}</div><div class="sm">max at {mx.SETTLEMENTDATE:%H:%M}</div>
          <div class="mid">{money(mn.RRP)}</div><div class="sm">min at {mn.SETTLEMENTDATE:%H:%M}</div>
          <div class="sm"><b>{int((d.RRP > 300).sum())}</b> spike · <b>{int((d.RRP < 0).sum())}</b> negative intervals</div></div>""")
    return '<div class="tiles">' + "".join(cells) + "</div>"


def notices_html(notices, msg):
    if notices is None:
        return f'<p class="note">{html.escape(msg)}</p>'
    if not len(notices):
        return '<p class="note">No notices created in this trading day.</p>'
    routine = notices[notices.type_id.isin(ROUTINE)]
    rest = notices[~notices.type_id.isin(ROUTINE)]
    counts = rest.type_id.value_counts()
    out = [f'<p class="note">{len(notices)} notices: {len(rest)} listed below, {len(routine)} routine '
           f'"prices unchanged" not listed. By type: ' + ", ".join(f"{k} {v}" for k, v in counts.items()) + "</p>",
           "<table><tr><th>Time</th><th>ID</th><th>Type</th><th>Notice</th></tr>"]
    for _, n in rest.iterrows():
        out.append(f"<tr><td>{n.created:%H:%M}</td><td>{html.escape(str(n.notice_id))}</td>"
                   f"<td>{html.escape(str(n.type_id))}</td><td><details><summary>{html.escape(str(n.title or ''))}</summary>"
                   f"<pre>{html.escape(n.text)}</pre></details></td></tr>")
    return "\n".join(out) + "</table>"


CSS = """body{font-family:Calibri,Arial,sans-serif;color:#1A1A2E;margin:0;background:#F2F4F8}
header{background:#1D2D70;color:#fff;padding:18px 32px}header h1{margin:0;font-size:24px;font-weight:600}
header p{margin:4px 0 0;color:#C9D3EA;font-size:14px}main{max-width:1200px;margin:0 auto;padding:16px 24px 48px}
section{background:#fff;border:1px solid #E3E7F1;border-radius:12px;padding:16px 20px;margin-top:16px}
h2{font-size:18px;margin:0 0 4px;color:#1D2D70;font-weight:600}.note{color:#6B7280;font-size:13px;margin:2px 0 8px}
.tiles{display:grid;grid-template-columns:repeat(5,1fr);gap:12px}.tile{background:#fff;border:1px solid #E3E7F1;border-radius:10px;padding:10px 12px}
.reg{font-weight:600;color:#6B7280}.big{font-size:26px;font-weight:600}.mid{font-size:18px;margin-top:4px}.sm{font-size:12px;color:#6B7280}
table{border-collapse:collapse;width:100%;font-size:13px}th,td{border-bottom:1px solid #E3E7F1;padding:6px 8px;text-align:left;vertical-align:top}
th{color:#6B7280;font-weight:600}summary{cursor:pointer}pre{white-space:pre-wrap;font-family:Consolas,monospace;font-size:12px;color:#3A3F55}"""


def build(day_s, out_dir, cache):
    day = datetime.strptime(day_s, "%Y-%m-%d")
    lo, hi = day.replace(hour=4), day.replace(hour=4) + timedelta(days=1)       # trading day (lo, hi]
    print(f"Trading day {day_s}: ({lo:%Y-%m-%d %H:%M}, {hi:%Y-%m-%d %H:%M}] NEM time")

    price = load("dispatchprice", "SETTLEMENTDATE", lo, hi)
    price = price[price.MARKETSUSPENDEDFLAG == 0]
    rs = load("dispatchregionsum", "SETTLEMENTDATE", lo, hi)
    rs["MARGIN"] = rs.AVAILABLEGENERATION - rs.TOTALDEMAND
    ic = load("dispatchinterconnectorres", "SETTLEMENTDATE", lo, hi)
    pdp = load("predispatchprice", "DATETIME", lo, hi)
    pa = load("pdpasaregionsolution", "INTERVAL_DATETIME", lo, hi)
    pa = pa[pa.LEAD_MIN == 60].assign(MW_TO_LOR1=lambda d: d.MAXSPARECAPACITY - d.CALCULATEDLOR1LEVEL)
    notices, msg = load_notices(day, lo, hi, cache)
    print(f"  rows: price {len(price):,}  regionsum {len(rs):,}  interconnectors {len(ic):,}  "
          f"predispatch {len(pdp):,}  pdpasa {len(pa):,}  notices {0 if notices is None else len(notices)}"
          + (f"  ({msg})" if msg else ""))
    if price.empty:
        raise SystemExit("no price rows for this day: check --day and that the parquet covers it")

    figs = [
        ("Spot price, 5 regions", "5-min dispatch price. Ticks underneath: market notices (hover for the title). "
         "Use the buttons to switch between zoom and full scale.", price_chart(price, notices)),
        ("Actual price vs AEMO's forecast", "AEMO predispatch for each half hour, as forecast 1 h and 4 h before. "
         "Where the lines part, AEMO did not see it coming.", forecast_chart(price, pdp)),
        ("Demand", "Total demand per region.", small_chart(rs, "SETTLEMENTDATE", "TOTALDEMAND", "MW", " MW")),
        ("Supply margin", "Available generation minus demand. Low margin is when spikes happen.",
         small_chart(rs, "SETTLEMENTDATE", "MARGIN", "MW", " MW")),
        ("Solar output (large-scale)", "Semi-scheduled solar farms, cleared MW. Rooftop solar shows up as lower demand.",
         small_chart(rs, "SETTLEMENTDATE", "SS_SOLAR_CLEAREDMW", "MW", " MW")),
        ("Wind output", "Semi-scheduled wind farms, cleared MW.",
         small_chart(rs, "SETTLEMENTDATE", "SS_WIND_CLEAREDMW", "MW", " MW")),
        ("Interconnector flows", "Flow vs import / export limits. Pink dots: the link was a binding constraint "
         "(marginal value not zero).", interconnector_chart(ic)),
        ("Reserve: MW above the LOR1 trigger", "PDPASA forecast made 1 h ahead. Below zero = AEMO forecasts a "
         "lack of reserve (LOR1 or worse).", small_chart(pa, "INTERVAL_DATETIME", "MW_TO_LOR1", "MW", " MW")),
    ]
    parts = [f"<header><h1>NEM trading day {day:%A %d %B %Y}</h1>"
             f"<p>04:00 to 04:00 NEM time (AEST, UTC+10) · built {datetime.now():%Y-%m-%d %H:%M}</p></header><main>",
             f"<section><h2>Headline</h2>{headline(price)}</section>"]
    for title, note, fig in figs:
        parts.append(f"<section><h2>{title}</h2><p class='note'>{note}</p>"
                     + fig.to_html(full_html=False, include_plotlyjs=False, config={"displaylogo": False}) + "</section>")
    parts.append(f"<section><h2>Market notices</h2>{notices_html(notices, msg)}</section></main>")

    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"day_{day:%Y%m%d}.html"
    out.write_text("<!DOCTYPE html><html><head><meta charset='utf-8'><title>NEM day " + day_s + "</title>"
                   "<script src='https://cdn.plot.ly/plotly-2.35.2.min.js'></script><style>" + CSS + "</style></head><body>"
                   + "\n".join(parts) + "</body></html>", encoding="utf-8")
    print(f"Written {out}")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--day", default="2026-10-09", help="trading day, YYYY-MM-DD")
    ap.add_argument("--out-dir", default="reports")
    ap.add_argument("--cache", default="data/raw/market_notices_day")
    a = ap.parse_args()
    for d in a.day.split(","):
        build(d.strip(), Path(a.out_dir), Path(a.cache))


if __name__ == "__main__":
    main()
