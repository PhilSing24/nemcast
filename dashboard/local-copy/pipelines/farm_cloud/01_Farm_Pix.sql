SELECT a.duid AS duid, a.station_name AS station_name, a.region AS region, a.reg_mw AS reg_mw,
  a.lat AS lat, a.lon AS lon, a.row_frac AS row_frac, a.view_zenith_deg AS view_zenith_deg,
  a.own_pixel_id AS own_pixel_id, p2.pixel_id AS par_pixel_id
FROM (
  SELECT fp.duid AS duid, fp.station_name AS station_name, fp.region AS region, fp.reg_mw AS reg_mw,
    fp.lat AS lat, fp.lon AS lon, px.pixel_id AS own_pixel_id, px.row_frac AS row_frac,
    px.view_zenith_deg AS view_zenith_deg,
    toInt32(round(px.row + 2 * px.par_drow)) AS prow,
    toInt32(round(px.col + 2 * px.par_dcol)) AS pcol
  FROM (SELECT toString(duid) AS duid, station_name, region, toFloat64OrNull(toString(reg_mw)) AS reg_mw,
               lat, lon, toInt32OrNull(toString(pixel_id)) AS pixel_id
        FROM Farms WHERE toInt32OrNull(toString(pixel_id)) >= 0) AS fp
  INNER JOIN Pixels AS px ON fp.pixel_id = px.pixel_id) AS a
INNER JOIN (SELECT pixel_id, toInt32(row) AS prow, toInt32(col) AS pcol FROM Pixels) AS p2
ON a.prow = p2.prow AND a.pcol = p2.pcol
