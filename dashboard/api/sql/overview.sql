-- KPIs and region table at the selected scan, plus the scan one hour earlier for the change.
SELECT
  region,
  toUnixTimestamp64Milli(toDateTime64(scan_time_nem, 3, 'UTC')) AS scan_ms,
  rooftop_mw, farm_mw,
  rooftop_mw_cloud + farm_mw_cloud AS mw_under_cloud,
  pct_capacity_under_cloud
FROM nem_feat_region_exposure
WHERE scan_time_nem IN (
  fromUnixTimestamp64Milli({scan_ms:Int64}, 'UTC'),
  (SELECT max(scan_time_nem) FROM nem_feat_region_exposure
   WHERE scan_time_nem <= fromUnixTimestamp64Milli({scan_ms:Int64}, 'UTC') - INTERVAL 1 HOUR))
ORDER BY scan_time_nem, region
