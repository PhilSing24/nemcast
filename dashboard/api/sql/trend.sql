-- Share of capacity under cloud through the day, per region, plotted at the time the satellite saw the region.
SELECT
  region,
  toUnixTimestamp64Milli(toDateTime64(observed_at_nem, 3, 'UTC')) AS observed_ms,
  toUnixTimestamp64Milli(toDateTime64(scan_time_nem, 3, 'UTC'))   AS scan_ms,
  rooftop_mw + farm_mw AS installed_mw,
  rooftop_mw_cloud + farm_mw_cloud AS mw_under_cloud,
  pct_capacity_under_cloud
FROM nem_feat_region_exposure
ORDER BY region, scan_time_nem
