"""Единые правила предметной области: даты, тарифы и проверка данных."""
from __future__ import annotations

import math
from datetime import date


class ValidationError(ValueError):
    """Ошибка пользовательских или импортируемых данных."""


def parse_date(value: object, field_name: str = "Дата") -> date:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field_name}: укажите дату.")
    try:
        parsed = date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValidationError(f"{field_name}: используйте формат ГГГГ-ММ-ДД.") from exc
    if parsed.isoformat() != value.strip():
        raise ValidationError(f"{field_name}: используйте формат ГГГГ-ММ-ДД.")
    return parsed


def finite_number(value: object, field_name: str, *, minimum: float | None = None,
                  maximum: float | None = None) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field_name}: требуется число.") from exc
    if not math.isfinite(number):
        raise ValidationError(f"{field_name}: число должно быть конечным.")
    if minimum is not None and number < minimum:
        raise ValidationError(f"{field_name}: значение не может быть меньше {minimum:g}.")
    if maximum is not None and number > maximum:
        raise ValidationError(f"{field_name}: значение не может быть больше {maximum:g}.")
    return number


def integer_number(value: object, field_name: str, *, minimum: int | None = None,
                   maximum: int | None = None) -> int:
    number = finite_number(value, field_name, minimum=minimum, maximum=maximum)
    if not number.is_integer():
        raise ValidationError(f"{field_name}: требуется целое число.")
    return int(number)


def resolve_tariff(connection, region: str, resource: str, reading_date: str,
                   explicit_tariff: object = None) -> float:
    """Возвращает явный или действующий тариф; отсутствие тарифа — ошибка, не ноль."""
    if explicit_tariff not in (None, ""):
        return finite_number(explicit_tariff, "Тариф", minimum=0)
    row = connection.execute(
        """SELECT tariff FROM tariffs
           WHERE region=? AND resource=? AND valid_from<=?
           ORDER BY valid_from DESC LIMIT 1""",
        (region, resource, reading_date),
    ).fetchone()
    if row is None:
        raise ValidationError(
            f"Не найден тариф для региона «{region}», ресурса «{resource}» "
            f"на дату {reading_date}. Сначала добавьте тариф или укажите его явно."
        )
    return finite_number(row[0], "Тариф", minimum=0)


def validate_branch_payload(data) -> dict:
    name = str(data.get("branch_name", "")).strip()
    region = str(data.get("region", "")).strip()
    branch_type = str(data.get("branch_type", "")).strip()
    if not name or len(name) > 160:
        raise ValidationError("Название отделения обязательно и должно быть не длиннее 160 символов.")
    if not region or len(region) > 120:
        raise ValidationError("Регион обязателен и должен быть не длиннее 120 символов.")
    if not branch_type or len(branch_type) > 80:
        raise ValidationError("Укажите корректный тип отделения.")
    area = finite_number(data.get("area_m2"), "Площадь", minimum=1, maximum=1_000_000)
    floors = integer_number(data.get("floors", 1), "Этажность", minimum=1, maximum=100)
    hours = integer_number(data.get("open_hours_per_day", 8), "Часы работы", minimum=1, maximum=24)
    visitors = integer_number(data.get("monthly_visitors", 0), "Посещаемость", minimum=0, maximum=100_000_000)
    for field, max_length in (("responsible", 160), ("address", 300), ("opening_hours", 160), ("notes", 3000)):
        if len(str(data.get(field, ""))) > max_length:
            raise ValidationError(f"Поле {field} не должно быть длиннее {max_length} символов.")
    return {"branch_name": name, "region": region, "branch_type": branch_type,
            "area_m2": area, "floors": floors, "open_hours_per_day": hours,
            "monthly_visitors": visitors}


def validate_custom_value(field, value: str) -> str:
    value = (value or "").strip()
    if field["required"] and not value:
        raise ValidationError(f"Поле «{field['name']}» обязательно.")
    if not value:
        return ""
    kind = field["field_type"]
    if kind == "number":
        finite_number(value, f"Поле «{field['name']}»")
    elif kind == "date":
        parse_date(value, f"Поле «{field['name']}»")
    elif kind == "boolean":
        if value not in {"Да", "Нет"}:
            raise ValidationError(f"Поле «{field['name']}»: выберите «Да» или «Нет».")
    elif kind == "text" and len(value) > 1000:
        raise ValidationError(f"Поле «{field['name']}» не должно быть длиннее 1000 символов.")
    return value


def estimate_impact(baseline_intensity: float, post_intensity: float, scale: float,
                    base_tariff: float, peer_ratios=()) -> dict:
    """Оценка наблюдаемой динамики и поправка на медианный тренд сопоставимых ОПС.

    Все значения в одинаковых единицах; scale фиксирует нагрузку базового периода.
    Медиана не является доказательством причинной связи.
    """
    from statistics import median
    if baseline_intensity <= 0 or scale <= 0:
        raise ValidationError('Для оценки эффекта нужна положительная базовая интенсивность и нагрузка.')
    ratios = [float(x) for x in peer_ratios if math.isfinite(float(x)) and float(x) > 0]
    peer_factor = median(ratios) if len(ratios) >= 5 else None
    expected = baseline_intensity * (peer_factor if peer_factor is not None else 1.0)
    observed_pct = 100 * (baseline_intensity - post_intensity) / baseline_intensity
    adjusted_pct = 100 * (expected - post_intensity) / expected
    return {'observed_pct': observed_pct, 'adjusted_pct': adjusted_pct,
            'monthly_saving': (expected - post_intensity) * scale * base_tariff,
            'peer_factor': peer_factor, 'peer_count': len(ratios)}


MONTHLY_VISITORS_SQL = """CASE
    WHEN COUNT(*)=SUM(visitors_basis='interval') THEN SUM(visitors)
    WHEN COUNT(*)=1 THEN MAX(visitors)
    WHEN COUNT(*)=SUM(visitors_basis='monthly') THEN AVG(visitors)
    ELSE NULL END"""


def reading_cost(consumption, tariff):
    return finite_number(consumption * tariff, 'Стоимость', minimum=0)
