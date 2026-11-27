import React from 'react';
import { fmt } from '../api.js';
import { REGIONS } from '../theme.js';

// Most exposed farms at the selected scan, ranked by registered MW x cloud %.
export default function FarmList({ ranked, region, onRegion, selected, onPick, clock }) {
  return (
    <div className="card flush">
      <div className="card-head">
        <h2>Most exposed farms at {clock}</h2>
        <label className="inline">Region
          <select value={region} onChange={(e) => onRegion(e.target.value)} aria-label="Filter farms by region">
            <option value="ALL">All 5 regions</option>
            {REGIONS.map((r) => <option key={r} value={r}>{r}</option>)}
          </select>
        </label>
      </div>
      <p className="hint">MW × cloud (10 km average) · ties: lowest output first · numbers match the map</p>
      <div className="farm-cols" aria-hidden="true"><span /><span>Farm</span><span>Exposed</span><span>Output now</span><span>Cloud</span></div>
      {ranked.map((f, i) => (
        <button type="button" key={f.duid} className={`farm-row${f.duid === selected ? ' on' : ''}`} onClick={() => onPick(f.duid)}>
          <span className="muted num">{i + 1}</span>
          <span>{f.name} <span className="muted">· {f.region} · {fmt(f.reg_mw)} MW</span></span>
          <span className="num amber">{fmt(f.exposed_mw)} MW</span>
          <span className="out" title="output as % of registered MW">
            <span className="bar"><span style={{ width: `${Math.min(100, f.capacity_factor_pct ?? 0)}%` }} /></span>
            <span className="num">{fmt(f.capacity_factor_pct)} %</span>
          </span>
          <span className="num muted" title={`farm pixel: ${fmt(f.pixel_cloud_pct)} %`}>{fmt(f.cloud_pct)} %</span>
        </button>
      ))}
      {!ranked.length && <p className="hint">No farms in this region.</p>}
    </div>
  );
}
