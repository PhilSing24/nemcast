// Highcharts setup: Maps build + geoheatmap (gridded cloud and rooftop layers) + a dark theme.
import Highcharts from 'highcharts/highmaps';
import 'highcharts/modules/geoheatmap';
import { C } from './theme.js';

Highcharts.setOptions({
  chart: { backgroundColor: 'transparent', style: { fontFamily: 'Inter, system-ui, sans-serif' }, spacing: [8, 8, 8, 8] },
  title: { text: undefined },
  credits: { enabled: false },
  time: { timezone: 'UTC' }, // NEM clock time is stored as UTC wall-clock
  colors: [C.amber],
  legend: { itemStyle: { color: C.text, fontWeight: '400', fontSize: '12px' }, itemHoverStyle: { color: '#fff' } },
  tooltip: { backgroundColor: '#0E1628', borderColor: C.border, style: { color: C.text, fontSize: '12px' } },
  xAxis: { lineColor: C.border, tickColor: C.border, labels: { style: { color: C.muted, fontSize: '11px' } }, gridLineColor: C.grid },
  yAxis: { gridLineColor: C.grid, labels: { style: { color: C.muted, fontSize: '11px' } }, title: { text: undefined } },
  accessibility: { enabled: false },
});

export default Highcharts;
