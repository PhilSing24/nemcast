import React, { forwardRef, useImperativeHandle, useMemo, useRef } from 'react';
import HighchartsReact from 'highcharts-react-official';
import topology from '@highcharts/map-collection/countries/au/au-all.topo.json';
import Highcharts from '../hc.js';
import { C } from '../theme.js';
import { fmt } from '../api.js';

// NEM states drawn as land; the rest of Australia is dimmed.
const NEM_STATES = ['au-nsw', 'au-act', 'au-jb', 'au-qld', 'au-vic', 'au-sa', 'au-tas'];
export const REGION_SHAPES = { NSW1: ['au-nsw', 'au-act'], QLD1: ['au-qld'], VIC1: ['au-vic'], SA1: ['au-sa'], TAS1: ['au-tas'] };
const NEM_VIEW = { type: 'MultiPoint', coordinates: [[129, -44.5], [154.5, -10]] };

const MapPanel = forwardRef(function MapPanel({ cloud, rooftop, farms, ranks, layers, selected, onPickFarm }, ref) {
  const chartRef = useRef(null);
  const home = useRef(null); // the initial whole-NEM view, for the reset button

  useImperativeHandle(ref, () => ({
    // Zoom to a region (used by the region table) or back to the whole NEM.
    zoomTo(region) {
      const chart = chartRef.current?.chart;
      if (!chart) return;
      if (!region) {
        const v = home.current;
        if (v) chart.mapView.setView(v.center, v.zoom);
        return;
      }
      const pts = chart.series[0].points.filter((p) => REGION_SHAPES[region].includes(p.options['hc-key']));
      if (pts.length) pts[0].zoomTo();
    },
  }));

  const farmPoints = useMemo(
    () =>
      farms.map((f) => ({
        lon: f.lon, lat: f.lat, id: f.duid, name: f.name, region: f.region, mw: f.reg_mw, cloud: f.cloud_pct, rank: ranks[f.duid],
        marker: {
          symbol: 'circle', // set explicitly: otherwise Highcharts picks the next shape in its list for each series
          radius: 3 + Math.sqrt(f.reg_mw || 0) / 2.6,
          fillColor: `rgba(255,176,32,${(1 - 0.65 * (f.cloud_pct || 0) / 100).toFixed(2)})`,
          lineColor: f.duid === selected ? '#FFFFFF' : '#0A1020',
          lineWidth: f.duid === selected ? 3 : 1,
        },
        // Farms in the "most exposed" list carry their rank, drawn on top.
        dataLabels: ranks[f.duid] ? { enabled: true } : { enabled: false },
        zIndex: ranks[f.duid] ? 2 : 1,
      })),
    [farms, ranks, selected],
  );

  const options = useMemo(
    () => ({
      chart: {
        map: topology, height: 640, backgroundColor: '#08101F', animation: false,
        events: { load() { home.current = { center: [...this.mapView.center], zoom: this.mapView.zoom }; } },
      },
      mapView: { fitToGeometry: NEM_VIEW, padding: 8, projection: { name: 'WebMercator' } },
      mapNavigation: {
        enabled: true, enableMouseWheelZoom: true,
        buttonOptions: { align: 'right', verticalAlign: 'top', theme: { fill: C.panel2, stroke: '#3A4E78', style: { color: C.text } } },
      },
      legend: { enabled: false },
      colorAxis: [
        // 0: rooftop MW per cell (log scale: a few city cells hold most of the capacity)
        { type: 'logarithmic', min: 0.2, max: 300, showInLegend: false,
          stops: [[0, 'rgba(90,26,74,0)'], [0.35, 'rgba(194,48,106,0.55)'], [1, 'rgba(255,92,138,0.95)']] },
        // 1: cloud probability %
        { min: 10, max: 100, showInLegend: false,
          stops: [[0, 'rgba(232,238,249,0)'], [1, 'rgba(232,238,249,0.88)']] },
      ],
      // No fading of the other layers when one is hovered (Highcharts' default "inactive" state).
      plotOptions: { series: { animation: false, states: { inactive: { enabled: false } } } },
      tooltip: { useHTML: false },
      series: [
        {
          type: 'map', name: 'States', joinBy: 'hc-key', enableMouseTracking: false,
          data: NEM_STATES.map((k) => ({ 'hc-key': k, color: C.land })),
          nullColor: C.outside, borderColor: C.landEdge, borderWidth: 1,
        },
        {
          type: 'geoheatmap', name: 'Rooftop solar', visible: layers.rooftop && rooftop.length > 0, colorAxis: 0,
          colsize: 0.1, rowsize: 0.1, keys: ['lon', 'lat', 'value'], data: rooftop.length ? rooftop : [[147, -33, 0.2]],
          interpolation: { enabled: true, blur: 0 }, // blur > 0 enlarges a whole-globe canvas 11x per step and runs out of memory
          tooltip: { pointFormatter() { return `Rooftop solar: <b>${fmt(this.value, 1)} MW</b> in this cell`; } },
        },
        {
          type: 'geoheatmap', name: 'Cloud', visible: layers.cloud && cloud.length > 0, colorAxis: 1,
          colsize: 0.1, rowsize: 0.1, keys: ['lon', 'lat', 'value'], data: cloud.length ? cloud : [[147, -33, 10]],
          interpolation: { enabled: true, blur: 0 }, enableMouseTracking: false,
        },
        // State borders redrawn above the cloud: a dark halo plus a light line, visible on clear and cloudy areas.
        ...[{ color: 'rgba(7,12,24,0.75)', width: 3.2 }, { color: '#9FB3D9', width: 1.1 }].map((b, i) => ({
          type: 'map', name: `Borders ${i}`, joinBy: 'hc-key', enableMouseTracking: false, showInLegend: false,
          data: NEM_STATES.map((k) => ({ 'hc-key': k, color: 'rgba(0,0,0,0)' })), nullColor: 'rgba(0,0,0,0)',
          allAreas: false, borderColor: b.color, borderWidth: b.width, states: { inactive: { opacity: 1 } },
        })),
        {
          type: 'mappoint', name: 'Solar farms', visible: layers.farms, colorAxis: false, data: farmPoints, marker: { symbol: 'circle' },
          cursor: 'pointer', stickyTracking: false,
          dataLabels: { enabled: false, format: '{point.rank}', allowOverlap: true, crop: false, overflow: 'allow',
            style: { color: '#070C18', fontSize: '11px', fontWeight: '700', textOutline: '2px #FFB020' }, y: 0, verticalAlign: 'middle' },
          tooltip: { headerFormat: '', pointFormatter() { return `${this.rank ? `#${this.rank} most exposed · ` : ''}<b>${this.name}</b> · ${this.region}<br/>${fmt(this.mw)} MW · cloud ${fmt(this.cloud)} % (10 km average)`; } },
          point: { events: { click() { onPickFarm(this.id); } } },
        },
      ],
    }),
    // Rebuild only when data or layers change; the chart updates in place.
    [cloud, rooftop, farmPoints, layers, onPickFarm],
  );

  return <HighchartsReact highcharts={Highcharts} constructorType="mapChart" options={options} ref={chartRef} />;
});

export default MapPanel;
