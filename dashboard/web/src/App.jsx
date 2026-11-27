import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { rankFarms } from './rank.js';
import { api, dayLabel, hhmm } from './api.js';
import MapPanel from './components/MapPanel.jsx';
import TimePicker from './components/TimePicker.jsx';
import FarmList from './components/FarmList.jsx';
import Kpis from './components/Kpis.jsx';
import TrendChart from './components/TrendChart.jsx';
import RegionTable from './components/RegionTable.jsx';
import FarmChart from './components/FarmChart.jsx';

// Small icon per tab button (the NEMCast mark itself never changes).
function TabIcon({ name }) {
  const p = { width: 16, height: 16, viewBox: '0 0 16 16', fill: 'none', stroke: 'currentColor', strokeWidth: 1.6, strokeLinecap: 'round', strokeLinejoin: 'round', 'aria-hidden': true };
  // ML prediction: a chip with a small chart inside.
  if (name === 'prediction') return <svg {...p}><rect x="4" y="4" width="8" height="8" rx="1.5" /><path d="M6 10l1.5-1.8 1.2 1 1.5-2.4" /><path d="M6 1.5V4M10 1.5V4M6 12v2.5M10 12v2.5M1.5 6H4M1.5 10H4M12 6h2.5M12 10h2.5" /></svg>;
  // Spot prices: a jagged real-time line on axes, ending in a dot.
  if (name === 'spot') return <svg {...p}><path d="M1.5 1.5v13h13" /><path d="M3.5 11.5 6 7.5l2 3 2.5-5 2 2.5" /><circle cx="13" cy="4" r="1.3" fill="currentColor" stroke="none" /></svg>;
  // Futures prices: a forward curve, dots on each contract, dashed down to the axis.
  if (name === 'futures') return <svg {...p}><path d="M1.5 1.5v13h13" /><path d="M4 11l3.5-2.5L13 4.5" /><path d="M7.5 8.5v5M13 4.5v9" strokeDasharray="1.2 1.6" strokeWidth="1.2" /><circle cx="4" cy="11" r="1.2" fill="currentColor" stroke="none" /><circle cx="7.5" cy="8.5" r="1.2" fill="currentColor" stroke="none" /><circle cx="13" cy="4.5" r="1.3" fill="currentColor" stroke="none" /></svg>;
  if (name === 'notices') return <svg {...p}><path d="M4 11V7a4 4 0 0 1 8 0v4l1.2 1.5H2.8z" /><path d="M6.5 14h3" /></svg>;
  return <svg {...p}><circle cx="6" cy="6" r="2.4" /><path d="M6 1.2v1M6 9.8v1M1.2 6h1M2.6 2.6l.7.7M9.4 2.6l-.7.7" /><path d="M7 13.8h5.2a2.4 2.4 0 0 0 .2-4.8 3.2 3.2 0 0 0-6 .9A2 2 0 0 0 7 13.8z" fill="currentColor" fillOpacity=".15" /></svg>;
}

const START_AT = 13 * 60; // open on the scan nearest 13:00
const minutesOf = (ms) => { const d = new Date(ms); return d.getUTCHours() * 60 + d.getUTCMinutes(); };

