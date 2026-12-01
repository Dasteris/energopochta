from __future__ import annotations

import numpy as np
import pandas as pd


def add_intensity_features(readings: pd.DataFrame) -> pd.DataFrame:
    df = readings.copy()
    df["date"] = pd.to_datetime(df["date"])
    if "month" not in df.columns:
        df["month"] = df["date"].dt.month
    if "cost_rub" not in df.columns and "tariff" in df.columns:
        df["cost_rub"] = df["consumption"] * df["tariff"]
    df["consumption_per_m2"] = df["consumption"] / df["area_m2"].clip(lower=1)
    df["consumption_per_visitor"] = df["consumption"] / df["visitors"].clip(lower=1)
    df["cost_per_m2"] = df["cost_rub"] / df["area_m2"].clip(lower=1)
    df["month_sin"] = np.sin(2 * np.pi * df["month"] / 12)
    df["month_cos"] = np.cos(2 * np.pi * df["month"] / 12)
    return df


def forecast_baselines(frame: pd.DataFrame) -> pd.DataFrame:
    """Compare at the target month using only observations through the issue month."""
    history = frame[["branch_id","resource","date","consumption"]].copy()
    history["target_date"] = history.pop("date") + pd.DateOffset(years=1)
    history = history.rename(columns={"consumption":"seasonal"})
    rows = frame[["branch_id","resource","target_date","consumption","lag_1","lag_2"]].copy()
    rows["median3"] = rows[["consumption","lag_1","lag_2"]].median(axis=1)
    rows = rows.merge(history,on=["branch_id","resource","target_date"],how="left",sort=False,validate="many_to_one")
    rows["seasonal"] = rows["seasonal"].fillna(rows["consumption"])
    return rows.rename(columns={"consumption":"last"})[["last","median3","seasonal"]].set_axis(frame.index)


def make_forecast_frame(readings: pd.DataFrame) -> pd.DataFrame:
    """Create lagged features; never use future weather/visitors as predictors."""
    df = readings.copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values(["branch_id", "resource", "date"]).copy()
    group = df.groupby(["branch_id", "resource"], sort=False)
    df["lag_1"] = group["consumption"].shift(1)
    df["lag_2"] = group["consumption"].shift(2)
    df["lag_12"] = group["consumption"].shift(12)
    prior = df["lag_1"].groupby([df["branch_id"], df["resource"]], sort=False)
    df["rolling_mean_3"] = prior.rolling(3, min_periods=2).mean().droplevel([0,1])
    df["target_next"] = group["consumption"].shift(-1)
    df["target_date"] = group["date"].shift(-1)
    df["target_month"] = (df["date"] + pd.offsets.MonthBegin(1)).dt.month
    # Current observed context is known at prediction time.
    df["current_temperature_c"] = df["temperature_c"]
    df["current_visitors"] = df["visitors"]
    return df
