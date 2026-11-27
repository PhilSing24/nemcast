SELECT m.*,
  toDateTime(s.scan_mid_nem,'UTC') AS observed_at_nem,
  toDateTime(s.available_at_nem,'UTC') AS available_at_nem
FROM Map_Grid AS m
INNER JOIN Scans AS s ON toDateTime(m.scan_time_nem,'UTC') = toDateTime(s.scan_time_nem,'UTC')
