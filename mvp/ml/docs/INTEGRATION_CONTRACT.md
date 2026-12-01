# Контракт интеграции ML-модуля с backend

## Инициализация

Выполняется при старте приложения или отдельного ML-сервиса:

```python
from src.energy_ml.pipeline import load_artifacts
models = load_artifacts("artifacts")
```

Не загружайте `joblib`-артефакты от недоверенных источников.

## Получение результатов

```python
from src.energy_ml.pipeline import (
    score_readings,
    forecast_next_month,
    build_benchmark_for_app,
    build_recommendations_for_app,
)

scored = score_readings(readings, models)
forecast = forecast_next_month(readings, models)
benchmark = build_benchmark_for_app(branches, readings)
recommendations = build_recommendations_for_app(branches, scored, benchmark)
```

Все функции принимают `pandas.DataFrame` с полями, описанными в `DATA_DICTIONARY.md`.

## Поля результата

### Аномалии

- `branch_id`, `date`, `resource`;
- `anomaly_score` — оценка класса аномалии в диапазоне 0–1;
- `is_anomaly` — бинарный флаг по порогу, выбранному на validation;
- `anomaly_severity` — демонстрационная категория;
- `anomaly_model` — название выбранного алгоритма.

`anomaly_score` — оценка классификатора известных синтетических сценариев, а не универсальная вероятность неисправности.

### Прогноз

- `branch_id`, `resource`, `forecast_date`;
- `forecast_consumption`;
- `tariff`, `forecast_cost_rub`;
- `tariff_assumption`.

Тариф в расчёте стоимости предполагается равным последнему известному.

### Бенчмарк

- `consumption_per_m2`, `consumption_per_visitor`;
- `peer_median_per_m2`, `peer_median_per_visitor`;
- `ratio_to_peer_m2`, `ratio_to_peer_visitor`;
- `efficiency_index`, `benchmark_status`.

### Рекомендации

- отделение, регион и ресурс;
- приоритет, заголовок, объяснение и действие;
- `estimated_excess_consumption`;
- `estimated_monthly_saving_rub`;
- `assumed_recoverable_share`, формула и disclaimer.

## Рекомендуемые endpoint'ы

- `GET /api/analytics/network-summary/`
- `GET /api/analytics/branches/{branch_id}/`
- `GET /api/analytics/anomalies/`
- `GET /api/analytics/forecast/`
- `GET /api/analytics/benchmark/`
- `GET /api/recommendations/`

## Ответственность backend

Django отвечает за HTTP, авторизацию, роли, фильтры, валидацию пользовательских показаний, сохранение истории и аудит изменений. ML не должен обходить эти механизмы.

## Эксплуатация

Обучение запускается отдельно от пользовательского запроса. При поступлении новых показаний backend может запускать scoring/forecasting и сохранять результаты. Повторное обучение — по регламенту, а не при каждом открытии страницы.
