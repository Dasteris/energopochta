# Модель данных

| Таблица | Назначение | Ключевые поля |
|---|---|---|
| `users` | Учётные записи и области доступа | username, password_hash, role, region, branch_id, is_active |
| `branches` | Реестр отделений | branch_id, branch_name, region, branch_type, area_m2, floors, visitors, responsible, photo |
| `readings` | Показания ресурсов | branch_id, date, resource, consumption, tariff, cost_rub, visitors, source |
| `tariffs` | История тарифов | region, resource, tariff, valid_from |
| `works` | Журнал эксплуатации | branch_id, work_type, planned_date, status, responsible, estimated_cost_rub |
| `dictionaries` | Настраиваемые справочники | category, value, display_name, unit, active |
| `equipment` | Оборудование отделения | branch_id, equipment_type, equipment_name, installed_on, condition |
| `custom_fields` | Определения дополнительных полей | entity (`branch`, `equipment`, `work`), name, field_type, required |
| `custom_values` | Значения дополнительных полей | field_id, entity_id, value |
| `floorplans` | Изображение плана помещения | branch_id, filename, updated_at |
| `scenarios` | Сохранённые оценки мер экономии | branch_id, resource, saving_pct, investment_rub, annual_saving_rub, payback_months |
| `interventions` | Связь мероприятия, задачи и оценки результата | branch_id, resource, work_id, baseline/post windows, normalized intensity, saving_pct |
| `meter_photos` | Фото счётчика/квитанции и проверка OCR | branch_id, resource, photo, document_type, ocr_value, ocr_confidence, ocr_details, previous_register, confirmed_consumption, ocr_status |
| `audit_log` | Журнал ключевых изменений | user_id, action, entity_type, entity_id, details, created_at |

## Единицы базовых ресурсов

- `electricity` — кВт·ч;
- `heat` — Гкал;
- `water` — м³;
- `gas` — м³.

Дополнительный ресурс задаётся в справочнике с отображаемым названием и собственной единицей. Текущие ML-модели обучены только на четырёх базовых ресурсах.

## Целостность данных

- Показание уникально по `branch_id + date + resource`: повторный импорт обновляет запись.
- Потребление и тариф не могут быть отрицательными.
- Отсутствие действующего тарифа вызывает ошибку сохранения/импорта, а не нулевую стоимость.
- Стоимость фиксируется при записи как `consumption × tariff`.
- Пользовательские поля проверяют тип и обязательность для отделения, оборудования и работы.
- Область доступа пользователя определяется ролью, регионом и/или назначенным `branch_id`.
- Генераторные метки аномалий не импортируются в операционную таблицу показаний.

## Демонстрационный набор

500 условных отделений, 24 месяца, 48 000 строк показаний по четырём ресурсам и около 2 500 записей работ. Даты в CSV: январь 2025 — декабрь 2026. Это искусственно сгенерированный сценарий, а не фактическая история.
