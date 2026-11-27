import React, { useMemo } from 'react';
import HighchartsReact from 'highcharts-react-official';
import Highcharts from '../hc.js';
import { C } from '../theme.js';
import { fmt } from '../api.js';

// One farm through the day, both on one 0-100 % axis: capacity factor (output / registered MW) and cloud over the farm.
export default function FarmChart({ series, now, cursor, clock }) {
  const options = useMemo(() => ({
    chart: { height: 250 },
    xAxis: { type: 'datetime', dateTimeLabelFormats: { hour: '%H:%M' },
      plotLines: cursor ? [{ value: cursor, color: '#E6ECF7', width: 1, dashStyle: 'Dash', zIndex: 5 }] : [] },
    yAxis: { min: 0, max: 100, tickInterval: 25 },
    legend: { enabled: true, align: 'left', margin: 6 },
    tooltip: { shared: true, valueSuffix: ' %', xDateFormat: '%H:%M', valueDecimals: 0 },
    plotOptions: { series: { animation: false, marker: { enabled: false } } },
    series: series ? [
      { type: 'area', name: 'Cloud around the farm (10 km average)', data: series.cloud, color: '#C9D6EE', fillOpacity: 0.22, lineWidth: 1, step: 'left' },
      { type: 'line', name: 'Capacity factor (output ÷ registered MW)', data: series.capacity_factor, color: C.amber, lineWidth: 2.4 },
    ] : [],
  }), [series, cursor]);
  return (
    <div className="card">
      <div className="card-head">
        <h2>{series ? `${series.name} (${fmt(series.reg_mw)} MW)` : 'Select a farm'} · cloud vs output</h2>
        <span className="hint">% · click a farm on the map or in the list</span>
      </div>
      <HighchartsReact highcharts={Highcharts} options={options} />
      <div className="farm-now">
        <span>Output at {clock}: <b className="amber">{now ? `${fmt(now.output_mw)} MW` : '–'}</b></span>
        <span>Capacity factor: <b className="amber">{now ? `${fmt(now.capacity_factor_pct)} %` : '–'}</b></span>
        <span>Cloud: <b>{now ? `${fmt(now.cloud_pct)} %` : '–'}</b></span>
      </div>
    </div>
  );
}
