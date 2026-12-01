from __future__ import annotations
import pandas as pd


def diagnose_signal(actual, prior, peer_ratio):
    """Classify the pattern of observed monthly totals and choose a field check."""
    if len(prior) != 3 or any(value is None for value in prior):
        return "Недостаточно истории", "Соберите показания за три предыдущих месяца и сверьте текущую запись."
    median = sorted(prior)[1]
    recent = prior[-1]
    if median > 0 and actual > 1.3 * median and recent <= 1.15 * median:
        return "Разовый всплеск", "Сверьте дату, единицы и показание с фото или квитанцией."
    if peer_ratio > 1.15 and median > 0 and actual >= 0.9 * median:
        return "Высокий расход относительно аналогов", "Сверьте график работы и нагрузку оборудования с режимом отделения."
    return "Нетипичный профиль", "Проверьте показание и изменения режима работы за этот месяц."


def prioritize_checks(recommendations, scored):
    history = {(s.branch_id, s.resource, s.period): (s.is_anomaly, s.history_ratio) for s in scored.itertuples(index=False)}
    for item in recommendations:
        key = (item['branch_id'], item['resource'])
        anomaly, _ = history.get((*key, item['period']), (False, 0))
        repeats = sum((history.get((*key, row['month']), (False, 0))[1] or 0) >= 1.15
                      for row in item.get('history', []))
        loss = item['estimated_monthly_saving_rub']
        ratio = item['actual_consumption'] / item['peer_consumption'] if item['peer_consumption'] else 0
        if (item['diagnosis'] == 'Высокий расход относительно аналогов' and repeats >= 2
                and loss >= 1500 and ratio >= 1.25 and anomaly):
            item['review_level'] = 'high'
        elif anomaly or (loss >= 400 and ratio >= 1.15):
            item['review_level'] = 'medium'
        else:
            item['review_level'] = 'low'
    return recommendations

def build_recommendations(
    branches: pd.DataFrame,
    scored: pd.DataFrame,
    benchmark: pd.DataFrame,
    recoverable_share: float = 0.30,
) -> pd.DataFrame:
    """
    Формирует прозрачные рекомендации.
    Экономия = положительное превышение над peer median × тариф × recoverable_share.
    recoverable_share — демонстрационное допущение, а не гарантированная экономия.
    """
    current = scored.assign(date=pd.to_datetime(scored["date"]))
    current = current.merge(
        benchmark[["branch_id", "resource", "date", "peer_count", "peer_median_per_m2", "ratio_to_peer_m2"]],
        on=["branch_id", "resource", "date"], how="inner", validate="one_to_one"
    ).merge(
        branches[["branch_id", "branch_name"]],
        on="branch_id", how="left"
    )
    history = scored.assign(date=pd.to_datetime(scored["date"])).set_index(
        ["branch_id", "resource", "date"])["consumption"].to_dict()

    rows = []
    for row in current.itertuples(index=False):
        if row.peer_count < 2 or row.peer_median_per_m2 <= 0:
            continue
        excess_intensity = max(0.0, row.consumption_per_m2 - row.peer_median_per_m2)
        excess_consumption = excess_intensity * row.area_m2
        estimated_saving = excess_consumption * row.tariff * recoverable_share

        reason = None
        action = None
        if row.is_anomaly:
            reason = (
                f"Алгоритм обнаружил нетипичное потребление; "
                f"отклонение от медианы сопоставимых объектов: "
                f"{(row.ratio_to_peer_m2 - 1) * 100:.1f}%."
            )
            action = "Проверить показания счётчика, оборудование и режим эксплуатации."
        elif row.ratio_to_peer_m2 >= 1.15:
            reason = (
                f"Удельное потребление на м² выше медианы сопоставимой группы "
                f"на {(row.ratio_to_peer_m2 - 1) * 100:.1f}%."
            )
            action = "Провести энергоаудит и проверить режимы работы оборудования."

        if reason:
            prior_months = [row.date - pd.DateOffset(months=offset) for offset in (3, 2, 1)]
            previous = [history.get((row.branch_id, row.resource, m)) for m in prior_months]
            diagnosis, check = diagnose_signal(row.consumption, previous, row.ratio_to_peer_m2)
            rows.append({
                "branch_id": row.branch_id,
                "branch_name": row.branch_name,
                "region": row.region,
                "resource": row.resource,
                "period": row.date.strftime("%Y-%m"),
                "peer_count": row.peer_count,
                "diagnosis": diagnosis,
                "check": check,
                "actual_consumption": round(row.consumption, 3),
                "peer_consumption": round(row.peer_median_per_m2 * row.area_m2, 3),
                "history": [{"month": m.strftime("%Y-%m"), "consumption": v} for m, v in zip(prior_months, previous)],
                "tariff": round(row.tariff, 4),
                "priority": "high" if row.is_anomaly else "medium",
                "title": f"Проверить потребление: {row.resource}",
                "explanation": reason,
                "recommended_action": action,
                "estimated_excess_consumption": round(excess_consumption, 3),
                "estimated_monthly_saving_rub": round(estimated_saving, 2),
                "assumed_recoverable_share": recoverable_share,
                "calculation": "max(0, факт − медиана группы) × тариф × 30%",
                "disclaimer": "Сценарная оценка на синтетических данных; требуется проверка специалистом."
            })
    return pd.DataFrame(rows).sort_values(
        "estimated_monthly_saving_rub", ascending=False
    ) if rows else pd.DataFrame(columns=[
        "branch_id", "branch_name", "resource", "priority", "title",
        "explanation", "recommended_action", "estimated_monthly_saving_rub"
    ])
