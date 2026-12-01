import sqlite3
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domain import (
    ValidationError,
    finite_number,
    integer_number,
    parse_date,
    resolve_tariff,
    validate_branch_payload,
    validate_custom_value,
)


def test_parse_date_requires_iso_calendar_date():
    assert parse_date('2026-11-29').isoformat() == '2026-11-29'
    with pytest.raises(ValidationError):
        parse_date('29.11.2026')
    with pytest.raises(ValidationError):
        parse_date('2026-02-30')


def test_finite_number_rejects_nan_and_infinity():
    assert finite_number('12.5', 'Значение', minimum=0) == 12.5
    for value in ('nan', 'inf', '-inf'):
        with pytest.raises(ValidationError):
            finite_number(value, 'Значение')


def test_tariff_resolution_uses_latest_valid_tariff():
    con = sqlite3.connect(':memory:')
    con.execute('CREATE TABLE tariffs(region TEXT, resource TEXT, tariff REAL, valid_from TEXT)')
    con.executemany('INSERT INTO tariffs VALUES(?,?,?,?)', [
        ('Центральный', 'electricity', 8.0, '2025-01-01'),
        ('Центральный', 'electricity', 9.5, '2026-01-01'),
    ])
    assert resolve_tariff(con, 'Центральный', 'electricity', '2025-12-01') == 8.0
    assert resolve_tariff(con, 'Центральный', 'electricity', '2026-03-01') == 9.5


def test_missing_tariff_is_not_silently_zero():
    con = sqlite3.connect(':memory:')
    con.execute('CREATE TABLE tariffs(region TEXT, resource TEXT, tariff REAL, valid_from TEXT)')
    with pytest.raises(ValidationError, match='Не найден тариф'):
        resolve_tariff(con, 'Северный', 'water', '2026-01-01')


def test_explicit_zero_tariff_is_valid_and_not_treated_as_missing():
    con = sqlite3.connect(':memory:')
    con.execute('CREATE TABLE tariffs(region TEXT, resource TEXT, tariff REAL, valid_from TEXT)')
    assert resolve_tariff(con, 'Центральный', 'electricity', '2026-01-01', '0') == 0.0


def test_integer_number_rejects_fractional_counts():
    assert integer_number('12', 'Посетители', minimum=0) == 12
    with pytest.raises(ValidationError, match='целое число'):
        integer_number('12.5', 'Посетители', minimum=0)


def test_branch_payload_rejects_impossible_values():
    valid = {
        'branch_name': 'ОПС 1', 'region': 'Центральный', 'branch_type': 'городское',
        'area_m2': '120', 'floors': '2', 'open_hours_per_day': '10', 'monthly_visitors': '500',
    }
    assert validate_branch_payload(valid)['area_m2'] == 120.0
    valid['area_m2'] = '-10'
    with pytest.raises(ValidationError):
        validate_branch_payload(valid)
    valid['area_m2'] = '120'
    valid['floors'] = '1.5'
    with pytest.raises(ValidationError, match='целое число'):
        validate_branch_payload(valid)


def test_custom_field_required_and_type_validation():
    number_field = {'required': 1, 'name': 'Мощность', 'field_type': 'number'}
    assert validate_custom_value(number_field, '15.2') == '15.2'
    with pytest.raises(ValidationError, match='обязательно'):
        validate_custom_value(number_field, '')
    with pytest.raises(ValidationError, match='требуется число'):
        validate_custom_value(number_field, 'много')


def test_peer_adjustment_does_not_count_common_seasonal_decrease_as_saving():
    from domain import estimate_impact
    result = estimate_impact(100, 80, 10, 5, [0.8] * 5)
    assert result['observed_pct'] == pytest.approx(20)
    assert result['adjusted_pct'] == pytest.approx(0)
    assert result['monthly_saving'] == pytest.approx(0)
    assert result['peer_count'] == 5


def test_peer_adjustment_preserves_extra_savings_and_fallback():
    from domain import estimate_impact
    result = estimate_impact(100, 70, 10, 5, [0.8, 0.8, 0.8, 0.7, 1.2])
    assert result['adjusted_pct'] == pytest.approx(12.5)
    assert result['monthly_saving'] == pytest.approx(500)
    fallback = estimate_impact(100, 70, 10, 5, [0.8] * 4)
    assert fallback['peer_factor'] is None
    assert fallback['monthly_saving'] == pytest.approx(1500)
