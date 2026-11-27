-- Cloud layer for one scan: 0.1 degree cells with cloud probability at or above the threshold.
-- Cells are sent by their south-west corner (x.x0), the grid Highcharts' geoheatmap snaps to;
-- the cell centres (x.x5) would round onto neighbouring columns and draw stripes.
SELECT round(cell_lon - 0.05, 1) AS cell_lon, round(cell_lat - 0.05, 1) AS cell_lat, cloud_prob_pct
FROM nem_feat_map_grid
WHERE scan_time_nem = fromUnixTimestamp64Milli({scan_ms:Int64}, 'UTC')
  AND cloud_prob_pct >= {min_cloud:Float64}
