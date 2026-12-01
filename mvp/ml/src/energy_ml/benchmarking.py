import pandas as pd
from .features import add_intensity_features

PEER_GROUP = ["resource", "branch_type", "climate_zone"]

def build_benchmark(branches: pd.DataFrame, readings: pd.DataFrame) -> pd.DataFrame:
    """Рейтинг отделений относительно объектов того же типа и климатической зоны."""
    df = add_intensity_features(readings)
    coverage = (df.groupby(PEER_GROUP + ["date"], dropna=False)["branch_id"]
                .nunique().rename("peer_count").reset_index())
    peak = coverage.groupby(PEER_GROUP, dropna=False)["peer_count"].transform("max")
    # A newly started period must cover at least half the observed cohort.
    minimum = ((peak + 1) // 2).clip(lower=2).where(peak > 1, 1)
    latest = (coverage.loc[coverage["peer_count"] >= minimum]
              .sort_values("date").drop_duplicates(PEER_GROUP, keep="last"))
    recent = df.merge(latest, on=PEER_GROUP + ["date"], validate="many_to_one")
    grouped = recent.groupby(PEER_GROUP, dropna=False)
    recent["peer_median_per_m2"] = grouped["consumption_per_m2"].transform("median")
    recent["peer_median_per_visitor"] = grouped["consumption_per_visitor"].transform("median")
    recent["ratio_to_peer_m2"] = (
        recent["consumption_per_m2"] / recent["peer_median_per_m2"].clip(lower=1e-9)
    )
    recent["ratio_to_peer_visitor"] = (
        recent["consumption_per_visitor"] /
        recent["peer_median_per_visitor"].clip(lower=1e-9)
    )
    # Индекс — относительное отклонение от медианы peer group; меньше = лучше.
    recent["efficiency_index"] = (
        100 * recent["ratio_to_peer_m2"].clip(0, 3)
    ).round(1)
    recent["benchmark_status"] = pd.cut(
        recent["ratio_to_peer_m2"],
        bins=[-float("inf"), 0.9, 1.15, 1.35, float("inf")],
        labels=["лучше группы", "сопоставимо", "выше нормы группы", "требует проверки"]
    ).astype(str)
    return recent[[
        "branch_id", "resource", "date", "peer_count", "consumption_per_m2",
        "consumption_per_visitor", "peer_median_per_m2",
        "peer_median_per_visitor", "ratio_to_peer_m2",
        "ratio_to_peer_visitor", "efficiency_index", "benchmark_status"
    ]]
