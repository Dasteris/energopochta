from __future__ import annotations

import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import (
    ExtraTreesClassifier,
    HistGradientBoostingClassifier,
    IsolationForest,
    RandomForestClassifier,
)
from sklearn.metrics import (
    average_precision_score,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)

from .features import add_intensity_features

ANOMALY_FEATURES = [
    "consumption_per_m2",
    "consumption_per_visitor",
    "night_share",
    "temperature_c",
    "month_sin",
    "month_cos",
    "peer_ratio_m2",
    "peer_ratio_visitor",
    "history_ratio",
    "history_ratio_12",
    "month_change_ratio",
    "history_robust_z",
    "log_consumption_per_m2",
    "area_m2",
    "visitors",
]

def build_anomaly_frame(readings: pd.DataFrame, *, preserve_context_na: bool = False) -> pd.DataFrame:
    """Create point-in-time-safe features; labels are never used as predictors."""
    df = add_intensity_features(readings).copy()
    df = df.sort_values(["branch_id", "resource", "date"]).reset_index(drop=True)

    peer_keys = ["date", "resource", "branch_type", "climate_zone"]
    peer = df.groupby(peer_keys, dropna=False)
    peer_median_m2 = peer["consumption_per_m2"].transform("median")
    peer_median_visitor = peer["consumption_per_visitor"].transform("median")
    df["peer_ratio_m2"] = df["consumption_per_m2"] / peer_median_m2.clip(lower=1e-8)
    df["peer_ratio_visitor"] = (
        df["consumption_per_visitor"] / peer_median_visitor.clip(lower=1e-8)
    )

    group = df.groupby(["branch_id", "resource"], sort=False)
    previous_consumption = group["consumption"].shift(1)
    prior = previous_consumption.groupby([df["branch_id"], df["resource"]], sort=False)
    last_six = prior.rolling(6, min_periods=3)
    prior_median = last_six.median().droplevel([0,1])
    prior_median_12 = prior.rolling(12, min_periods=3).median().droplevel([0,1])
    # The original MAD used np.median on the raw rolling window and therefore
    # propagated the initial missing lag until all six prior values exist.
    windows = np.column_stack([group["consumption"].shift(lag).to_numpy() for lag in range(1, 7)])
    enough = np.isfinite(windows).all(axis=1)
    prior_mad = np.full(len(df), np.nan)
    prior_mad[enough] = np.median(
        np.abs(windows[enough] - prior_median.to_numpy()[enough, None]), axis=1
    )
    df["history_ratio"] = df["consumption"] / prior_median.clip(lower=1e-8)
    df["history_ratio_12"] = df["consumption"] / prior_median_12.clip(lower=1e-8)
    df["month_change_ratio"] = df["consumption"] / previous_consumption.clip(lower=1e-8)
    df["history_robust_z"] = (
        (df["consumption"] - prior_median) / np.maximum(1e-6, 1.4826 * prior_mad)
    )
    # At the start of a series there is not enough history. Cross-sectional peers
    # are used as a fallback rather than filling with a label-dependent value.
    df["history_ratio"] = df["history_ratio"].replace([np.inf, -np.inf], np.nan)
    df["history_ratio"] = df["history_ratio"].fillna(df["peer_ratio_m2"])
    df["history_ratio_12"] = df["history_ratio_12"].replace([np.inf, -np.inf], np.nan)
    df["history_ratio_12"] = df["history_ratio_12"].fillna(df["peer_ratio_m2"])
    df["month_change_ratio"] = df["month_change_ratio"].replace([np.inf, -np.inf], np.nan)
    df["month_change_ratio"] = df["month_change_ratio"].fillna(df["peer_ratio_m2"])
    df["history_robust_z"] = df["history_robust_z"].replace([np.inf, -np.inf], np.nan)
    df["history_robust_z"] = df["history_robust_z"].fillna(
        np.log(df["peer_ratio_m2"].clip(lower=1e-8))
    )
    df["log_consumption_per_m2"] = np.log1p(df["consumption_per_m2"].clip(lower=0))
    fill_columns = [column for column in ANOMALY_FEATURES
                    if not preserve_context_na or column not in ('temperature_c', 'night_share')]
    df[ANOMALY_FEATURES] = df[ANOMALY_FEATURES].replace([np.inf, -np.inf], np.nan)
    df[fill_columns] = df[fill_columns].fillna(0)
    return df


