SELECT
  c.scan_time_nem AS scan_time_nem,
  pc.cell_lat AS cell_lat,
  pc.cell_lon AS cell_lon,
  max(pc.region) AS region,
  round(avg(c.cloud_prob_pct), 1) AS cloud_prob_pct,
  round(sum(pc.rooftop_kw) / 1000, 2) AS rooftop_mw,
  round(sum(pc.farm_mw), 2) AS farm_mw,
  round(sum((pc.rooftop_kw / 1000 + pc.farm_mw) * c.cloud_prob_pct / 100), 2) AS mw_under_cloud,
  count() AS pixels
FROM Cloud AS c
INNER JOIN Pixel_Cell AS pc ON c.pixel_id = pc.pixel_id
GROUP BY scan_time_nem, cell_lat, cell_lon
ORDER BY scan_time_nem, cell_lat, cell_lon
