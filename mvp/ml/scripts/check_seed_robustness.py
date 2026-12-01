"""Independent synthetic-seed check for the saved anomaly model."""
from __future__ import annotations

import argparse
import json
import tempfile
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import joblib
import pandas as pd
from sklearn.metrics import (
    average_precision_score,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)

from src.energy_ml.anomaly import score_anomalies
from src.energy_ml.generator import generate_dataset
from src.energy_ml.config import ARTIFACTS, REPORTS
from src.energy_ml.features import make_forecast_frame, forecast_baselines


def forecast_check(readings):
    saved = joblib.load(ARTIFACTS / "forecast_selected.joblib")
    split = json.loads((REPORTS / "forecast_evaluation.json").read_text(encoding="utf-8"))["split"]
    full = make_forecast_frame(readings)
    baselines = forecast_baselines(full)
    test = full.loc[full.target_date.between(split["test_start"],split["test_end"])].copy()
    if test.empty:
        raise SystemExit("No generated observations in the saved model's test period.")
    test = test.join(baselines)
    test["model"] = saved["model"].predict(test[saved["features"]]).clip(0)
    metrics = {}
    for resource, group in test.groupby("resource"):
        scale = group.target_next.abs().sum()
        metrics[resource] = {
            name: round(float(100 * (group[name]-group.target_next).abs().sum()/scale), 3)
            for name in ("model","last","median3","seasonal")
        }
    return {"period": [split["test_start"],split["test_end"]], "rows":len(test), "wape_pct":metrics}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=2027)
    parser.add_argument("--branches", type=int, default=500)
    parser.add_argument("--months", type=int, default=24)
    parser.add_argument("--forecast", action="store_true", help="Проверить сохранённый прогноз и три контрольных метода")
    parser.add_argument("--no-write", action="store_true", help="Напечатать результат без перезаписи отчёта")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        _, readings, _ = generate_dataset(
            args.branches, args.months, seed=args.seed, output_dir=Path(tmp)
        )
        if args.forecast:
            print(json.dumps({"seed":args.seed, **forecast_check(readings)}, ensure_ascii=False, indent=2))
            return
        bundle = joblib.load(ARTIFACTS / "anomaly_selected.joblib")
        scored = score_anomalies(readings, bundle)

    y = scored["is_synthetic_anomaly"].astype(int)
    scores = scored["anomaly_score"].astype(float)
    pred = scored["is_anomaly"].astype(int)
    result = {
        "seed": args.seed,
        "branches": args.branches,
        "months": args.months,
        "model": bundle["selected_model"],
        "fixed_threshold_from_training": bundle["threshold"],
        "precision": float(precision_score(y, pred, zero_division=0)),
        "recall": float(recall_score(y, pred, zero_division=0)),
        "f1": float(f1_score(y, pred, zero_division=0)),
        "pr_auc": float(average_precision_score(y, scores)),
        "roc_auc": float(roc_auc_score(y, scores)),
        "actual_anomaly_rate": float(y.mean()),
        "predicted_anomaly_rate": float(pred.mean()),
        "note": (
            "Независимая генерация с другим seed, но теми же правилами генератора. "
            "Это проверка воспроизводимости на том же синтетическом распределении, "
            "а не проверка на реальных данных или неизвестных типах неисправностей."
        ),
    }
    if not args.no_write:
        REPORTS.mkdir(parents=True, exist_ok=True)
        out = REPORTS / f"robustness_seed_{args.seed}.json"
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
