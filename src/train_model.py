"""Train the NEMCast classifiers (one per horizon: 1 h and 4 h) on the training set, and score them against
AEMO's predispatch forecast and persistence on validation and test.

Model      LightGBM, 3 classes (negative < $0 / normal / spike > $300), all regions pooled, region as a feature.
Features   every column except the keys (T, split) and the answers (label_*, target_*). --features raw (default)
           or a comma list / prefix list.
Fitting    trained on 'train', early stopping on 'validation' (multi-class log loss).
Decision   class probabilities -> a class with two thresholds chosen on VALIDATION (best F1 per class):
             spike if p(spike) >= t_spike, else negative if p(negative) >= t_neg, else normal.
           Test is scored once with those thresholds: never used to choose anything.
Report     per horizon and split: spike / negative recall and precision for the model, AEMO and persistence;
           average precision (area under the precision-recall curve, threshold-free); spike results per region;
           top features.

Outputs    models/lgbm_<h>_<tag>.txt                       the two models
           data/processed/predictions/pred_<tag>.parquet   validation + test probabilities and classes
           reports/metrics_<tag>.json                      all scores

Usage (from ~/nemcast, venv active)
  pip install lightgbm scikit-learn
  python src/train_model.py                    # raw features, tag raw_v1
  python src/train_model.py --data data/processed/training_set/training_v2.parquet --drop set2 --tag set1_v2
  python src/train_model.py --data data/processed/training_set/training_v2.parquet --tag full_v2
  (--drop set1 / set2 reads the feature lists written next to the data by build_derived_features.py)
"""
import argparse
import json
import time
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score

CLASSES = ["negative", "normal", "spike"]
REGIONS = ["NSW1", "QLD1", "SA1", "TAS1", "VIC1"]
HORIZONS = ["1h", "4h"]
NOT_FEATURES = ("T", "split")
PARAMS = dict(objective="multiclass", num_class=3, learning_rate=0.05, num_leaves=63, min_data_in_leaf=200,
              feature_fraction=0.8, bagging_fraction=0.8, bagging_freq=1, lambda_l2=1.0, verbose=-1, seed=7)


def price_class(x):
    return pd.Series(np.select([x < 0, x > 300], ["negative", "spike"], "normal"), index=x.index).where(x.notna())


def scores(y, p):
    out = {}
    for c in ("spike", "negative"):
        tp = int(((y == c) & (p == c)).sum())
        n_true, n_pred = int((y == c).sum()), int((p == c).sum())
        out[c] = {"recall": tp / n_true if n_true else None, "precision": tp / n_pred if n_pred else None,
                  "events": n_true, "alarms": n_pred}
    return out


def decide(prob, t_spike, t_neg):
    return np.where(prob[:, 2] >= t_spike, "spike", np.where(prob[:, 0] >= t_neg, "negative", "normal"))


def best_threshold(y_is, p):
    best = (0.0, 0.5)
    for t in np.arange(0.05, 0.96, 0.01):
        pred = p >= t
        tp = (pred & y_is).sum()
        if pred.sum() == 0 or tp == 0:
            continue
        f1 = 2 * tp / (pred.sum() + y_is.sum())
        best = max(best, (f1, round(float(t), 2)))
    return best[1]


