SELECT c.nem_region AS region,
  sum(p.row_frac * (coalesce(c.rooftop_kw,0)/1000 + coalesce(c.farm_mw,0)))
  / sum(coalesce(c.rooftop_kw,0)/1000 + coalesce(c.farm_mw,0)) AS row_frac
FROM Capacity AS c
INNER JOIN Pixels AS p ON c.pixel_id = p.pixel_id
GROUP BY c.nem_region
