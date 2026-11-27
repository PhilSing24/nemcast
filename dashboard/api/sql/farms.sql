-- Every farm at the selected scan: location, size, output in the latest 5-min interval that uses this scan,
-- and cloud. Cloud is the average of the farm's 0.1 degree map cell (~20 pixels, ~10 km), the same value the
-- map draws there; the single pixel under the farm is nearly always 0 or 100 % and is kept as pixel_cloud_pct.
WITH f AS (
  SELECT
    duid, any(station_name) AS station_name, any(region) AS region, any(reg_mw) AS reg_mw,
    any(lat) AS lat, any(lon) AS lon,
    any(cloud_prob_pct) AS pixel_cloud_pct,
    argMax(scada_mw, settlementdate) AS scada_mw,
    argMax(capacity_factor, settlementdate) AS capacity_factor
  FROM nem_feat_farm_cloud
  WHERE scan_time_nem = fromUnixTimestamp64Milli({scan_ms:Int64}, 'UTC')
  GROUP BY duid
),
g AS (
  SELECT cell_lat, cell_lon, cloud_prob_pct
  FROM nem_feat_map_grid
  WHERE scan_time_nem = fromUnixTimestamp64Milli({scan_ms:Int64}, 'UTC')
)
SELECT f.*, coalesce(toFloat64(g.cloud_prob_pct), toFloat64(f.pixel_cloud_pct)) AS cloud_prob_pct
FROM f
LEFT JOIN g ON g.cell_lat = round(floor(f.lat * 10) / 10 + 0.05, 2) AND g.cell_lon = round(floor(f.lon * 10) / 10 + 0.05, 2)
SETTINGS join_use_nulls = 1
