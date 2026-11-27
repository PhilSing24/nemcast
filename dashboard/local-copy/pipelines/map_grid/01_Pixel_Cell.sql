SELECT
  p.pixel_id AS pixel_id,
  round(floor(toFloat64(p.lat) * 10) / 10 + 0.05, 2) AS cell_lat,
  round(floor(toFloat64(p.lon) * 10) / 10 + 0.05, 2) AS cell_lon,
  p.nem_region AS region,
  coalesce(toFloat64(g.rooftop_kw), 0) AS rooftop_kw,
  coalesce(toFloat64(g.farm_mw), 0) AS farm_mw
FROM Pixels AS p
LEFT JOIN Capacity AS g ON p.pixel_id = g.pixel_id
