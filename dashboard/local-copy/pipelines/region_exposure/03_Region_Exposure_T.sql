SELECT
  r.scan_time_nem AS scan_time_nem,
  r.region AS region,
  r.rooftop_mw AS rooftop_mw,
  r.farm_mw AS farm_mw,
  r.rooftop_mw_cloud AS rooftop_mw_cloud,
  r.farm_mw_cloud AS farm_mw_cloud,
  r.mw_cloudy_over_50pct AS mw_cloudy_over_50pct,
  r.pct_capacity_under_cloud AS pct_capacity_under_cloud,
  r.pixels AS pixels,
  toDateTime(s.scan_start_nem,'UTC') AS scan_start_nem,
  toDateTime(s.scan_end_nem,'UTC') AS scan_end_nem,
  addSeconds(toDateTime(s.scan_start_nem,'UTC'),
    toInt64(t.row_frac * dateDiff('second', toDateTime(s.scan_start_nem,'UTC'), toDateTime(s.scan_end_nem,'UTC')))) AS observed_at_nem,
  toDateTime(s.created_at_nem,'UTC') AS created_at_nem,
  toDateTime(s.available_at_nem,'UTC') AS available_at_nem
FROM Region_Exposure AS r
INNER JOIN Scans AS s ON toDateTime(r.scan_time_nem,'UTC') = toDateTime(s.scan_time_nem,'UTC')
INNER JOIN Region_Time AS t ON r.region = t.region