def _metrics(y_true, scores, threshold) -> dict:
    pred = (np.asarray(scores) >= threshold).astype(int)
    result = {
        "threshold": float(threshold),
        "precision": float(precision_score(y_true, pred, zero_division=0)),
        "recall": float(recall_score(y_true, pred, zero_division=0)),
        "f1": float(f1_score(y_true, pred, zero_division=0)),
        "confusion_matrix": confusion_matrix(y_true, pred).tolist(),
        "positive_rate_predicted": float(pred.mean()),
    }
    if len(np.unique(y_true)) == 2:
        result["pr_auc"] = float(average_precision_score(y_true, scores))
        result["roc_auc"] = float(roc_auc_score(y_true, scores))
    return result


def _best_f1_threshold(y_true, scores) -> tuple[float, float]:
    # Threshold is selected only on validation data, never on the final test set.
    candidates = np.unique(np.quantile(scores, np.linspace(0.50, 0.995, 150)))
    best = (0.5, -1.0)
    for threshold in candidates:
        f1 = f1_score(y_true, scores >= threshold, zero_division=0)
        if f1 > best[1]:
            best = (float(threshold), float(f1))
    return best


def _chronological_masks(df: pd.DataFrame):
    dates = np.array(sorted(pd.to_datetime(df["date"]).unique()))
    if len(dates) < 10:
        raise ValueError("Для временной оценки аномалий нужно не менее 10 месяцев истории.")
    train_end = max(1, int(len(dates) * 0.70))
    val_end = max(train_end + 1, int(len(dates) * 0.85))
    train_dates, val_dates, test_dates = dates[:train_end], dates[train_end:val_end], dates[val_end:]
    date_col = pd.to_datetime(df["date"])
    return date_col.isin(train_dates), date_col.isin(val_dates), date_col.isin(test_dates), {
        "train_start": str(pd.Timestamp(train_dates[0]).date()),
        "train_end": str(pd.Timestamp(train_dates[-1]).date()),
        "validation_start": str(pd.Timestamp(val_dates[0]).date()),
        "validation_end": str(pd.Timestamp(val_dates[-1]).date()),
        "test_start": str(pd.Timestamp(test_dates[0]).date()),
        "test_end": str(pd.Timestamp(test_dates[-1]).date()),
    }


