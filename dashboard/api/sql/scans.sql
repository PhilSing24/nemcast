-- Scans of the day, for the time picker. One row per satellite scan.
SELECT
  toUnixTimestamp64Milli(toDateTime64(scan_time_nem, 3, 'UTC'))      AS scan_ms,
  toUnixTimestamp64Milli(toDateTime64(min(observed_at_nem), 3, 'UTC')) AS observed_ms,
  toUnixTimestamp64Milli(toDateTime64(max(available_at_nem), 3, 'UTC')) AS available_ms
FROM nem_feat_region_exposure
GROUP BY scan_time_nem
ORDER BY scan_time_nem
