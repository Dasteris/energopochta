from __future__ import annotations

from pathlib import Path
import json

import joblib
import pandas as pd

from .config import DATA_RAW, ARTIFACTS, REPORTS
from .anomaly import train_anomaly_model, score_anomalies
from .forecasting import train_forecast_model, forecast_latest
from .benchmarking import build_benchmark
from .recommendations import build_recommendations
from .data_quality import validate_dataset


def load_data(data_dir=DATA_RAW):
    data_dir = Path(data_dir)
    branches = pd.read_csv(data_dir / "branches.csv")
    readings = pd.read_csv(data_dir / "readings.csv", parse_dates=["date"])
    maintenance_path = data_dir / "maintenance.csv"
    maintenance = pd.read_csv(maintenance_path) if maintenance_path.exists() else pd.DataFrame()
    return branches, readings, maintenance


def train_all(data_dir=DATA_RAW, artifacts_dir=ARTIFACTS, reports_dir=REPORTS):
    artifacts_dir, reports_dir = Path(artifacts_dir), Path(reports_dir)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)
    branches, readings, maintenance = load_data(data_dir)

    quality = validate_dataset(branches, readings)
    (reports_dir / "data_quality.json").write_text(
        json.dumps(quality, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if not quality["ok"]:
        raise ValueError(f"Проверка данных не пройдена: {quality['errors']}")

    anomaly_bundle = train_anomaly_model(
        readings,
        artifacts_dir / "anomaly_selected.joblib",
        reports_dir / "anomaly_evaluation.json",
    )
    scored = score_anomalies(readings, anomaly_bundle)

    forecast_model, forecast_metrics = train_forecast_model(
        readings,
        artifacts_dir / "forecast_selected.joblib",
        reports_dir / "forecast_evaluation.json",
    )
    benchmark = build_benchmark(branches, readings)
    recommendations = build_recommendations(branches, scored, benchmark)

    anomaly_report_columns = [
        "branch_id", "date", "resource", "consumption", "consumption_per_m2",
        "consumption_per_visitor", "peer_ratio_m2", "history_ratio",
        "anomaly_score", "is_anomaly", "anomaly_severity", "anomaly_model",
        "is_synthetic_anomaly", "synthetic_anomaly_type",
    ]
    scored[anomaly_report_columns].to_csv(
        reports_dir / "anomaly_scores.csv", index=False
    )
    benchmark.to_csv(reports_dir / "benchmark.csv", index=False)
    recommendations.to_csv(reports_dir / "recommendations.csv", index=False)
    forecast = forecast_latest(readings, forecast_model)
    forecast.to_csv(reports_dir / "forecast.csv", index=False)

    anomaly_metrics = anomaly_bundle["evaluation"]
    metrics = {
        "data_quality": quality,
        "anomaly_detection": anomaly_metrics,
        "forecasting": forecast_metrics,
        "outputs": {
            "anomaly_scores": "reports/anomaly_scores.csv",
            "forecast": "reports/forecast.csv",
            "benchmark": "reports/benchmark.csv",
            "recommendations": "reports/recommendations.csv",
        },
        "dataset": {
            "branches": int(branches.branch_id.nunique()),
            "reading_rows": int(len(readings)),
            "maintenance_rows": int(len(maintenance)),
            "date_min": str(pd.to_datetime(readings.date).min().date()),
            "date_max": str(pd.to_datetime(readings.date).max().date()),
            "synthetic_anomaly_rate": float(readings.is_synthetic_anomaly.mean()),
        },
        "disclaimer": (
            "Все показатели рассчитаны на синтетических демонстрационных данных. "
            "Они не являются оценкой качества на реальных отделениях Почты России."
        ),
    }
    (reports_dir / "metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return metrics


def load_artifacts(artifacts_dir=ARTIFACTS):
    p = Path(artifacts_dir)
    anomaly = joblib.load(p / "anomaly_selected.joblib")
    forecast_bundle = joblib.load(p / "forecast_selected.joblib")
    return {"anomaly": anomaly, "forecast": forecast_bundle["model"]}


def score_readings(readings, models):
    return score_anomalies(readings, models["anomaly"])


def forecast_next_month(readings, models):
    return forecast_latest(readings, models["forecast"])


def build_benchmark_for_app(branches, readings):
    return build_benchmark(branches, readings)


def build_recommendations_for_app(branches, scored, benchmark):
    return build_recommendations(branches, scored, benchmark)
