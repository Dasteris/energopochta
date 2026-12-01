from __future__ import annotations

import numpy as np
import pandas as pd
from pathlib import Path

from .config import DATA_RAW, RANDOM_STATE, RESOURCES

REGIONS = [
    ("Центральный", "temperate"),
    ("Северо-Западный", "cold"),
    ("Южный", "warm"),
    ("Приволжский", "temperate"),
    ("Уральский", "cold"),
    ("Сибирский", "cold"),
    ("Дальневосточный", "cold"),
    ("Северо-Кавказский", "warm"),
    ("Черноземный", "temperate"),
    ("Поволжский", "temperate"),
]
BRANCH_TYPES = ["городское", "сельское", "сортировочное", "малое"]
TARIFF_RANGES = {
    "electricity": (6.0, 9.5),
    "heat": (1800.0, 3200.0),
    "water": (35.0, 75.0),
    "gas": (7.0, 12.0),
}

def _temperature(climate: str, month: int, rng: np.random.Generator) -> float:
    seasonal = 12 * np.cos(2 * np.pi * (month - 7) / 12)
    offset = {"cold": -8, "temperate": 0, "warm": 8}[climate]
    return float(offset + seasonal + rng.normal(0, 2.0))

def generate_dataset(
    n_branches: int = 500,
    n_months: int = 24,
    start: str = "2025-01-01",
    seed: int = RANDOM_STATE,
    output_dir: Path = DATA_RAW,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Создаёт связанные синтетические таблицы и сохраняет их в CSV."""
    rng = np.random.default_rng(seed)
    output_dir.mkdir(parents=True, exist_ok=True)

    branches = []
    for i in range(n_branches):
        region, climate = REGIONS[i % len(REGIONS)]
        btype = rng.choice(BRANCH_TYPES, p=[0.48, 0.25, 0.08, 0.19])
        area = float(rng.integers(45, 650) if btype != "сортировочное" else rng.integers(500, 1800))
        visitors = int(max(100, area * rng.uniform(1.8, 5.5)))
        branches.append({
            "branch_id": 100000 + i,
            "branch_name": f"ОПС {100000 + i}",
            "region": region,
            "climate_zone": climate,
            "branch_type": btype,
            "area_m2": round(area, 1),
            "floors": int(rng.integers(1, 4)),
            "open_hours_per_day": int(rng.choice([8, 9, 10, 12])),
            "monthly_visitors": visitors,
            "responsible": f"Ответственный {i % 35 + 1}",
        })
    branches_df = pd.DataFrame(branches)

    dates = pd.date_range(start=start, periods=n_months, freq="MS")
    tariff_rows = []
    for region, _ in REGIONS:
        for resource, (low, high) in TARIFF_RANGES.items():
            tariff_rows.append({
                "region": region,
                "resource": resource,
                "tariff": round(float(rng.uniform(low, high)), 2),
            })
    tariffs = pd.DataFrame(tariff_rows)

    tariff_lookup = tariffs.set_index(["region", "resource"])["tariff"].to_dict()
    readings = []
    for branch in branches:
        area = branch["area_m2"]
        visitors_base = branch["monthly_visitors"]
        climate = branch["climate_zone"]
        btype = branch["branch_type"]
        type_factor = {"городское": 1.0, "сельское": 0.88, "сортировочное": 1.55, "малое": 0.72}[btype]

        # Сценарии формируются эпизодами: gradual_overuse действительно длится
        # несколько месяцев, а не является одиночным скачком.
        anomaly_plan = {}
        for resource in RESOURCES:
            anomaly_plan[resource] = {}
            month_idx = 0
            while month_idx < len(dates):
                if rng.random() >= 0.035:
                    month_idx += 1
                    continue
                scenario = str(rng.choice(
                    ["sudden_spike", "gradual_overuse", "off_hours", "meter_error"],
                    p=[0.42, 0.28, 0.20, 0.10],
                ))
                if scenario == "sudden_spike":
                    factors = [float(rng.uniform(1.55, 2.15))]
                elif scenario == "gradual_overuse":
                    factors = [1.22, 1.38, 1.55]
                elif scenario == "off_hours":
                    factors = [float(rng.uniform(1.35, 1.55)) for _ in range(2)]
                else:
                    factors = [float(rng.choice([0.25, 2.8]))]
                for offset, factor in enumerate(factors):
                    target_idx = month_idx + offset
                    if target_idx >= len(dates):
                        break
                    if target_idx not in anomaly_plan[resource]:
                        anomaly_plan[resource][target_idx] = {
                            "type": scenario,
                            "factor": factor,
                        }
                month_idx += len(factors)

        for month_idx, date in enumerate(dates):
            month = date.month
            visitors = int(max(50, visitors_base * rng.uniform(0.78, 1.22)))
            temp = _temperature(climate, month, rng)
            heating_factor = max(0.12, (18 - temp) / 22)
            seasonal_electric = 1 + 0.08 * np.cos(2 * np.pi * (month - 1) / 12)

            base = {
                "electricity": (area * 7.2 + visitors * 0.045) * type_factor * seasonal_electric,
                "heat": (area * 0.030 * heating_factor + 0.03) * type_factor,
                "water": (visitors * 0.022 + area * 0.012) * type_factor,
                "gas": (area * 0.020 * heating_factor + 0.02) * type_factor,
            }
            for resource, expected in base.items():
                noise = rng.normal(1.0, 0.055)
                consumption = max(0.01, expected * noise)
                night_share = float(np.clip(rng.normal(
                    0.22 if resource == "electricity" else 0.06, 0.025
                ), 0.01, 0.95))

                event = anomaly_plan[resource].get(month_idx)
                is_anomaly = event is not None
                anomaly_type = event["type"] if event else "none"
                if event:
                    consumption *= event["factor"]
                    if anomaly_type == "off_hours":
                        night_share = float(rng.uniform(0.48, 0.78))

                tariff = float(tariff_lookup[(branch["region"], resource)])
                consumption = round(float(consumption), 3)
                readings.append({
                    "branch_id": branch["branch_id"],
                    "date": date,
                    "year": date.year,
                    "month": month,
                    "resource": resource,
                    "consumption": consumption,
                    "tariff": tariff,
                    "cost_rub": round(float(consumption * tariff), 2),
                    "visitors": visitors,
                    "temperature_c": round(temp, 2),
                    "night_share": round(night_share, 4),
                    "is_synthetic_anomaly": int(is_anomaly),
                    "synthetic_anomaly_type": anomaly_type,
                })

    readings_df = pd.DataFrame(readings).merge(
        branches_df[["branch_id", "area_m2", "region", "branch_type", "climate_zone"]],
        on="branch_id", how="left"
    )

    work_types = ["ТО оборудования", "Поверка счётчика", "Ремонт", "Уборка"]
    maintenance = []
    for branch in branches:
        for _ in range(int(rng.integers(3, 8))):
            due = dates[int(rng.integers(0, len(dates)))] + pd.Timedelta(days=int(rng.integers(0, 27)))
            maintenance.append({
                "work_id": len(maintenance) + 1,
                "branch_id": branch["branch_id"],
                "work_type": str(rng.choice(work_types)),
                "planned_date": due.date().isoformat(),
                "status": str(rng.choice(["completed", "planned", "overdue"], p=[0.72, 0.20, 0.08])),
                "estimated_cost_rub": round(float(rng.uniform(500, 18000)), 2),
            })
    maintenance_df = pd.DataFrame(maintenance)

    branches_df.to_csv(output_dir / "branches.csv", index=False)
    readings_df.to_csv(output_dir / "readings.csv", index=False)
    maintenance_df.to_csv(output_dir / "maintenance.csv", index=False)
    tariffs.to_csv(output_dir / "tariffs.csv", index=False)

    return branches_df, readings_df, maintenance_df
