SELECT
  c.scan_time_nem AS scan_time_nem,
  g.nem_region AS region,
  round(sum(toFloat64(g.rooftop_kw)) / 1000, 1) AS rooftop_mw,
  round(sum(toFloat64(g.farm_mw)), 1) AS farm_mw,
  round(sum(toFloat64(g.rooftop_kw) / 1000 * c.cloud_prob_pct / 100), 1) AS rooftop_mw_cloud,
  round(sum(toFloat64(g.farm_mw) * c.cloud_prob_pct / 100), 1) AS farm_mw_cloud,
  round(coalesce(sumIf(toFloat64(g.rooftop_kw) / 1000 + toFloat64(g.farm_mw), c.cloud_prob_pct >= 50), 0), 1) AS mw_cloudy_over_50pct,
  round(100 * (rooftop_mw_cloud + farm_mw_cloud) / nullIf(rooftop_mw + farm_mw, 0), 1) AS pct_capacity_under_cloud,
  count() AS pixels
FROM Cloud AS c
INNER JOIN Capacity AS g ON c.pixel_id = g.pixel_id
GROUP BY scan_time_nem, region
ORDER BY scan_time_nem, region
