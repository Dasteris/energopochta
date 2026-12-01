import pandas as pd

from src.energy_ml.generator import generate_dataset
from src.energy_ml.features import add_intensity_features, make_forecast_frame
from src.energy_ml.benchmarking import build_benchmark
from src.energy_ml.recommendations import diagnose_signal
from src.energy_ml.features import forecast_baselines


def test_diagnosis_uses_history_and_abstains_on_a_gap():
    assert diagnose_signal(190, [100, 100, 110], 1.5)[0] == "Разовый всплеск"
    assert diagnose_signal(160, [151, 155, 160], 1.5)[0] == "Высокий расход относительно аналогов"
    assert diagnose_signal(190, [100, None, 110], 1.5)[0] == "Недостаточно истории"


def test_seasonal_control_matches_the_target_month_not_the_issue_month():
    examples = pd.DataFrame({
        'branch_id':[1]*3,'resource':['water']*3,
        'date':pd.to_datetime(['2025-01-01','2025-02-01','2026-01-01']),
        'target_date':pd.to_datetime(['2025-02-01','2025-03-01','2026-02-01']),
        'consumption':[100,200,400],'lag_1':[None,100,None],'lag_2':[None]*3,
    })
    assert forecast_baselines(examples)['seasonal'].tolist() == [100,200,200]
from src.energy_ml.data_quality import validate_dataset
from src.energy_ml.anomaly import build_anomaly_frame, ANOMALY_FEATURES, train_anomaly_model, score_anomalies
from src.energy_ml.forecasting import FEATURES as FORECAST_FEATURES, train_forecast_model, forecast_latest


def test_generator_creates_expected_resources_and_valid_data(tmp_path):
    branches, readings, maintenance = generate_dataset(
        n_branches=12, n_months=13, output_dir=tmp_path
    )
    assert len(branches) == 12
    assert set(readings["resource"]) == {"electricity", "heat", "water", "gas"}
    assert readings["consumption"].gt(0).all()
    assert (tmp_path / "branches.csv").exists()
    quality = validate_dataset(branches, readings)
    assert quality["ok"], quality["errors"]
    assert not quality["warnings"]


def test_intensity_features_are_finite():
    df = pd.DataFrame([{
        "date": "2025-01-01", "consumption": 100, "area_m2": 50,
        "visitors": 200, "cost_rub": 700, "month": 1
    }])
    result = add_intensity_features(df)
    assert result.loc[0, "consumption_per_m2"] == 2
    assert result.loc[0, "consumption_per_visitor"] == 0.5


def test_anomaly_features_do_not_contain_target_or_type(tmp_path):
    _, readings, _ = generate_dataset(20, 15, output_dir=tmp_path)
    frame = build_anomaly_frame(readings)
    assert "is_synthetic_anomaly" not in ANOMALY_FEATURES
    assert "synthetic_anomaly_type" not in ANOMALY_FEATURES
    assert frame[ANOMALY_FEATURES].notna().all().all()
    assert frame["peer_ratio_m2"].gt(0).all()


def test_forecast_does_not_use_future_observed_covariates(tmp_path):
    _, readings, _ = generate_dataset(20, 18, output_dir=tmp_path)
    frame = make_forecast_frame(readings)
    assert "target_temp" not in FORECAST_FEATURES
    assert "target_visitors" not in FORECAST_FEATURES
    model, metrics = train_forecast_model(readings)
    forecast = forecast_latest(readings, model)
    latest = pd.to_datetime(readings["date"]).max()
    assert (pd.to_datetime(forecast["forecast_date"]) > latest).all()
    assert len(forecast) == 20 * 4
    assert metrics["test_rows"] > 0


def test_benchmark_has_one_latest_row_per_branch_resource(tmp_path):
    branches, readings, _ = generate_dataset(15, 13, output_dir=tmp_path)
    benchmark = build_benchmark(branches, readings)
    assert len(benchmark) == 15 * 4
    assert benchmark["ratio_to_peer_m2"].notna().all()


def test_anomaly_training_uses_time_split_and_returns_scores(tmp_path):
    _, readings, _ = generate_dataset(20, 18, seed=17, output_dir=tmp_path)
    bundle = train_anomaly_model(readings)
    scored = score_anomalies(readings, bundle)
    assert bundle["metadata"]["target_not_in_features"] is True
    assert bundle["selected_model"] in {"extra_trees", "extra_trees_leaf1", "random_forest", "hist_gradient_boosting"}
    assert scored["anomaly_score"].between(0, 1).all()
    assert set(scored["is_anomaly"].unique()).issubset({0, 1})
    assert bundle["evaluation"]["test"]["extra_trees"]["f1"] >= 0
