# Building the NEMCast training set (Python, outside CaféBot)

Builds the training table from AEMO's public data: one row per region × 5-minute interval T,
with features known at T and the price class 1 h and 4 h later (negative < $0, normal, spike > $300).
The CaféBot pipeline (PyCode tiles A–D) runs the same functions.

## Setup

```
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

All commands run from the repository root. Data goes to `data/` (not in Git).

## Steps

**0. Calendar** (weekends, public and school holidays, daylight saving, per region)

```
python src/build_calendar.py
```
→ `data/reference/nem_calendar.parquet` (check `--help` for options)

**1. Raw AEMO history**, downloaded from NEMWeb / MMSDM (one run per table, takes a while)

```
python src/build_dispatchprice_history.py --table dispatchprice             --start 2023-01-01 --end 2026-10-31
python src/build_dispatchprice_history.py --table dispatchregionsum         --start 2023-01-01 --end 2026-10-31
python src/build_dispatchprice_history.py --table dispatchinterconnectorres --start 2023-01-01 --end 2026-10-31
python src/build_dispatchprice_history.py --table predispatchprice          --start 2023-01-01 --end 2026-10-31
python src/build_dispatchprice_history.py --table predispatchregionsum      --start 2023-01-01 --end 2026-10-31
python src/build_dispatchprice_history.py --table pdpasaregionsolution      --start 2023-01-01 --end 2026-10-31
```
→ `data/processed/<table>/<table>_20230101_20261031.parquet`
Table and column definitions: `src/nem_dispatch_common.py`.

**2. Training set: labels, splits and point-in-time features (steps 1–7)**

```
python src/build_training_set.py
```
→ `data/processed/training_set/training_raw_v1.parquet` (62 columns)
The script header documents every column, the point-in-time rules and the splits.

**3. Derived features (step 8: lags, rolling statistics, margins…)**

```
python src/build_derived_features.py
```
→ `data/processed/training_set/training_v2.parquet` (114 columns) + `training_v2.features.json`

## Splits (by date of T)

| Split | Period |
|---|---|
| train | 2023-01-01 – 2025-03-31 |
| validation | 2025-04-01 – 2025-09-30 |
| test | 2025-10-01 – 2026-09-30 |

Rows within 4 h before a boundary are marked `gap` and dropped, so no 4-hour label crosses a boundary.

## Point-in-time rules (no leakage)

- Dispatch tables (price, region summary, interconnectors): the interval ending at T.
- Forecast tables (predispatch, PDPASA): the latest run published by T (max `LASTCHANGED` ≤ T).
- `label_*` and `target_rrp_*` come from after T: they are the answers, never inputs.

## Tests

```
python -m pytest tests -q
```
`tests/test_derived_features.py` checks for leakage (scrambling the future must not change any feature at T)
and hand-computed values.

## Optional: train and compare

```
python src/train_model.py --data data/processed/training_set/training_v2.parquet --tag full_v2
python src/compare_models.py
python src/benchmark_autogluon.py          # same job as AutoCruz, with AutoGluon
```