def fmt(s):
    f = lambda v: "  n/a" if v is None else f"{v:5.1%}"
    return " | ".join(f"{c} recall {f(s[c]['recall'])} precision {f(s[c]['precision'])}" for c in ("spike", "negative"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default="data/processed/training_set/training_raw_v1.parquet")
    ap.add_argument("--tag", default="raw_v1")
    ap.add_argument("--features", default="raw", help="'raw' = all feature columns, or comma list of names/prefixes")
    ap.add_argument("--drop", default="", help="comma list of names/prefixes to leave out; 'set1'/'set2' = that set")
    ap.add_argument("--rounds", type=int, default=3000)
    a = ap.parse_args()
    t0 = time.time()

    df = pd.read_parquet(a.data)
    df = df[df.split != "gap"].reset_index(drop=True)
    cand = [c for c in df.columns if c not in NOT_FEATURES and not c.startswith(("label_", "target_"))]
    feats = cand if a.features == "raw" else [c for c in cand if any(c == f or c.startswith(f) for f in a.features.split(","))]
    if a.drop:
        drop = []
        for d in a.drop.split(","):
            if d in ("set1", "set2"):
                drop += json.loads(Path(a.data).with_suffix(".features.json").read_text())[d]
            else:
                drop += [c for c in feats if c == d or c.startswith(d)]
        feats = [c for c in feats if c not in set(drop)]
    df["region"] = pd.Categorical(df.region, categories=REGIONS)
    own_now = pd.Series(np.select([df.region == r for r in REGIONS], [df[f"rrp_{r[:-1]}"] for r in REGIONS], np.nan),
                        index=df.index)
    print(f"{len(df):,} rows, {len(feats)} features ({a.features}); splits: "
          + ", ".join(f"{k} {v:,}" for k, v in df.split.value_counts().items()))

    Path("models").mkdir(exist_ok=True)
    Path("reports").mkdir(exist_ok=True)
    Path("data/processed/predictions").mkdir(parents=True, exist_ok=True)
    metrics, preds = {"tag": a.tag, "features": feats}, []

    for h in HORIZONS:
        lab = f"label_{h}"
        ok = df[lab].notna()
        y = df[lab].map({c: i for i, c in enumerate(CLASSES)})
        tr, va = ok & (df.split == "train"), ok & (df.split == "validation")
        dtr = lgb.Dataset(df.loc[tr, feats], y[tr], categorical_feature=["region"] if "region" in feats else "auto")
        dva = lgb.Dataset(df.loc[va, feats], y[va], reference=dtr)
        print(f"\n=== {h}: training on {tr.sum():,} rows ...")
        model = lgb.train(PARAMS, dtr, a.rounds, valid_sets=[dva], valid_names=["validation"],
                          callbacks=[lgb.early_stopping(100, verbose=False), lgb.log_evaluation(200)])
        model.save_model(f"models/lgbm_{h}_{a.tag}.txt")
        print(f"  best iteration {model.best_iteration}  ({time.time() - t0:.0f} s)")

        ev = ok & df.split.isin(["validation", "test"])
        prob = model.predict(df.loc[ev, feats], num_iteration=model.best_iteration)
        sub = df.loc[ev, ["region", "T", "split", lab]].reset_index(drop=True)
        for i, c in enumerate(CLASSES):
            sub[f"p_{c}"] = prob[:, i]
        v = sub.split == "validation"
        t_spike = best_threshold((sub.loc[v, lab] == "spike").values, sub.loc[v, "p_spike"].values)
        t_neg = best_threshold((sub.loc[v, lab] == "negative").values, sub.loc[v, "p_negative"].values)
        sub["pred"] = decide(prob, t_spike, t_neg)
        print(f"  thresholds (chosen on validation): spike {t_spike}, negative {t_neg}")

        aemo = price_class(df.loc[ev, f"pd_rrp_{h}"]).reset_index(drop=True)
        pers = price_class(own_now[ev]).reset_index(drop=True)
        m = {"thresholds": {"spike": t_spike, "negative": t_neg}, "best_iteration": model.best_iteration}
        for sp in ("validation", "test"):
            s = sub.split == sp
            yt = sub.loc[s, lab]
            ap_ = {c: float(average_precision_score(yt == c, sub.loc[s, f"p_{c}"])) for c in ("spike", "negative")}
            m[sp] = {"model": scores(yt, sub.loc[s, "pred"]), "aemo": scores(yt, aemo[s]),
                     "persistence": scores(yt, pers[s]), "average_precision": ap_,
                     "spike_by_region": {r: scores(yt[sub.region[s] == r], sub.loc[s & (sub.region == r), "pred"])["spike"]
                                         for r in REGIONS}}
            print(f"  {sp:10s} model        {fmt(m[sp]['model'])}")
            print(f"  {sp:10s} AEMO         {fmt(m[sp]['aemo'])}")
            print(f"  {sp:10s} persistence  {fmt(m[sp]['persistence'])}")
            print(f"  {sp:10s} average precision: spike {ap_['spike']:.3f}, negative {ap_['negative']:.3f}")
        print("  test spike by region (model):  " + ", ".join(
            f"{r[:-1]} {d['recall'] or 0:.0%}/{d['precision'] or 0:.0%} ({d['events']})" for r, d in m["test"]["spike_by_region"].items()))
        imp = pd.Series(model.feature_importance("gain"), index=feats).sort_values(ascending=False)
        m["top_features"] = (imp / imp.sum()).head(15).round(4).to_dict()
        print("  top features (share of gain): " + ", ".join(f"{k} {v:.0%}" for k, v in list(m["top_features"].items())[:10]))
        metrics[h] = m
        preds.append(sub.rename(columns={lab: "label"}).assign(horizon=h))

    out = pd.concat(preds)
    out.to_parquet(f"data/processed/predictions/pred_{a.tag}.parquet", index=False)
    Path(f"reports/metrics_{a.tag}.json").write_text(json.dumps(metrics, indent=2, default=str))
    print(f"\nWritten models/lgbm_*_{a.tag}.txt, data/processed/predictions/pred_{a.tag}.parquet, "
          f"reports/metrics_{a.tag}.json  ({time.time() - t0:.0f} s)")


if __name__ == "__main__":
    main()
