from datetime import date

from decision_engine import optimize, portfolio_choices, price_paths, stress_candidate
from dispatcher import form_parameters
from operational_profile import month_index, prepare_profiles, seasonal_levels
from werkzeug.datastructures import MultiDict
from ui_numbers import display_money


def test_optimizer_beats_greedy_with_same_budget_and_conflicts():
    candidates = [dict(key=key, group=group, investment=cost, value=value) for key, group, cost, value in
                  [('a', 'x', 600, 1140), ('b', 'x', 500, 900), ('c', 'y', 500, 900), ('d', 'z', 900, 20)]]
    chosen, greedy, status = optimize(candidates, 1000)
    assert status == 'optimal'
    assert {c['key'] for c in chosen} == {'b', 'c'}
    assert {c['key'] for c in greedy} == {'a'}
    assert optimize(candidates, 0) == ([], [], 'optimal')


def test_budget_input_keeps_decimal_precision_and_local_format():
    assert form_parameters(MultiDict({'budget': '50\u202f000,01'}))['budget'] == 5_000_001
    assert display_money(10_707_670_172, compact=True) == '107,1 млн ₽'
    assert display_money(103_000_000_000_001) == '1\u202f030\u202f000\u202f000\u202f000,01 ₽'


def test_locked_excluded_and_stress_respect_limits():
    options = [dict(key=key, group=group, investment=cost, value=value) for key, group, cost, value in
               [('a', 'x', 600, 1140), ('b', 'x', 500, 900), ('c', 'y', 500, 900), ('d', 'z', 400, 150)]]
    fixed, pool, budget, status, _ = portfolio_choices(options, 1100, ['a'], ['c'])
    assert status is None and budget == 500 and [c['key'] for c in fixed] == ['a']
    assert [c['key'] for c in optimize(pool, budget)[0]] == ['d']
    assert portfolio_choices(options, 1000, ['a', 'b'], [])[3] == 'infeasible'
    assert portfolio_choices(options, 500, ['a'], [])[3] == 'infeasible'
    delayed = [dict(options[0], work_after_horizon=True), *options[1:]]
    assert portfolio_choices(delayed, 1100, ['a'], [])[3] == 'infeasible'
    assert 'a' not in {c['key'] for c in portfolio_choices(delayed, 1100, [], [])[1]}
    baseline = dict(investment=1000, path=[dict(month='2027-01', saving=4000, low_saving=2000, high_saving=5000)])
    stressed = stress_candidate(baseline, 100)
    assert (stressed['investment'], stressed['gross'], stressed['low'], stressed['value']) == (1200, 2700, 1350, 150)


def test_seasonal_level_uses_only_history_and_work_timing_caps_savings():
    cutoff = month_index('2026-11')
    series = {m: {'consumption': 100, 'area': 20} for m in range(cutoff - 14, cutoff - 10)}
    series.update({m: {'consumption': 150, 'area': 20} for m in range(cutoff - 2, cutoff + 1)})
    series[cutoff + 1] = {'consumption': 100_000, 'area': 20}
    assert seasonal_levels(series, cutoff, 1, 20) == (100, 150, 1.5, [1.5, 1.5, 1.5])
    profile = {'path': [dict(month=month, normal=100, forecast=150, low=125, high=300)
                        for month in ('2026-12', '2027-01')]}
    paths, _ = price_paths(profile, [('2024-01-01', 10), ('2027-01-01', 12)], 1000, 0,
                           (0.25, 0.5, 1), date(2026, 12, 1))
    assert paths[0]['spending'] == 1000 and paths[0]['saving'] == 0
    assert (paths[1]['low_saving'], paths[1]['saving'], paths[1]['high_saving']) == (7500, 30000, 60000)
    assert paths[1]['idle'] - paths[1]['high_saving'] >= 100 * 12 * 100


def test_profile_reports_negative_outlier_and_keeps_stale_branch_visible():
    cutoff = month_index('2026-11')
    branches = {i: dict(area_m2=20, climate_zone='test', branch_type='ops', region='test',
                        monthly_visitors=100, open_hours_per_day=8) for i in range(8)}
    histories = {(i, 'electricity'): {m: {'consumption': 100, 'area': 20}
                                    for m in range(cutoff - 23, cutoff + 1)} for i in branches}
    histories[0, 'electricity'][cutoff]['consumption'] = 30
    for m in range(cutoff - 2, cutoff + 1):
        histories[1, 'electricity'][m]['consumption'] = 150
        del histories[2, 'electricity'][m]
    result = dict(prepare_profiles(histories, branches, cutoff, 3))
    assert result[0, 'electricity']['kind'] == 'data'
    assert result[1, 'electricity']['kind'] == 'overuse'
    assert result[2, 'electricity']['kind'] == 'missing'
    assert result[3, 'electricity']['path'][0]['forecast'] == result[3, 'electricity']['path'][0]['normal']
