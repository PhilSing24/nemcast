-- One farm through the day: capacity factor per 5-min interval, and cloud per scan as the average of the farm's
-- 0.1 degree map cell (as on the map), plotted at the time the satellite saw the farm.
WITH f AS (
  SELECT
    toUnixTimestamp64Milli(toDateTime64(settlementdate, 3, 'UTC'))  AS settlement_ms,
    toUnixTimestamp64Milli(toDateTime64(observed_at_nem, 3, 'UTC')) AS observed_ms,
    scan_time_nem, capacity_factor, scada_mw, cloud_prob_pct AS pixel_cloud_pct,
    station_name, reg_mw, region,
    round(floor(lat * 10) / 10 + 0.05, 2) AS cell_lat, round(floor(lon * 10) / 10 + 0.05, 2) AS cell_lon
  FROM nem_feat_farm_cloud
  WHERE duid = {duid:String}
)
SELECT f.settlement_ms, f.observed_ms, f.capacity_factor, f.scada_mw, f.station_name, f.reg_mw, f.region,
  coalesce(toFloat64(g.cloud_prob_pct), toFloat64(f.pixel_cloud_pct)) AS cloud_prob_pct
FROM f
LEFT JOIN (
  SELECT scan_time_nem, cloud_prob_pct FROM nem_feat_map_grid
  WHERE (cell_lat, cell_lon) IN (SELECT any(cell_lat), any(cell_lon) FROM f)
) AS g ON g.scan_time_nem = f.scan_time_nem
ORDER BY f.settlement_ms
SETTINGS join_use_nulls = 1
