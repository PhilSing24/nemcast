import React from 'react';
import { fmt } from '../api.js';

export default function RegionTable({ overview, clock, onPick }) {
  if (!overview) return null;
  const { regions, nem } = overview;
  return (
    <div className="card">
      <div className="card-head"><h2>Regions at {clock}</h2><span className="hint">click a region to zoom the map</span></div>
      <table className="regions">
        <thead><tr><th>Region</th><th>Installed MW</th><th>Under cloud MW</th><th>Under cloud %</th></tr></thead>
        <tbody>
          {regions.map((r) => (
            <tr key={r.region} onClick={() => onPick(r.region)} tabIndex={0} onKeyDown={(e) => e.key === 'Enter' && onPick(r.region)}>
              <td className="strong">{r.region}</td><td>{fmt(r.installed_mw)}</td><td className="amber strong">{fmt(r.mw_under_cloud)}</td><td>{fmt(r.pct_under_cloud)} %</td>
            </tr>
          ))}
        </tbody>
        <tfoot><tr><td>NEM</td><td>{fmt(nem.installed_mw)}</td><td className="amber">{fmt(nem.mw_under_cloud)}</td><td>{fmt(nem.pct_under_cloud)} %</td></tr></tfoot>
      </table>
    </div>
  );
}
