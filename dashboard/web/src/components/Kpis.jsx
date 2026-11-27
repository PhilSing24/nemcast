import React from 'react';
import { fmt } from '../api.js';

export default function Kpis({ nem }) {
  if (!nem) return <div className="kpis" />;
  const d = nem.change_1h_pts;
  return (
    <div className="kpis">
      <div className="kpi"><span className="label">Installed solar</span><span className="value">{fmt(nem.installed_mw)} <small>MW</small></span><span className="sub">rooftop {fmt(nem.rooftop_mw)} · farms {fmt(nem.farm_mw)}</span></div>
      <div className="kpi"><span className="label">Under cloud now</span><span className="value cloudy">{fmt(nem.pct_under_cloud)} <small>%</small></span><span className="sub">of capacity, cloud-weighted</span></div>
      <div className="kpi"><span className="label">MW under cloud</span><span className="value amber">{fmt(nem.mw_under_cloud)}</span><span className="sub">rooftop + farms</span></div>
      <div className="kpi"><span className="label">Last hour</span>
        <span className={`value ${d > 0 ? 'cloudy' : 'clear'}`}>{d === null ? '–' : `${d > 0 ? '+' : ''}${fmt(d)}`} <small>pts</small></span>
        <span className="sub">{d === null ? 'no earlier scan' : d > 0 ? 'cloud building' : 'clearing'}</span></div>
    </div>
  );
}
