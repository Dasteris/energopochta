from __future__ import annotations

import pandas as pd

REQUIRED_BRANCH_COLUMNS = {
    "branch_id", "branch_name", "region", "climate_zone", "branch_type",
    "area_m2", "floors", "open_hours_per_day", "monthly_visitors",
}
REQUIRED_READING_COLUMNS = {
    "branch_id", "date", "resource", "consumption", "tariff", "cost_rub",
    "visitors", "temperature_c", "night_share", "area_m2",
    "is_synthetic_anomaly", "synthetic_anomaly_type",
}


def validate_dataset(branches: pd.DataFrame, readings: pd.DataFrame) -> dict:
    errors = []
    warnings = []
    missing_b = sorted(REQUIRED_BRANCH_COLUMNS - set(branches.columns))
    missing_r = sorted(REQUIRED_READING_COLUMNS - set(readings.columns))
    if missing_b:
        errors.append(f"В branches отсутствуют столбцы: {missing_b}")
    if missing_r:
        errors.append(f"В readings отсутствуют столбцы: {missing_r}")
    if errors:
        return {"ok": False, "errors": errors, "warnings": warnings}

    if branches["branch_id"].duplicated().any():
        errors.append("branch_id должен быть уникальным в branches.")
    if readings.duplicated(["branch_id", "date", "resource"]).any():
        errors.append("Есть дубликаты комбинации branch_id/date/resource.")
    if (branches["area_m2"] <= 0).any():
        errors.append("Площадь отделения должна быть положительной.")
    if (readings["consumption"] <= 0).any():
        errors.append("Потребление должно быть положительным.")
    if (readings["tariff"] < 0).any():
        errors.append("Тариф не может быть отрицательным.")
    if not readings["night_share"].between(0, 1).all():
        errors.append("night_share должен находиться в диапазоне [0, 1].")
    if not readings["is_synthetic_anomaly"].isin([0, 1]).all():
        errors.append("Метка аномалии должна быть бинарной.")
    unknown = set(readings["branch_id"]) - set(branches["branch_id"])
    if unknown:
        errors.append(f"Показания с неизвестными branch_id: {len(unknown)}.")
    if readings.isna().any().any():
        warnings.append("В readings есть пропуски; проверьте их до обучения.")
    if not (readings["cost_rub"] - readings["consumption"] * readings["tariff"]).abs().lt(0.02).all():
        warnings.append("Часть cost_rub не совпадает с consumption × tariff (погрешность 0.02 руб.).")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "branches": int(len(branches)),
        "readings": int(len(readings)),
        "resources": sorted(readings["resource"].dropna().unique().tolist()),
        "date_min": str(pd.to_datetime(readings["date"]).min().date()),
        "date_max": str(pd.to_datetime(readings["date"]).max().date()),
        "anomaly_rate": float(readings["is_synthetic_anomaly"].mean()),
    }
