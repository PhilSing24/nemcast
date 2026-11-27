# NEMCast – Solar & cloud tab

A working prototype of the **Solar & cloud** tab of the NEMCast dashboard, built with **React + Highcharts**.
For any 10-minute Himawari-9 satellite scan of a day, it shows how much of the NEM's solar capacity (rooftop +
farms) is under cloud, where, and which farms are most affected.

It reads **3 tables only**, all published by CaféBot pipelines:

```
CaféBot ClickHouse                    this folder
nem_feat_region_exposure  ─┐
nem_feat_map_grid         ─┼──►  api/  (Node, one SQL file per panel)  ──►  web/  (React + Highcharts)
nem_feat_farm_cloud       ─┘
```

Moving it into CaféBot means pointing `api/` at CaféBot's ClickHouse.

## Data: the 3 tables

All times are NEM time (UTC+10), stored as UTC wall-clock. Columns the API uses are in **bold**.

### `nem_feat_region_exposure` – one row per region × scan (450 rows for 13 Nov 2026)
CaféBot pipeline: *Solar exposure by region*

| Column | Type | Meaning |
|---|---|---|
| **scan_time_nem** | DateTime64 | scan label, every 10 min |
| **region** | String | NSW1, QLD1, VIC1, SA1, TAS1 |
| **rooftop_mw** | Float64 | installed rooftop solar in the region (MW) |
| **farm_mw** | Float64 | installed solar farms in the region (MW) |
| **rooftop_mw_cloud** | Float64 | rooftop MW weighted by cloud probability |
| **farm_mw_cloud** | Float64 | farm MW weighted by cloud probability |
| mw_cloudy_over_50pct | Float64 | MW in pixels with cloud ≥ 50 % |
| **pct_capacity_under_cloud** | Float64 | (rooftop_mw_cloud + farm_mw_cloud) / installed, % |
| pixels | UInt64 | satellite pixels in the region |
| scan_start_nem, scan_end_nem | DateTime | start and end of the satellite scan |
| **observed_at_nem** | DateTime | when the satellite saw this region (charts are plotted on it) |
| created_at_nem | DateTime | when the cloud product was created |
| **available_at_nem** | DateTime | when the scan was published (a live view shows it only after this time) |

### `nem_feat_map_grid` – one row per 0.1° cell × scan (3,239,460 rows, ~36,000 cells per scan)
CaféBot pipeline: *Solar map grid*

| Column | Type | Meaning |
|---|---|---|
| **scan_time_nem** | DateTime64 | scan label |
| **cell_lat, cell_lon** | Float64 | centre of the 0.1° cell (x.x5) |
| region | String | NEM region of the cell |
| **cloud_prob_pct** | Float64 | average cloud probability over the cell's pixels, % |
| **rooftop_mw** | Float64 | installed rooftop solar in the cell (MW) |
| farm_mw | Float64 | installed solar farms in the cell (MW) |
| mw_under_cloud | Float64 | (rooftop + farm MW) weighted by cloud |
| pixels | UInt64 | satellite pixels in the cell |
| observed_at_nem | DateTime | mid-point of the scan |
| available_at_nem | DateTime | when the scan was published |

### `nem_feat_farm_cloud` – one row per farm × 5-min interval (22,263 rows)
CaféBot pipeline: *Solar farm cloud vs output*. Output comes every 5 min (AEMO dispatch), cloud every 10 min, so
two consecutive intervals share the same scan.

| Column | Type | Meaning |
|---|---|---|
| **duid** | String | AEMO unit id |
| **settlementdate** | DateTime | end of the 5-min interval |
| interval_start | DateTime | start of the interval |
| **station_name, region, reg_mw, lat, lon** | | farm name, region, registered MW, location |
| view_zenith_deg | Float64 | satellite viewing angle at the farm |
| **scada_mw** | Float64 | actual output (AEMO SCADA) |
| avail_mw, uigf_mw, cleared_mw | Float64 | availability, AEMO forecast, dispatch target |
| gap_mw | Float64 | availability − output (NULL when availability is missing) |
| **capacity_factor** | Float64 | scada_mw / reg_mw |
| **scan_time_nem** | DateTime | scan used for this interval (latest observed before it) |
| **observed_at_nem** | DateTime | when the satellite saw the farm |
| available_at_nem | DateTime | when that scan was published |
| **cloud_prob_pct** | Int64 | cloud probability at the farm's pixel, % |
| cloud_prob_par2km | Int64 | same, corrected for parallax assuming 2 km cloud height |
| cloud_age_min | Int64 | minutes between observation and interval end |
| cloud_prob_known, cloud_prob_par2km_known, known_scan_time_nem, cloud_age_known_min | | the same for the latest scan already **published** at the start of the interval (model features) |

The dashboard shows farm cloud as the average of the farm's 0.1° cell (`nem_feat_map_grid.cloud_prob_pct`,
joined on the cell centre), because the single pixel is nearly always 0 or 100 %.

### Keeping to the latest version
Every pipeline run publishes a new version of each object. The API uses the three names above, so each name has to
resolve to the latest version, ideally through a stable name or view per object in CaféBot's ClickHouse.

## Panel → endpoint → SQL

| Panel | Endpoint | SQL file (`api/sql/`) | Table |
|---|---|---|---|
| Time picker | `GET /api/scans` | `scans.sql` | region_exposure |
| KPI cards, region table | `GET /api/overview?scan=` | `overview.sql` | region_exposure |
| Trend chart | `GET /api/trend` | `trend.sql` | region_exposure |
| Map: cloud layer | `GET /api/map/cloud?scan=` | `map_cloud.sql` | map_grid |
| Map: rooftop layer | `GET /api/map/rooftop` | `map_rooftop.sql` | map_grid |
| Map: farm dots, most exposed farms | `GET /api/farms?scan=` | `farms.sql` | farm_cloud + map_grid |
| Farm chart | `GET /api/farm/:duid` | `farm_series.sql` | farm_cloud + map_grid |

`scan` is the scan's NEM time as epoch milliseconds, taken from `/api/scans`.

## Run it

Needs Node 18+ and read access to a ClickHouse holding the 3 tables.

```bash
cp dashboard/.env.example dashboard/.env          # ClickHouse host, port, user, password, database (git-ignored)
cd dashboard/api && npm install && npm start      # http://localhost:8787/api
cd dashboard/web && npm install && npm run dev    # http://localhost:5173 (forwards /api to the API)
```

Single-port demo: `npm run build` in `web/`, then `npm start` in `api/` serves the dashboard at http://localhost:8787.
If you already have a backend, port the 7 endpoints (the SQL files carry the logic) and keep `web/` as it is.

No CaféBot access? `local-copy/` rebuilds the 3 tables in a local ClickHouse from the raw files, with the same SQL
as the pipelines. It is not needed otherwise.

## Known limitations

- One test day (13 Nov 2026).
- Cloud positions are not corrected for parallax (high cloud appears shifted south by up to ~0.1°), and the sun-angle
  shadow offset is not modelled. A 2 km parallax column exists (`cloud_prob_par2km`) but is not shown.
- Rooftop capacity is known by postcode and spread over its pixels, so the rooftop layer is approximate at street level.
- The cloud and rooftop layers are drawn as 0.1° cells without blur (Highcharts' blur runs out of browser memory).
- Highcharts needs a commercial licence for business use.
