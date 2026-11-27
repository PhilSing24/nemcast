-- Rooftop layer: installed rooftop MW per 0.1 degree cell (static, so read from one scan).
-- South-west corner of each cell, as in map_cloud.sql.
SELECT round(cell_lon - 0.05, 1) AS cell_lon, round(cell_lat - 0.05, 1) AS cell_lat, rooftop_mw
FROM nem_feat_map_grid
WHERE scan_time_nem = (SELECT min(scan_time_nem) FROM nem_feat_map_grid)
  AND rooftop_mw >= {min_mw:Float64}
