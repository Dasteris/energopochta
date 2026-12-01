from __future__ import annotations

from pathlib import Path
import json

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .features import add_intensity_features
from .data_quality import validate_dataset
from .config import DATA_RAW, REPORTS


def run_eda(data_dir=DATA_RAW, reports_dir=REPORTS) -> dict:
    data_dir, reports_dir = Path(data_dir), Path(reports_dir)
    out = reports_dir / "eda"
    out.mkdir(parents=True, exist_ok=True)
    branches = pd.read_csv(data_dir / "branches.csv")
    readings = pd.read_csv(data_dir / "readings.csv", parse_dates=["date"])
    df = add_intensity_features(readings)
    quality = validate_dataset(branches, readings)

    # 1. Resource distributions (one file per resource).
    for resource, part in df.groupby("resource"):
        fig, ax = plt.subplots(figsize=(8, 4.5))
        ax.hist(part["consumption_per_m2"], bins=45, alpha=0.85)
        ax.set_title(f"Удельное потребление: {resource}")
        ax.set_xlabel("Потребление на м²")
        ax.set_ylabel("Количество наблюдений")
        fig.tight_layout()
        fig.savefig(out / f"distribution_{resource}.png", dpi=150)
        plt.close(fig)

    # 2. Monthly median consumption, separately for each resource.
    monthly = df.groupby(["date", "resource"])["consumption_per_m2"].median().reset_index()
    for resource, part in monthly.groupby("resource"):
        fig, ax = plt.subplots(figsize=(8, 4.5))
        ax.plot(part["date"], part["consumption_per_m2"], marker="o")
        ax.set_title(f"Медианное удельное потребление по месяцам: {resource}")
        ax.set_xlabel("Месяц")
        ax.set_ylabel("Медиана потребления на м²")
        fig.autofmt_xdate()
        fig.tight_layout()
        fig.savefig(out / f"monthly_{resource}.png", dpi=150)
        plt.close(fig)

    # 3. Normal/anomaly distributions.
    fig, ax = plt.subplots(figsize=(8, 4.5))
    labels = ["Норма", "Синтетическая аномалия"]
    values = [
        df.loc[df["is_synthetic_anomaly"] == 0, "consumption_per_m2"],
        df.loc[df["is_synthetic_anomaly"] == 1, "consumption_per_m2"],
    ]
    ax.boxplot(values, tick_labels=labels, showfliers=False)
    ax.set_title("Удельное потребление: норма и синтетические аномалии")
    ax.set_ylabel("Потребление на м²")
    fig.tight_layout()
    fig.savefig(out / "normal_vs_anomaly.png", dpi=150)
    plt.close(fig)

    # 4. Correlation heatmap (numeric variables only).
    numeric_cols = [
        "consumption", "consumption_per_m2", "consumption_per_visitor",
        "area_m2", "visitors", "temperature_c", "night_share", "tariff", "cost_rub",
    ]
    corr = df[numeric_cols].corr(numeric_only=True)
    fig, ax = plt.subplots(figsize=(9, 7))
    image = ax.imshow(corr, vmin=-1, vmax=1, aspect="auto")
    ax.set_xticks(range(len(numeric_cols)), numeric_cols, rotation=55, ha="right")
    ax.set_yticks(range(len(numeric_cols)), numeric_cols)
    ax.set_title("Корреляции числовых признаков")
    fig.colorbar(image, ax=ax, fraction=0.046, pad=0.04)
    fig.tight_layout()
    fig.savefig(out / "correlation_heatmap.png", dpi=150)
    plt.close(fig)

    # 5. Summary tables.
    resource_stats = df.groupby("resource").agg(
        rows=("consumption", "size"),
        mean_consumption=("consumption", "mean"),
        median_consumption=("consumption", "median"),
        median_per_m2=("consumption_per_m2", "median"),
        anomaly_rate=("is_synthetic_anomaly", "mean"),
        mean_cost_rub=("cost_rub", "mean"),
    ).reset_index()
    anomaly_types = (
        df.loc[df["is_synthetic_anomaly"] == 1, "synthetic_anomaly_type"]
        .value_counts(dropna=False).rename_axis("type").reset_index(name="count")
    )
    type_stats = df.groupby("branch_type").agg(
        branches=("branch_id", "nunique"),
        median_area_m2=("area_m2", "median"),
        median_visitors=("visitors", "median"),
    ).reset_index()

    report = {
        "data_quality": quality,
        "resource_stats": resource_stats.to_dict(orient="records"),
        "anomaly_types": anomaly_types.to_dict(orient="records"),
        "branch_type_stats": type_stats.to_dict(orient="records"),
        "missing_values_readings": readings.isna().sum().to_dict(),
        "duplicate_readings": int(readings.duplicated(["branch_id", "date", "resource"]).sum()),
        "correlation": corr.round(4).to_dict(),
        "interpretation": [
            "Распределения и временные графики описывают только искусственно созданную выборку.",
            "Аномалии генерируются известными сценариями; качество модели на них не доказывает качество на реальных ОПС.",
            "Сравнивать абсолютные значения разных ресурсов нельзя из-за разных единиц измерения.",
        ],
    }
    (out / "eda_summary.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    resource_stats.to_csv(out / "resource_statistics.csv", index=False)
    anomaly_types.to_csv(out / "anomaly_types.csv", index=False)
    type_stats.to_csv(out / "branch_type_statistics.csv", index=False)

    md = [
        "# EDA — исследование синтетических данных",
        "",
        f"- Отделений: {len(branches):,}",
        f"- Показаний: {len(readings):,}",
        f"- Период: {pd.to_datetime(readings.date).min().date()} — {pd.to_datetime(readings.date).max().date()}",
        f"- Доля синтетических аномалий: {readings.is_synthetic_anomaly.mean():.2%}",
        f"- Проверка целостности: {'пройдена' if quality['ok'] else 'есть ошибки'}",
        "",
        "## Статистика по ресурсам",
        resource_stats.to_string(index=False),
        "",
        "## Типы аномалий",
        anomaly_types.to_string(index=False),
        "",
        "## Контроль качества",
        json.dumps(quality, ensure_ascii=False, indent=2),
        "",
        "## Ограничения",
        "- Данные синтетические и не являются фактическими данными Почты России.",
        "- Наблюдаемая структура зависит от правил генератора.",
        "- Графики служат для проверки внутренней согласованности данных и разработки моделей.",
    ]
    (out / "EDA_REPORT.md").write_text("\n".join(md), encoding="utf-8")
    return report