def train_anomaly_model(readings: pd.DataFrame, artifact_path=None, report_path=None):
    """
    Compare an unsupervised Isolation Forest with supervised models.
    The synthetic target is used only for supervised training and evaluation;
    it is excluded from all feature columns.
    """
    df = build_anomaly_frame(readings)
    y = df["is_synthetic_anomaly"].astype(int).to_numpy()
    train_mask, val_mask, test_mask, split_info = _chronological_masks(df)
    X = df[ANOMALY_FEATURES]

    candidates = {
        "extra_trees": ExtraTreesClassifier(
            n_estimators=350, min_samples_leaf=2, max_features=0.9,
            class_weight="balanced", random_state=42, n_jobs=-1,
        ),
        "extra_trees_leaf1": ExtraTreesClassifier(
            n_estimators=450, min_samples_leaf=1, max_features=0.9,
            class_weight="balanced", random_state=43, n_jobs=-1,
        ),
        "random_forest": RandomForestClassifier(
            n_estimators=350, min_samples_leaf=2, max_features="sqrt",
            class_weight="balanced_subsample", random_state=44, n_jobs=-1,
        ),
        "hist_gradient_boosting": HistGradientBoostingClassifier(
            max_iter=180, learning_rate=0.08, max_leaf_nodes=15,
            l2_regularization=1.0, random_state=42,
        ),
    }

    validation_results = {}
    fitted = {}
    for name, model in candidates.items():
        model.fit(X.loc[train_mask], y[train_mask])
        val_scores = model.predict_proba(X.loc[val_mask])[:, 1]
        threshold, val_f1 = _best_f1_threshold(y[val_mask], val_scores)
        validation_results[name] = {"threshold": threshold, "validation_f1": val_f1}
        fitted[name] = model

    # Unsupervised benchmark, trained only on the training period and normal rows.
    iforest = IsolationForest(
        n_estimators=300, contamination="auto", max_samples="auto",
        random_state=42, n_jobs=-1,
    )
    iforest.fit(X.loc[train_mask & (y == 0)])
    if_val_scores = -iforest.decision_function(X.loc[val_mask])
    if_threshold, if_val_f1 = _best_f1_threshold(y[val_mask], if_val_scores)
    validation_results["isolation_forest"] = {
        "threshold": if_threshold, "validation_f1": if_val_f1
    }

    best_name = max(validation_results, key=lambda n: validation_results[n]["validation_f1"])
    best_threshold = validation_results[best_name]["threshold"]

    test_results = {}
    for name, model in fitted.items():
        scores = model.predict_proba(X.loc[test_mask])[:, 1]
        test_results[name] = _metrics(y[test_mask], scores, validation_results[name]["threshold"])
    if_test_scores = -iforest.decision_function(X.loc[test_mask])
    test_results["isolation_forest"] = _metrics(
        y[test_mask], if_test_scores, validation_results["isolation_forest"]["threshold"]
    )

    # Transparent rule baseline; thresholds are fixed before looking at test labels.
    rule_scores = np.maximum.reduce([
        np.clip((df.loc[test_mask, "peer_ratio_m2"].to_numpy() - 1.25) / 0.75, 0, 1),
        np.clip((df.loc[test_mask, "history_ratio"].to_numpy() - 1.25) / 0.75, 0, 1),
        np.clip((df.loc[test_mask, "night_share"].to_numpy() - 0.40) / 0.40, 0, 1),
    ])
    test_results["rules_baseline"] = _metrics(y[test_mask], rule_scores, 0.5)

    # Keep the same fitted model and threshold that produced the reported test metrics.
    # This avoids silently changing score calibration between evaluation and deployment.
    bundle = {
        "models": {best_name: fitted[best_name]},
        "selected_model": best_name,
        "threshold": float(best_threshold),
        "features": ANOMALY_FEATURES,
        "metadata": {
            "training_type": "supervised synthetic-scenario classifier",
            "target": "is_synthetic_anomaly",
            "target_not_in_features": True,
            "split": split_info,
            "validation": validation_results,
        },
    }
    if artifact_path:
        joblib.dump(bundle, artifact_path, compress=3)

    selected_test_scores = fitted[best_name].predict_proba(X.loc[test_mask])[:, 1]
    selected_test_pred = selected_test_scores >= best_threshold
    test_slice = df.loc[test_mask].copy()
    test_slice["prediction"] = selected_test_pred.astype(int)
    anomaly_type_recall = {}
    for anomaly_type, part in test_slice[test_slice["is_synthetic_anomaly"] == 1].groupby("synthetic_anomaly_type"):
        anomaly_type_recall[str(anomaly_type)] = {
            "count": int(len(part)),
            "recall": float(part["prediction"].mean()),
        }

    report = {
        "selected_model": best_name,
        "test_recall_by_synthetic_type": anomaly_type_recall,
        "selected_threshold": float(best_threshold),
        "validation": validation_results,
        "test": test_results,
        "split": split_info,
        "test_rows": int(test_mask.sum()),
        "test_anomaly_rate": float(y[test_mask].mean()),
        "features": ANOMALY_FEATURES,
        "note": (
            "Тестовый период не использовался для обучения или выбора порога. "
            "Оценка относится только к синтетическим сценариям, не к реальным ОПС."
        ),
    }
    if report_path:
        Path(report_path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    bundle["evaluation"] = report
    return bundle


def score_anomalies(readings: pd.DataFrame, model_bundle) -> pd.DataFrame:
    df = build_anomaly_frame(readings, preserve_context_na=True)
    selected = model_bundle.get("selected_model")
    if selected not in model_bundle.get("models", {}):
        raise ValueError("В артефакте не найдена выбранная модель аномалий.")
    model = model_bundle["models"][selected]
    scores = model.predict_proba(df[ANOMALY_FEATURES])[:, 1]
    df["anomaly_score"] = scores
    df["is_anomaly"] = (scores >= float(model_bundle["threshold"])).astype(int)
    df["anomaly_severity"] = pd.cut(
        df["anomaly_score"], bins=[-np.inf, 0.35, 0.65, np.inf],
        labels=["low", "medium", "high"]
    ).astype(str)
    df["anomaly_model"] = selected
    return df