export default function App() {
  const [scans, setScans] = useState([]);
  const [index, setIndex] = useState(0);
  const [trend, setTrend] = useState(null);
  const [rooftop, setRooftop] = useState([]);
  const [overview, setOverview] = useState(null);
  const [cloud, setCloud] = useState([]);
  const [farms, setFarms] = useState([]);
  const [farmRegion, setFarmRegion] = useState('ALL');
  const [selected, setSelected] = useState(null);
  const [farmSeries, setFarmSeries] = useState(null);
  const [layers, setLayers] = useState({ rooftop: true, farms: true, cloud: true });
  const [error, setError] = useState(null);
  const map = useRef(null);

  // Things that do not depend on the selected time: scan list, trend, rooftop layer.
  useEffect(() => {
    Promise.all([api.scans(), api.trend(), api.rooftop()])
      .then(([s, t, r]) => {
        setScans(s); setTrend(t); setRooftop(r);
        const best = s.reduce((b, x, i) => (Math.abs(minutesOf(x.scan) - START_AT) < Math.abs(minutesOf(s[b].scan) - START_AT) ? i : b), 0);
        setIndex(best);
      })
      .catch((e) => setError(e.message));
  }, []);

  // Everything that follows the selected scan. Only the latest request wins.
  const scan = scans[index];
  useEffect(() => {
    if (!scan) return;
    const ctl = new AbortController();
    Promise.all([api.overview(scan.scan, ctl.signal), api.cloud(scan.scan, ctl.signal), api.farms(scan.scan, ctl.signal)])
      .then(([o, c, f]) => {
        setOverview(o); setCloud(c); setFarms(f);
        setSelected((cur) => cur ?? (f.find((x) => x.duid === 'DARLSF1') || [...f].sort((a, b) => b.exposed_mw - a.exposed_mw)[0])?.duid ?? null);
      })
      .catch((e) => e.name !== 'AbortError' && setError(e.message));
    return () => ctl.abort();
  }, [scan]);

  // The selected farm's day.
  useEffect(() => {
    if (!selected) return;
    const ctl = new AbortController();
    api.farm(selected, ctl.signal).then(setFarmSeries).catch((e) => e.name !== 'AbortError' && setError(e.message));
    return () => ctl.abort();
  }, [selected]);

  const toggle = (k) => setLayers((l) => ({ ...l, [k]: !l[k] }));
  const onPickFarm = useCallback((duid) => setSelected(duid), []);
  const clock = scan ? hhmm(scan.scan) : '–';
  const farmNow = farms.find((f) => f.duid === selected);
  const ranked = useMemo(() => rankFarms(farms, farmRegion), [farms, farmRegion]);
  const ranks = useMemo(() => Object.fromEntries(ranked.map((f, i) => [f.duid, i + 1])), [ranked]);

  return (
    <div className="page">
      <header>
        <div className="brand">
          {/* Fixed NEMCast mark: the same on every tab. */}
          <svg width="26" height="26" viewBox="0 0 26 26" aria-hidden="true"><rect x="1" y="1" width="24" height="24" rx="7" fill="#FFB020" /><path d="M14.5 4.5 8 14.2h4.6l-1.4 7.3 6.6-9.9h-4.7z" fill="#070C18" /></svg>
          <span className="product">NEMCast</span>
          <span className="by">by</span>
          <img className="maker" src="/easydata-logo.png" alt="Easydata.ai" />
          <nav aria-label="Sections">
            <a><TabIcon name="prediction" />Model prediction</a>
            <i className="sep" aria-hidden="true" />
            <a><TabIcon name="spot" />Spot prices</a>
            <a><TabIcon name="futures" />Futures prices</a>
            <a><TabIcon name="notices" />Market notices</a>
            <i className="sep" aria-hidden="true" />
            <a aria-current="page"><TabIcon name="solar" />Solar &amp; cloud</a>
          </nav>
        </div>
        <div className="showing"><span className="label">Showing</span><b>{scan ? `${dayLabel(scan.scan)} · ${clock}` : '…'}</b><span className="muted">NEM time</span></div>
      </header>

      {error && <div className="error">Could not load data: {error}. Is the API running and ClickHouse reachable?</div>}

      <main>
        <section className="left">
          <div className="card flush">
            <div className="map-head">
              <span className="hint">Scroll or use +/− to zoom, drag to pan · click a region in the table to jump to it</span>
              <div className="layers" role="group" aria-label="Layers">
                <label><input type="checkbox" checked={layers.rooftop} onChange={() => toggle('rooftop')} /><i className="dot pink" />Rooftop solar</label>
                <label><input type="checkbox" checked={layers.farms} onChange={() => toggle('farms')} /><i className="dot amber" />Solar farms</label>
                <label><input type="checkbox" checked={layers.cloud} onChange={() => toggle('cloud')} /><i className="dot white" />Cloud</label>
                <button type="button" className="ghost" onClick={() => map.current?.zoomTo(null)}>Whole NEM</button>
              </div>
            </div>
            <div className="map-wrap">
              <MapPanel ref={map} cloud={cloud} rooftop={rooftop} farms={farms} ranks={ranks} layers={layers} selected={selected} onPickFarm={onPickFarm} />
              <div className="map-legend">
                <div><span className="w70">Farm</span><i className="dot amber sm" /><i className="dot amber" /><span>size = MW · faded = under cloud</span></div>
                <div><span className="w70">Rooftop</span><i className="ramp pink" /><span>MW per 0.1° cell</span></div>
                <div><span className="w70">Cloud</span><i className="ramp white" /><span>10–100 %</span></div>
              </div>
            </div>
            <TimePicker scans={scans} index={index} onChange={setIndex} />
          </div>
          <FarmList ranked={ranked} region={farmRegion} onRegion={setFarmRegion} selected={selected} onPick={setSelected} clock={clock} />
        </section>

        <aside className="right">
          <div className="title-row"><h1>Whole NEM</h1><span className="hint">Capacity: CER rooftop + AEMO farms, Sep 2026 · cloud: Himawari-9</span></div>
          <Kpis nem={overview?.nem} />
          <div className="card">
            <div className="card-head"><h2>Share of capacity under cloud, through the day</h2><span className="hint">%</span></div>
            <TrendChart trend={trend} cursor={scan?.observed} />
          </div>
          <RegionTable overview={overview} clock={clock} onPick={(r) => map.current?.zoomTo(r)} />
          <FarmChart series={farmSeries} now={farmNow} cursor={scan?.observed} clock={clock} />
        </aside>
      </main>
    </div>
  );
}
