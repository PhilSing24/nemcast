import React from 'react';
import { hhmm } from '../api.js';

// Pick one satellite scan of the day. Every panel follows the selected scan.
export default function TimePicker({ scans, index, onChange }) {
  if (!scans.length) return null;
  const first = scans[0].scan, last = scans[scans.length - 1].scan;
  // Labels on whole hours, placed where they fall on the slider.
  const H = 3600e3, ticks = [];
  for (let t = Math.ceil(first / (3 * H)) * 3 * H; t <= last; t += 3 * H) ticks.push({ t, at: (100 * (t - first)) / (last - first) });
  const step = (d) => onChange(Math.max(0, Math.min(scans.length - 1, index + d)));
  return (
    <div className="timepicker">
      <div className="stepper">
        <button type="button" onClick={() => step(-1)} aria-label="Previous scan" disabled={index === 0}>−10</button>
        <span className="clock">{hhmm(scans[index].scan)}</span>
        <button type="button" onClick={() => step(1)} aria-label="Next scan" disabled={index === scans.length - 1}>+10</button>
      </div>
      <label className="slider">
        <span>Pick a time · one satellite scan every 10 min</span>
        <input type="range" min={0} max={scans.length - 1} value={index} onChange={(e) => onChange(Number(e.target.value))} aria-label="Scan time" />
        <span className="ticks">{ticks.map(({ t, at }) => <span key={t} style={{ left: `${at}%` }}>{hhmm(t)}</span>)}</span>
      </label>
    </div>
  );
}
