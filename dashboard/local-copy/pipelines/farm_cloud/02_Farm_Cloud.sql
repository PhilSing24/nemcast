SELECT f.duid AS duid, f.station_name AS station_name, f.region AS region, f.reg_mw AS reg_mw,
  f.lat AS lat, f.lon AS lon, f.view_zenith_deg AS view_zenith_deg,
  x.scan_time_nem AS scan_time_nem,
  addSeconds(toDateTime(s.scan_start_nem,'UTC'),
    toInt64(f.row_frac * dateDiff('second', toDateTime(s.scan_start_nem,'UTC'), toDateTime(s.scan_end_nem,'UTC')))) AS observed_at_nem,
  toDateTime(s.available_at_nem,'UTC') AS available_at_nem,
  x.cloud_prob_pct AS cloud_prob_pct,
  x.cloud_prob_par2km AS cloud_prob_par2km
FROM (
  SELECT m.duid AS duid, toDateTime(c.scan_time_nem,'UTC') AS scan_time_nem,
    maxIf(c.cloud_prob_pct, c.pixel_id = m.own_pixel_id) AS cloud_prob_pct,
    maxIf(c.cloud_prob_pct, c.pixel_id = m.par_pixel_id) AS cloud_prob_par2km
  FROM Cloud AS c
  INNER JOIN (SELECT duid, own_pixel_id, par_pixel_id,
                     arrayJoin([own_pixel_id, par_pixel_id]) AS pixel_id
              FROM Farm_Pix) AS m
  ON c.pixel_id = m.pixel_id
  GROUP BY m.duid, scan_time_nem) AS x
INNER JOIN Farm_Pix AS f ON x.duid = f.duid
INNER JOIN Scans AS s ON x.scan_time_nem = toDateTime(s.scan_time_nem,'UTC')
