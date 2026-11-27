SELECT y.*,
  k.cloud_prob_pct AS cloud_prob_known,
  k.cloud_prob_par2km AS cloud_prob_par2km_known,
  k.scan_time_nem AS known_scan_time_nem,
  dateDiff('minute', k.observed_at_nem, y.interval_start) AS cloud_age_known_min
FROM (
  SELECT o.duid AS duid, o.settlementdate AS settlementdate,
    o.settlementdate - INTERVAL 5 MINUTE AS interval_start,
    fc.station_name AS station_name, fc.region AS region, fc.reg_mw AS reg_mw,
    fc.lat AS lat, fc.lon AS lon, fc.view_zenith_deg AS view_zenith_deg,
    o.scada_mw AS scada_mw, o.avail_mw AS avail_mw, o.uigf_mw AS uigf_mw, o.cleared_mw AS cleared_mw,
    if(o.avail_mw IS NULL, NULL, greatest(o.avail_mw - o.scada_mw, 0)) AS gap_mw,
    o.scada_mw / fc.reg_mw AS capacity_factor,
    fc.scan_time_nem AS scan_time_nem, fc.observed_at_nem AS observed_at_nem,
    fc.available_at_nem AS available_at_nem,
    fc.cloud_prob_pct AS cloud_prob_pct, fc.cloud_prob_par2km AS cloud_prob_par2km,
    dateDiff('minute', fc.observed_at_nem, o.settlementdate) AS cloud_age_min
  FROM (
    SELECT assumeNotNull(toString(duid)) AS duid,
      assumeNotNull(toDateTime(settlementdate,'UTC')) AS settlementdate,
      toFloat64OrNull(toString(scada_mw)) AS scada_mw,
      toFloat64OrNull(toString(availability_mw)) AS avail_mw,
      toFloat64OrNull(toString(uigf_mw)) AS uigf_mw,
      toFloat64OrNull(toString(totalcleared_mw)) AS cleared_mw
    FROM Output) AS o
  ASOF INNER JOIN (
    SELECT assumeNotNull(toString(duid)) AS duid, station_name, region, reg_mw, lat, lon, view_zenith_deg,
      toDateTime(scan_time_nem,'UTC') AS scan_time_nem,
      assumeNotNull(toDateTime(observed_at_nem,'UTC')) AS observed_at_nem,
      toDateTime(available_at_nem,'UTC') AS available_at_nem,
      cloud_prob_pct, cloud_prob_par2km
    FROM Farm_Cloud) AS fc
  ON o.duid = fc.duid AND o.settlementdate >= fc.observed_at_nem
  WHERE dateDiff('minute', fc.observed_at_nem, o.settlementdate) <= 20) AS y
ASOF INNER JOIN (
  SELECT assumeNotNull(toString(duid)) AS duid,
    assumeNotNull(toDateTime(available_at_nem,'UTC')) AS available_at_nem,
    toDateTime(observed_at_nem,'UTC') AS observed_at_nem,
    toDateTime(scan_time_nem,'UTC') AS scan_time_nem,
    cloud_prob_pct, cloud_prob_par2km
  FROM Farm_Cloud) AS k
ON y.duid = k.duid AND y.interval_start >= k.available_at_nem
