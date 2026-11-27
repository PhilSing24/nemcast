import React, { useMemo } from 'react';
import HighchartsReact from 'highcharts-react-official';
import Highcharts from '../hc.js';
import { C, REGION_COLORS } from '../theme.js';

// % of capacity under cloud through the day; each region plotted at the time the satellite saw it.
export default function TrendChart({ trend, cursor }) {
  const options = useMemo(() => ({
    chart: { type: 'line', height: 280 },
    xAxis: { type: 'datetime', dateTimeLabelFormats: { hour: '%H:%M' },
      plotLines: cursor ? [{ value: cursor, color: C.amber, width: 1.5, zIndex: 5 }] : [] },
    yAxis: { min: 0, max: 100, tickInterval: 25, labels: { format: '{value}' } },
    legend: { enabled: true, align: 'left', margin: 6, symbolWidth: 14 },
    tooltip: { shared: true, valueSuffix: ' %', xDateFormat: '%H:%M', valueDecimals: 0 },
    plotOptions: { series: { animation: false, marker: { enabled: false }, states: { inactive: { opacity: 0.4 } } } },
    series: trend
      ? trend.regions.map((r) => ({ name: r.region, data: r.points, color: REGION_COLORS[r.region], lineWidth: 1.6 }))
          .concat([{ name: 'NEM', data: trend.nem, color: C.amber, lineWidth: 3, zIndex: 3 }])
      : [],
  }), [trend, cursor]);
  return <HighchartsReact highcharts={Highcharts} options={options} />;
}
