"""Benchmark: the same job as AutoCruz run #111, on this machine, with AutoGluon itself.

Same data (nem_feat_train = train + validation rows with a label), same features (everything except T, split,
label_* and target_*), same models (LightGBM + LightGBMXT, then the weighted ensemble), same metric (f1_macro),
no bagging, no stacking. The only differences: this machine, and a validation set that is GUARANTEED
time-based (the 'validation' rows, Apr - Sep 2025, passed to AutoGluon as tuning_data).

It prints one table to compare with AutoCruz: machine, train time per model, boosting rounds, peak memory,
validation score + confusion matrix, and the score on the out-of-time test year (nem_feat_test).

    python src/benchmark_autogluon.py                       # full data, label_4h
    python src/benchmark_autogluon.py --sample 0.5          # if memory runs out: half the rows (same for both!)

Needs (in the venv): pip install "autogluon.tabular[lightgbm]" psutil
"""
import argparse
import json
import os
import platform
import shutil
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd
import psutil

CLASSES = ["negative", "normal", "spike"]


class PeakMemory:
    """Samples this process's memory (RSS) every 0.5 s; .peak_gb after stop()."""

    def __init__(self):
        self.proc, self.peak, self.running = psutil.Process(), 0, True
        self.t = threading.Thread(target=self.run, daemon=True)
        self.t.start()

    def run(self):
        while self.running:
            rss = self.proc.memory_info().rss + sum(c.memory_info().rss for c in self.proc.children(recursive=True))
            self.peak = max(self.peak, rss)
            time.sleep(0.5)

    def stop(self):
        self.running = False
        self.t.join()
        return self.peak / 1e9


def cpu_name():
    try:
        for line in open("/proc/cpuinfo"):
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "?"


def report(y_true, y_pred, title):
    cm = pd.crosstab(pd.Series(y_true, name="true"), pd.Series(y_pred, name="pred")).reindex(
        index=CLASSES, columns=CLASSES, fill_value=0)
    out = {"confusion": cm.values.tolist()}
    lines = [f"\n{title}  ({len(y_true):,} rows)", cm.to_string()]
    f1s = []
    for c in CLASSES:
        tp = cm.loc[c, c]
        rec = tp / cm.loc[c].sum() if cm.loc[c].sum() else float("nan")
        pre = tp / cm[c].sum() if cm[c].sum() else float("nan")
        f1 = 2 * pre * rec / (pre + rec) if pre + rec else 0.0
        f1s.append(f1)
        out[c] = {"recall": rec, "precision": pre, "f1": f1}
        lines.append(f"  {c:9s} recall {rec:6.1%}   precision {pre:6.1%}   f1 {f1:.3f}")
    out["f1_macro"] = float(np.mean(f1s))
    lines.append(f"  f1_macro {out['f1_macro']:.4f}")
    print("\n".join(lines))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/processed/training_set/training_v2.parquet")
    ap.add_argument("--label", default="label_4h")
    ap.add_argument("--sample", type=float, default=1.0, help="share of train/validation rows to keep (random)")
    ap.add_argument("--time-limit", type=int, default=7200, help="seconds; large so no model is skipped")
    ap.add_argument("--out", default="reports/benchmark_autogluon.json")
    a = ap.parse_args()

    from autogluon.tabular import TabularPredictor

    t0 = time.time()
    df = pd.read_parquet(a.data)
    df = df[df[a.label].notna() & (df.split != "gap")]
    feats = [c for c in df.columns if c not in ("T", "split") and not c.startswith(("label_", "target_"))]
    for c in feats:                                   # float32 halves the memory; LightGBM bins values anyway
        if df[c].dtype == "float64":
            df[c] = df[c].astype("float32")
    train = df[df.split == "train"]
    val = df[df.split == "validation"]
    test = df[df.split == "test"]
    if a.sample < 1:
        train = train.sample(frac=a.sample, random_state=1234)
        val = val.sample(frac=a.sample, random_state=1234)
    cols = feats + [a.label]
    train, val, test = train[cols], val[cols], test[cols]
    del df
    load_s = time.time() - t0
    print(f"data: train {len(train):,}  validation {len(val):,}  test {len(test):,}  features {len(feats)}"
          f"  (loaded in {load_s:.0f} s)")

    machine = {"cpu": cpu_name(), "logical_cpus": os.cpu_count(),
               "ram_gb": round(psutil.virtual_memory().total / 1e9, 1),
               "available_gb_at_start": round(psutil.virtual_memory().available / 1e9, 1)}
    print(f"machine: {machine}")

    path = Path("/tmp") / f"ag_bench_{int(time.time())}"
    mem = PeakMemory()
    t1 = time.time()
    predictor = TabularPredictor(label=a.label, problem_type="multiclass", eval_metric="f1_macro",
                                 path=str(path), verbosity=2).fit(
        train_data=train, tuning_data=val,
        presets="medium_quality",
        hyperparameters={"GBM": [{"extra_trees": True, "ag_args": {"name_suffix": "XT"}}, {}]},
        num_bag_folds=0, num_stack_levels=0, fit_weighted_ensemble=True,
        time_limit=a.time_limit)
    fit_s = time.time() - t1
    peak_gb = mem.stop()

    lb = predictor.leaderboard(val, silent=True)
    models = []
    for _, r in lb.iterrows():
        rounds = None
        try:
            m = predictor._trainer.load_model(r["model"])
            booster = getattr(m, "model", None)
            if booster is not None and hasattr(booster, "num_trees"):
                rounds = booster.num_trees() // len(CLASSES)        # multiclass: one tree per class per round
        except Exception:
            pass
        models.append({"model": r["model"], "val_f1_macro": round(float(r["score_val"]), 4),
                       "train_s": round(float(r["fit_time_marginal"]), 1),
                       "predict_val_s": round(float(r["pred_time_val_marginal"]), 1), "rounds": rounds})

    print("\n" + "=" * 78)
    print(f"Machine: {machine['cpu']}, {machine['logical_cpus']} logical CPUs, {machine['ram_gb']} GB RAM")
    print(f"Rows: train {len(train):,}, validation {len(val):,}, features {len(feats)}   "
          f"Total fit {fit_s / 60:.1f} min   Peak memory {peak_gb:.1f} GB")
    print(f"\n{'model':24s} {'val f1_macro':>12s} {'train s':>9s} {'predict val s':>14s} {'rounds':>7s}")
    for m in models:
        print(f"{m['model']:24s} {m['val_f1_macro']:>12.4f} {m['train_s']:>9.1f} {m['predict_val_s']:>14.1f} "
              f"{str(m['rounds'] or '-'):>7s}")

    best = predictor.model_best
    val_rep = report(val[a.label].values, predictor.predict(val, model=best).values,
                     f"Validation (Apr - Sep 2025, time-based), {best}")
    t2 = time.time()
    test_rep = report(test[a.label].values, predictor.predict(test, model=best).values,
                      f"Test year (Oct 2025 - Sep 2026, out of time, all rows), {best}")
    test_s = time.time() - t2
    print(f"\nscoring the whole test year took {test_s:.0f} s")

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"machine": machine, "label": a.label, "sample": a.sample,
                               "rows": {"train": len(train), "validation": len(val), "test": len(test)},
                               "features": len(feats), "fit_min": round(fit_s / 60, 1),
                               "peak_memory_gb": round(peak_gb, 1), "models": models, "best": best,
                               "validation": val_rep, "test": test_rep, "test_scoring_s": round(test_s, 1)},
                              indent=1, default=float))
    print(f"saved -> {out}")
    shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    main()
