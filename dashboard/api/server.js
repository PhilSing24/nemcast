// NEMCast Solar & cloud API: runs the SQL in ./sql against ClickHouse and returns JSON.
// The SQL is the contract with the dashboard; this file only passes parameters and shapes the answer.
import { createClient } from '@clickhouse/client';
import express from 'express';
import { readFileSync, existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import dotenv from 'dotenv';

const here = dirname(fileURLToPath(import.meta.url));
dotenv.config({ path: join(here, '..', '.env') });

const ch = createClient({
  url: `${process.env.CLICKHOUSE_SECURE === '1' ? 'https' : 'http'}://${process.env.CLICKHOUSE_HOST || 'localhost'}:${process.env.CLICKHOUSE_PORT || 8124}`,
  username: process.env.CLICKHOUSE_USER || 'nemcast',
  password: process.env.CLICKHOUSE_PASSWORD || '',
  database: process.env.CLICKHOUSE_DATABASE || 'nemcast',
  request_timeout: 60_000,
});

const sql = (name) => readFileSync(join(here, 'sql', `${name}.sql`), 'utf8');
const rows = async (name, query_params = {}) =>
  (await ch.query({ query: sql(name), query_params, format: 'JSONEachRow' })).json();

const REGIONS = ['NSW1', 'QLD1', 'VIC1', 'SA1', 'TAS1'];
const num = (v) => (v === null || v === undefined ? null : Number(v));
const round = (v, d = 1) => (v === null ? null : Math.round(v * 10 ** d) / 10 ** d);
const scanParam = (req) => {
  const v = Number(req.query.scan);
  if (!Number.isFinite(v)) throw Object.assign(new Error('scan (epoch ms) is required'), { status: 400 });
  return v;
};

const app = express();
const router = express.Router();
// Express 4 does not catch errors from async handlers: route them to the error handler.
const api = Object.fromEntries(['get'].map((m) => [m, (path, fn) => router[m](path, (req, res, next) => Promise.resolve(fn(req, res, next)).catch(next))]));

// Time picker: every scan of the day.
api.get('/scans', async (_req, res) => {
  const r = await rows('scans');
  res.json(r.map((x) => ({ scan: num(x.scan_ms), observed: num(x.observed_ms), available: num(x.available_ms) })));
});

// KPI cards + region table at one scan, with the change versus one hour earlier.
api.get('/overview', async (req, res) => {
  const scan = scanParam(req);
  const r = await rows('overview', { scan_ms: scan });
  const at = (ms) => r.filter((x) => num(x.scan_ms) === ms);
  const now = at(scan);
  const prevMs = Math.max(...r.map((x) => num(x.scan_ms)).filter((ms) => ms < scan), -Infinity);
  const total = (set) => {
    const roof = set.reduce((a, x) => a + num(x.rooftop_mw), 0);
    const farm = set.reduce((a, x) => a + num(x.farm_mw), 0);
    const under = set.reduce((a, x) => a + num(x.mw_under_cloud), 0);
    return { rooftop_mw: round(roof), farm_mw: round(farm), installed_mw: round(roof + farm), mw_under_cloud: round(under), pct_under_cloud: roof + farm ? round((100 * under) / (roof + farm)) : null };
  };
  const nem = total(now);
  const prev = Number.isFinite(prevMs) ? total(at(prevMs)) : null;
  res.json({
    scan,
    nem: { ...nem, change_1h_pts: prev ? round(nem.pct_under_cloud - prev.pct_under_cloud) : null },
    regions: REGIONS.map((code) => {
      const x = now.find((y) => y.region === code);
      return x ? { region: code, installed_mw: round(num(x.rooftop_mw) + num(x.farm_mw)), mw_under_cloud: round(num(x.mw_under_cloud)), pct_under_cloud: round(num(x.pct_capacity_under_cloud)) } : { region: code, installed_mw: null, mw_under_cloud: null, pct_under_cloud: null };
    }),
  });
});

// Trend: % of capacity under cloud through the day, per region and for the whole NEM.
api.get('/trend', async (_req, res) => {
  const r = await rows('trend');
  const series = REGIONS.map((code) => ({
    region: code,
    points: r.filter((x) => x.region === code).map((x) => [num(x.observed_ms), round(num(x.pct_capacity_under_cloud))]),
  }));
  const byScan = new Map();
  for (const x of r) {
    const k = num(x.scan_ms);
    const s = byScan.get(k) || { t: Infinity, inst: 0, under: 0 };
    s.t = Math.min(s.t, num(x.observed_ms)); s.inst += num(x.installed_mw); s.under += num(x.mw_under_cloud);
    byScan.set(k, s);
  }
  const nem = [...byScan.values()].sort((a, b) => a.t - b.t).map((s) => [s.t, round((100 * s.under) / s.inst)]);
  res.json({ regions: series, nem });
});

// Map layers. Cloud changes with the scan; rooftop capacity does not.
api.get('/map/cloud', async (req, res) => {
  const r = await rows('map_cloud', { scan_ms: scanParam(req), min_cloud: Number(req.query.min ?? 10) });
  res.json(r.map((x) => [num(x.cell_lon), num(x.cell_lat), num(x.cloud_prob_pct)]));
});
api.get('/map/rooftop', async (req, res) => {
  const r = await rows('map_rooftop', { min_mw: Number(req.query.min ?? 0.2) });
  res.json(r.map((x) => [num(x.cell_lon), num(x.cell_lat), num(x.rooftop_mw)]));
});

// All farms at one scan (map dots + "most exposed" list; the dashboard sorts and filters).
api.get('/farms', async (req, res) => {
  const r = await rows('farms', { scan_ms: scanParam(req) });
  res.json(r.map((x) => {
    const mw = num(x.reg_mw), cloud = num(x.cloud_prob_pct);
    return { duid: x.duid, name: x.station_name, region: x.region, reg_mw: mw, lat: num(x.lat), lon: num(x.lon),
      cloud_pct: round(cloud), pixel_cloud_pct: num(x.pixel_cloud_pct), exposed_mw: round((mw * cloud) / 100), output_mw: round(num(x.scada_mw)), capacity_factor_pct: round(100 * num(x.capacity_factor)) };
  }));
});

// One farm through the day: capacity factor (%) per 5 min, cloud (%) per scan.
api.get('/farm/:duid', async (req, res) => {
  const r = await rows('farm_series', { duid: req.params.duid });
  if (!r.length) return res.status(404).json({ error: 'unknown farm' });
  const cloud = new Map();
  for (const x of r) cloud.set(num(x.observed_ms), num(x.cloud_prob_pct));
  res.json({
    duid: req.params.duid, name: r[0].station_name, region: r[0].region, reg_mw: num(r[0].reg_mw), cloud_source: '0.1 degree cell average',
    capacity_factor: r.map((x) => [num(x.settlement_ms), round(100 * num(x.capacity_factor))]),
    output_mw: r.map((x) => [num(x.settlement_ms), round(num(x.scada_mw))]),
    cloud: [...cloud.entries()].sort((a, b) => a[0] - b[0]),
  });
});

api.get('/health', async (_req, res) => res.json({ ok: (await ch.ping()).success }));

app.use('/api', router);

// In production the built dashboard is served from the same port.
const web = join(here, '..', 'web', 'dist');
if (existsSync(web)) {
  app.use(express.static(web));
  app.get(/^(?!\/api).*/, (_req, res) => res.sendFile(join(web, 'index.html')));
}

app.use((err, _req, res, _next) => {
  console.error(err.message);
  res.status(err.status || 500).json({ error: err.message });
});

const port = Number(process.env.API_PORT || 8787);
app.listen(port, () => console.log(`NEMCast API on http://localhost:${port}/api`));
