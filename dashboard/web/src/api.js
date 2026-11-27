// All data comes from the NEMCast API (dashboard/api). Times are epoch milliseconds of NEM clock time.
const get = async (path, signal) => {
  const r = await fetch(`/api${path}`, { signal });
  if (!r.ok) throw new Error(`${path}: ${r.status} ${(await r.json().catch(() => ({}))).error || ''}`);
  return r.json();
};

export const api = {
  scans: () => get('/scans'),
  trend: () => get('/trend'),
  rooftop: () => get('/map/rooftop'),
  overview: (scan, s) => get(`/overview?scan=${scan}`, s),
  cloud: (scan, s) => get(`/map/cloud?scan=${scan}`, s),
  farms: (scan, s) => get(`/farms?scan=${scan}`, s),
  farm: (duid, s) => get(`/farm/${encodeURIComponent(duid)}`, s),
};

// NEM time is stored as UTC wall-clock, so format with UTC getters.
export const hhmm = (ms) => {
  const d = new Date(ms);
  return `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`;
};
export const dayLabel = (ms) =>
  new Date(ms).toLocaleDateString('en-AU', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
export const fmt = (n, d = 0) =>
  n === null || n === undefined ? '–' : Number(n).toLocaleString('en-AU', { maximumFractionDigits: d, minimumFractionDigits: d });
