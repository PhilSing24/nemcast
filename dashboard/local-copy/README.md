# local-copy – not needed when reading CaféBot's ClickHouse

Only used to run the prototype without CaféBot access: it rebuilds the 3 dashboard tables in a local ClickHouse
from the raw files, with the same SQL as the CaféBot pipelines.

```bash
pip install clickhouse-connect pyarrow pandas
python dashboard/local-copy/load_raw.py       # raw files -> 6 input tables named like the CaféBot data objects
python dashboard/local-copy/build_tables.py   # 3 pipelines -> nem_feat_region_exposure, nem_feat_farm_cloud, nem_feat_map_grid
```

| CaféBot pipeline | Tiles (`pipelines/<name>/`, one SQL file per tile) | Published table |
|---|---|---|
| Solar exposure by region | Region_Exposure → Region_Time → Region_Exposure_T | `nem_feat_region_exposure` |
| Solar farm cloud vs output | Farm_Pix → Farm_Cloud → Farm_Cloud_Output | `nem_feat_farm_cloud` |
| Solar map grid | Pixel_Cell → Map_Grid → Map_Grid_T | `nem_feat_map_grid` |

Each input tile becomes a view with the tile's name, each query tile runs in order and is stored under its name,
and the last one is copied to the published table. Row counts are checked against CaféBot (450 / 22,263 / 3,239,460).
Keep these SQL files identical to the CaféBot tiles.
