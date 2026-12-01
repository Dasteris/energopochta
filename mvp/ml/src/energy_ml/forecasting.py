from __future__ import annotations

from pathlib import Path
import json

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import RandomForestRegressor, HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.metrics import mean_absolute_error, mean_squared_error
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder

NUMERIC = [
    "consumption", "lag_1", "lag_2", "lag_12", "rolling_mean_3",
    "area_m2", "current_visitors", "current_temperature_c", "target_month",
    "night_share",
]
CATEGORICAL = ["resource", "branch_type", "region", "climate_zone"]
FEATURES = NUMERIC + CATEGORICAL


def _build_model(kind: str):
    numeric = Pipeline([("imputer", SimpleImputer(strategy="median", keep_empty_features=True))])
    categorical = Pipeline([
        ("imputer", SimpleImputer(strategy="most_frequent")),
        ("onehot", OneHotEncoder(handle_unknown="ignore")),
    ])
    prep = ColumnTransformer([
        ("num", numeric, NUMERIC),
        ("cat", categorical, CATEGORICAL),
    ])
    if kind == "random_forest":
        estimator = RandomForestRegressor(
            n_estimators=100, max_depth=12, min_samples_leaf=3,
            max_features=0.9, random_state=42, n_jobs=-1,
        )
    elif kind == "hist_gradient_boosting":
        # HGB requires dense input; one-hot size is small for this dataset.
        categorical_dense = Pipeline([
            ("imputer", SimpleImputer(strategy="most_frequent")),
            ("onehot", OneHotEncoder(handle_unknown="ignore", sparse_output=False)),
        ])
        prep = ColumnTransformer([
            ("num", numeric, NUMERIC),
            ("cat", categorical_dense, CATEGORICAL),
        ])
        estimator = HistGradientBoostingRegressor(
            max_iter=180, learning_rate=0.07, max_leaf_nodes=20,
            l2_regularization=1.0, random_state=42,
        )
    else:
        raise ValueError(f"Unknown forecasting model: {kind}")
    return Pipeline([("prep", prep), ("model", estimator)])


def _resource_metrics(y_true, pred, baseline):
    denom = np.maximum(np.abs(y_true), 1e-8)
    return {
        "model_mae": float(mean_absolute_error(y_true, pred)),
        "baseline_mae": float(mean_absolute_error(y_true, baseline)),
        "model_rmse": float(mean_squared_error(y_true, pred) ** 0.5),
        "wape_percent": float(np.abs(y_true - pred).sum() / max(np.abs(y_true).sum(), 1e-8) * 100),
        "smape_percent": float(np.mean(
            2 * np.abs(y_true - pred) / np.maximum(np.abs(y_true) + np.abs(pred), 1e-8)
        ) * 100),
        "median_actual": float(np.median(y_true)),
        "test_rows": int(len(y_true)),
    }


def train_forecast_model(readings: pd.DataFrame, artifact_path=None, report_path=None):
    from .features import make_forecast_frame, forecast_baselines

    frame = make_forecast_frame(readings)
    baselines = forecast_baselines(frame)
    frame = frame.dropna(subset=["lag_1", "lag_2", "target_next", "target_date"]).copy()
    dates = np.array(sorted(pd.to_datetime(frame["target_date"]).unique()))
    if len(dates) < 6:
        raise ValueError("Для временной оценки прогноза нужно не менее 6 целевых месяцев.")
    train_end = max(1, int(len(dates) * 0.60))
    val_end = max(train_end + 1, int(len(dates) * 0.80))
    train_dates, val_dates, test_dates = dates[:train_end], dates[train_end:val_end], dates[val_end:]
    target_dates = pd.to_datetime(frame["target_date"])
    train = frame[target_dates.isin(train_dates)]
    val = frame[target_dates.isin(val_dates)]
    test = frame[target_dates.isin(test_dates)]
    if train.empty or val.empty or test.empty:
        raise ValueError("Не удалось сформировать непустые train/validation/test периоды.")

    models = {}
    validation = {}
    for kind in ("random_forest", "hist_gradient_boosting"):
        model = _build_model(kind)
        model.fit(train[FEATURES], train["target_next"])
        pred = np.maximum(0, model.predict(val[FEATURES]))
        # Choose by mean normalized MAE so large-unit resources do not dominate.
        val_metrics = []
        for resource, idx in val.groupby("resource").groups.items():
            actual = val.loc[idx, "target_next"].to_numpy()
            predicted = pred[val.index.get_indexer(idx)]
            val_metrics.append(mean_absolute_error(actual, predicted) / max(np.median(actual), 1e-8))
        validation[kind] = {"mean_normalized_mae": float(np.mean(val_metrics))}
        models[kind] = model

    selected = min(validation, key=lambda k: validation[k]["mean_normalized_mae"])
    model = models[selected]
    test_pred = np.maximum(0, model.predict(test[FEATURES]))
    baseline = baselines.loc[test.index,"seasonal"].to_numpy()
    per_resource = {}
    for resource, idx in test.groupby("resource").groups.items():
        positions = test.index.get_indexer(idx)
        actual = test.loc[idx, "target_next"].to_numpy()
        per_resource[resource] = _resource_metrics(actual, test_pred[positions], baseline[positions])

    metrics = {
        "selected_model": selected,
        "validation": validation,
        "per_resource": per_resource,
        "split": {
            "train_start": str(pd.Timestamp(train_dates[0]).date()),
            "train_end": str(pd.Timestamp(train_dates[-1]).date()),
            "validation_start": str(pd.Timestamp(val_dates[0]).date()),
            "validation_end": str(pd.Timestamp(val_dates[-1]).date()),
            "test_start": str(pd.Timestamp(test_dates[0]).date()),
            "test_end": str(pd.Timestamp(test_dates[-1]).date()),
        },
        "test_rows": int(len(test)),
        "note": (
            "Временное разделение по целевому месяцу. Будущие фактические температура "
            "и посещаемость не используются как признаки. Тариф для оценки стоимости "
            "в прогнозе предполагается неизменным. Данные синтетические."
        ),
    }
    if artifact_path:
        joblib.dump({"model": model, "features": FEATURES, "selected_model": selected}, artifact_path, compress=3)
    if report_path:
        Path(report_path).write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    return model, metrics


def forecast_latest(readings: pd.DataFrame, model) -> pd.DataFrame:
    from .features import make_forecast_frame

    frame = make_forecast_frame(readings)
    latest = frame.sort_values("date").groupby(["branch_id", "resource"]).tail(1).copy()
    latest = latest.dropna(subset=["lag_1", "lag_2"])
    latest["forecast_consumption"] = np.maximum(0, model.predict(latest[FEATURES]))
    latest["forecast_date"] = latest["date"] + pd.offsets.MonthBegin(1)
    # The latest known tariff is used as a transparent hold-constant assumption.
    latest["forecast_cost_rub"] = latest["forecast_consumption"] * latest["tariff"]
    latest["tariff_assumption"] = "Последний известный тариф без изменения"
    return latest[[
        "branch_id", "resource", "forecast_date", "forecast_consumption",
        "tariff", "forecast_cost_rub", "tariff_assumption"
    ]]
