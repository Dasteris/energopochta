"""Translate consumption profiles into scenarios and choose a budgeted portfolio."""
from collections import Counter, defaultdict
from datetime import date
from fractions import Fraction

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import lil_matrix

from domain import MONTHLY_VISITORS_SQL
from operational_profile import month_index, month_label, prepare_profiles, valid_amount


CATALOG = {
    'electricity': ('Настроить режимы освещения и оборудования', 3500, (0.20, 0.45, 0.65)),
    'heat': ('Проверить и настроить автоматику отопления', 6500, (0.15, 0.35, 0.55)),
    'water': ('Проверить разводку и устранить малые утечки', 1200, (0.25, 0.50, 0.75)),
    'gas': ('Обследовать режим и настроить газовое оборудование', 4000, (0.10, 0.30, 0.50)),
}
CATALOG_SOURCE = 'Сценарные смета и доли устранимого избытка. Подтвердите обследованием и сметой исполнителя.'
DIAGNOSTIC_COST = 600


def rubles(value):
    return round(value * 100)


def active_conflicts(connection, period, ignore_work_id=0):
    return {(r['branch_id'], r['resource']) for r in connection.execute('''
        SELECT w.branch_id,COALESCE(w.resource,i.resource,p.resource) resource FROM works w
        LEFT JOIN interventions i USING(work_id) LEFT JOIN decision_plan_items p USING(work_id)
        WHERE w.work_id!=? AND COALESCE(w.resource,i.resource,p.resource) IS NOT NULL
          AND (w.status!='completed' OR w.completed_date>=?)
        UNION SELECT branch_id,resource FROM interventions WHERE work_id IS NULL
    ''', (ignore_work_id, period))}


def load_profiles(connection, today, horizon):
    branches = {row['branch_id']: dict(row) for row in connection.execute('SELECT * FROM branches ORDER BY branch_id')
                if valid_amount(row['area_m2']) and row['area_m2'] > 0}
    current_month = month_index(today.isoformat())
    cutoff_string = month_label(current_month) + '-01'
    latest = connection.execute('SELECT MAX(date) FROM readings WHERE date<?', (cutoff_string,)).fetchone()[0]
    cutoff = month_index(latest) if latest else current_month - 1
    start = month_label(cutoff - 23) + '-01'
    histories = defaultdict(dict)
    for row in connection.execute(f'''
        SELECT branch_id,resource,substr(date,1,7) month,SUM(consumption) consumption,
               SUM(cost_rub) cost,AVG(area_at_reading) area,{MONTHLY_VISITORS_SQL} visitors
        FROM readings WHERE date>=? AND date<? GROUP BY branch_id,resource,substr(date,1,7)
        ORDER BY branch_id,resource,month
    ''', (start, cutoff_string)):
        if (row['branch_id'] in branches and valid_amount(row['consumption']) and valid_amount(row['cost'])
                and (row['area'] is None or valid_amount(row['area']))):
            histories[row['branch_id'], row['resource']][month_index(row['month'])] = dict(row)
    return (branches, dict(prepare_profiles(histories, branches, cutoff, horizon)),
            month_label(cutoff) if latest else None, cutoff < current_month - 1)


def price_paths(profile, tariffs, investment, lead, shares, today):
    work_month = month_index(today.isoformat()) + lead
    planned_date = today.isoformat() if not lead else month_label(work_month) + '-01'
    result = []
    for item in profile['path']:
        month = item['month']
        eligible = [rate for starts, rate in tariffs if starts <= month + '-01']
        if not eligible or not valid_amount(eligible[-1]):
            return [], planned_date
        rate = eligible[-1]
        estimate = dict(item, tariff=rate, idle=rubles(item['forecast'] * rate),
                        spending=investment if month_index(month) == work_month else 0)
        values = (item['low'], item['forecast'], item['forecast'])
        starts = month_index(month) > work_month
        for label, amount, share in zip(('low_saving', 'saving', 'high_saving'), values, shares):
            estimate[label] = rubles(max(0, amount - item['normal']) * share * rate) if starts and amount is not None else 0
        result.append(estimate)
    return result, planned_date


def greedy_pick(candidates, budget, order):
    used = set()
    chosen = []
    for candidate in sorted(candidates, key=order):
        if candidate['group'] not in used and candidate['investment'] <= budget:
            used.add(candidate['group'])
            chosen.append(candidate)
            budget -= candidate['investment']
    return chosen


def optimize(candidates, budget):
    """Multiple-choice binary knapsack, with the same constraints for the greedy comparison."""
    eligible = [c for c in candidates if c['value'] > 0 and c['investment'] <= budget]
    greedy = greedy_pick(eligible, budget, lambda c: (c['investment'] != 0, -c['value'] / max(1, c['investment']), c['key']))
    if not eligible:
        return [], greedy, 'optimal'

    groups = {k: i for i, k in enumerate(dict.fromkeys(c['group'] for c in eligible), 1)}
    matrix = lil_matrix((1 + len(groups), len(eligible)))
    for i, item in enumerate(eligible):
        matrix[0, i] = item['investment'] / max(1, budget)
        matrix[groups[item['group']], i] = 1
    result = milp(-np.array([c['value'] / 100 for c in eligible]), integrality=np.ones(len(eligible)),
                  bounds=Bounds(0, 1), constraints=LinearConstraint(matrix.tocsc(), 0, 1),
                  options={'time_limit': 0.7, 'mip_rel_gap': 0})
    chosen = [c for i, c in enumerate(eligible) if result.x[i] > .5] if result.x is not None else []
    feasible = (sum(c['investment'] for c in chosen) <= budget
                and len({c['group'] for c in chosen}) == len(chosen))
    if not feasible or sum(c['value'] for c in chosen) < sum(c['value'] for c in greedy):
        return greedy, greedy, 'feasible'
    return chosen, greedy, 'optimal' if result.status == 0 else 'feasible'


def portfolio_choices(options, budget, locks, exclusions):
    available = {c['key']: c for c in options}
    fixed = [available[key] for key in locks if key in available]
    cost = sum(c['investment'] for c in fixed)
    if len(fixed) != len(locks):
        return [], [], 0, 'infeasible', 'Некоторые закреплённые меры недоступны. Проверьте область, данные и уже назначенные работы.'
    if any(c.get('work_after_horizon') for c in fixed):
        return [], [], 0, 'infeasible', 'Дата закреплённой работы за горизонтом плана. Измените срок или открепите меру.'
    if len({c['group'] for c in fixed}) != len(fixed) or cost > budget:
        return [], [], 0, 'infeasible', 'Закреплённые меры пересекаются или их смета превышает бюджет.'
    groups = {c['group'] for c in fixed}
    pool = [c for c in options if c['group'] not in groups and c['key'] not in exclusions
            and not c.get('work_after_horizon')]
    return fixed, pool, budget - cost, None, ''


def weighted_effect(gross, low, risk):
    return round(Fraction((100 - risk) * gross + risk * low, 100))


def portfolio_metrics(items):
    spent = sum(c['investment'] for c in items)
    gross = sum(c['gross'] for c in items)
    low = sum(c['low'] for c in items)
    high = sum(c['high'] for c in items)
    realized = 0
    payback = None
    if items:
        for points in zip(*(c['path'] for c in items)):
            realized += sum(p['saving'] for p in points)
            if realized > 0 and realized >= spent:
                payback = points[0]['month']
                break
    return {'count': len(items), 'spent': spent, 'gross': gross, 'net': gross - spent,
            'low': low - spent, 'high': high - spent, 'payback': payback,
            'value': sum(c['value'] for c in items)}


def stress_candidate(candidate, risk):
    # Tariff -10%, achievable share -25%, and work estimate +20%.
    path = [dict(p, saving=round(Fraction(p['saving'] * 27, 40)),
                 low_saving=round(Fraction(p['low_saving'] * 27, 40)),
                 high_saving=round(Fraction(p['high_saving'] * 27, 40))) for p in candidate['path']]
    low, gross, high = (sum(p[field] for p in path) for field in ('low_saving', 'saving', 'high_saving'))
    investment = round(Fraction(candidate['investment'] * 6, 5))
    return dict(candidate, path=path, investment=investment, low=low, gross=gross, high=high,
                value=weighted_effect(gross, low, risk) - investment)


def build_plan(connection, scope, params, today, sealed=None, profiles_snapshot=None, lab=True):
    horizon = params['horizon']
    branches, profiles, period, stale = profiles_snapshot or load_profiles(connection, today, horizon)
    if params['region']:
        scope = {bid for bid in scope if bid in branches and branches[bid]['region'] == params['region']}
    tariffs = defaultdict(list)
    for row in connection.execute('SELECT region,resource,valid_from,tariff FROM tariffs ORDER BY valid_from'):
        tariffs[row['region'], row['resource']].append((row['valid_from'], row['tariff']))
    enabled = {row[0] for row in connection.execute("SELECT value FROM dictionaries WHERE category='resource' AND active=1")}
    conflicts = active_conflicts(connection, (period or '9999-12') + '-01')
    unscoped = defaultdict(list)
    for row in connection.execute('''SELECT w.work_id,w.branch_id,w.work_type,w.planned_date FROM works w
           LEFT JOIN interventions i USING(work_id) LEFT JOIN decision_plan_items p USING(work_id)
           WHERE w.status!='completed' AND COALESCE(w.resource,i.resource,p.resource) IS NULL
             AND w.work_type!='Уборка' ORDER BY w.planned_date DESC,w.work_id'''):
        if row['branch_id'] in scope:
            branch = branches.get(row['branch_id'])
            if branch:
                unscoped[row['branch_id']].append(dict(row, branch_name=branch['branch_name']))
    options = []
    diagnostics = []
    other = []
    exclusions = Counter()
    months = [month_label(month_index(period) + i) for i in range(1, horizon + 1)] if period else []
    idle = [0] * len(months)
    projected = 0
    covered_objects = set()
    risk = params['risk']

    for (bid, resource), profile in profiles.items():
        if bid not in scope or resource not in enabled:
            continue
        branch = branches[bid]
        key = f'{bid}:{resource}'
        candidate = dict(profile, key=key, group=key, branch_name=branch['branch_name'], area=branch['area_m2'],
                         responsible=branch['responsible'], unscoped_works=unscoped[bid])
        rates = tariffs[branch['region'], resource]
        neutral, _ = price_paths(profile, rates, 0, 0, (0, 0, 0), today)
        if neutral:
            projected += 1
            covered_objects.add(bid)
            for index, row in enumerate(neutral):
                idle[index] += row['idle']
        if (bid, resource) in conflicts:
            exclusions['scheduled'] += 1
            candidate['decision'] = 'Есть связанная работа по этому ресурсу.'
            other.append(candidate)
        elif profile['kind'] == 'data' and not stale:
            candidate.update(title='Сверить показания и первичные документы', investment=rubles(DIAGNOSTIC_COST),
                             planned_date=today.isoformat(), decision='Проверка данных без расчёта экономии.')
            diagnostics.append(candidate)
        elif profile['kind'] != 'overuse' or resource not in CATALOG or not neutral or stale:
            if profile['kind'] == 'missing':
                exclusions['history'] += 1
            elif profile['kind'] == 'overuse' and not stale:
                exclusions['catalog' if resource not in CATALOG else 'tariff'] += 1
            if stale and profile['kind'] in ('overuse', 'data'):
                candidate['decision'] = 'Срез устарел. Добавьте показания за последний полный месяц.'
            elif profile['kind'] == 'overuse':
                candidate['decision'] = 'Для расчёта нужна смета по ресурсу и тариф на весь горизонт.'
            else:
                candidate['decision'] = profile['reason']
            other.append(candidate)
        else:
            title, estimate, shares = CATALOG[resource]
            investment, lead, *shares = params['adjustments'].get(key, [rubles(estimate), 0, *shares])
            path, planned_date = price_paths(profile, rates, investment, lead, shares, today)
            low, gross, high = (sum(row[field] for row in path) for field in ('low_saving', 'saving', 'high_saving'))
            value = weighted_effect(gross, low, risk) - investment
            effect_month = month_label(month_index(planned_date) + 1)
            candidate.update(title=title, investment=investment, lead=lead, shares=shares, planned_date=planned_date,
                             effect_month=effect_month, effect_after_horizon=effect_month > path[-1]['month'],
                             work_after_horizon=planned_date[:7] > path[-1]['month'],
                             path=path, low=low, gross=gross, high=high, value=value,
                             source='Параметры пользователя.' if key in params['adjustments'] else CATALOG_SOURCE)
            options.append(candidate)
            if gross > investment >= low:
                diagnostics.append(dict(profile, key=key, group=key, branch_name=branch['branch_name'],
                                        responsible=branch['responsible'], unscoped_works=unscoped[bid],
                                        title='Обследовать источник перерасхода и уточнить смету',
                                        reason='Центральная оценка покрывает смету, нижняя — нет. Обследование помогает уточнить исходные допущения.',
                                        investment=rubles(DIAGNOSTIC_COST), planned_date=today.isoformat(),
                                        kind='diagnostic', decision='Проверка перед вложением. Экономия не начисляется.'))

    for bid in sorted(scope):
        for resource in sorted(enabled.intersection(CATALOG)):
            if (bid, resource) not in profiles:
                branch = branches.get(bid)
                if branch:
                    exclusions['history'] += 1
                    reason = 'Показаний нет. Проверьте, ведётся ли учёт этого ресурса в отделении.'
                    other.append({'branch_id': bid, 'branch_name': branch['branch_name'], 'resource': resource,
                                  'kind': 'missing', 'recent': [None] * 3, 'peer_growth': None, 'path': [],
                                  'reason': reason, 'decision': reason})

    locks, excluded = params.get('locks', []), params.get('excluded', [])
    fixed, pool, free_budget, failure, constraint_error = portfolio_choices(options, params['budget'], locks, excluded)
    strategies = []
    sensitivity = None
    if failure:
        chosen, greedy_value, status = [], 0, failure
    elif sealed is not None:
        chosen = [c for c in options if c['key'] in sealed['keys']]
        status = sealed['status']
        greedy_value = sealed['greedy_value']
    else:
        auto, greedy, status = optimize(pool, free_budget)
        chosen = fixed + auto
        greedy_value = sum(c['value'] for c in fixed + greedy)
        if lab:
            strategies.append(('Оптимизатор', portfolio_metrics(chosen), status))
            for label, order in (
                ('По валовой экономии', lambda c: (-c['gross'], c['key'])),
                ('По окупаемости', lambda c: (portfolio_metrics([c])['payback'] or '9999-12', -c['gross'], c['key'])),
            ):
                simple = greedy_pick([c for c in pool if c['value'] > 0], free_budget, order)
                strategies.append((label, portfolio_metrics(fixed + simple), None))
            conservative = [dict(c, value=c['low'] - c['investment']) for c in pool]
            lower, _, lower_status = optimize(conservative, free_budget)
            lower_keys = {c['key'] for c in lower}
            strategies.append(('По нижней оценке', portfolio_metrics(fixed + [c for c in pool if c['key'] in lower_keys]), lower_status))
            if chosen:
                fixed_stress = [stress_candidate(c, risk) for c in fixed]
                stress_budget = params['budget'] - sum(c['investment'] for c in fixed_stress)
                sensitivity = {'kept': portfolio_metrics([stress_candidate(c, risk) for c in chosen]),
                               'budget_blocked': stress_budget < 0}
                if stress_budget >= 0:
                    stressed, _, stress_status = optimize([stress_candidate(c, risk) for c in pool], stress_budget)
                    replanned = fixed_stress + stressed
                    prior_keys, stress_keys = ({c['key'] for c in items} for items in (chosen, replanned))
                    sensitivity['replanned'] = portfolio_metrics(replanned)
                    sensitivity['kept_count'] = len(prior_keys & stress_keys)
                    sensitivity['added'] = [c for c in replanned if c['key'] not in prior_keys]
                    sensitivity['removed'] = [c for c in chosen if c['key'] not in stress_keys]
                    sensitivity['status'] = stress_status
    selected = {c['key'] for c in chosen}
    spent = sum(c['investment'] for c in chosen)
    exclusions.update({
        'budget': sum(c['investment'] > params['budget'] for c in options),
        'return': sum(c['gross'] <= c['investment'] and not c['effect_after_horizon'] for c in options),
        'timing': sum(c['effect_after_horizon'] for c in options),
        'risk': sum(c['gross'] > c['investment'] and c['value'] <= 0 for c in options),
        'outside': sum(c['value'] > 0 and c['investment'] <= params['budget'] and c['key'] not in selected
                       and c['key'] not in excluded for c in options),
    })
    alternative = None
    if not chosen and pool and not failure and sealed is None and params['risk']:
        central_options = [dict(c, value=c['gross'] - c['investment']) for c in pool]
        central, _, _ = optimize(central_options, free_budget)
        if central:
            alternative = {'count': len(central), 'net': sum(c['value'] for c in central)}
    if failure:
        empty_reason = constraint_error
    elif not scope:
        empty_reason = 'В выбранной области нет доступных отделений.'
    elif stale:
        empty_reason = 'Для назначения работ нужны показания за последний полный месяц.'
    elif not projected:
        empty_reason = 'Для сравнения затрат не хватает истории или тарифов.'
    elif not options:
        empty_reason = 'В этой области нет доступных мер по подтверждённым сигналам перерасхода.'
    elif not chosen and any(c['key'] in excluded and not c['work_after_horizon']
                            and c['value'] > 0 and c['investment'] <= params['budget'] for c in options):
        empty_reason = 'Подходящие под бюджет меры исключены вручную. Верните меру или измените параметры.'
    elif exclusions['timing'] == len(options):
        empty_reason = 'Экономия начнётся после выбранного горизонта. Эффект учитывается с первого полного месяца после работы.'
    elif not pool and excluded and not chosen:
        empty_reason = 'После исключений в варианте не осталось доступных мер.'
    elif alternative:
        empty_reason = 'При выбранной осторожности ни одна доступная по бюджету мера не даёт положительного чистого эффекта.'
    elif any(c['value'] > 0 for c in pool):
        empty_reason = 'Бюджет меньше сметы каждой меры с положительным чистым эффектом.'
    else:
        empty_reason = 'Ни одна мера не покрывает смету за выбранный период.'
    for c in options:
        if c['key'] in locks:
            c['decision'] = 'Закреплено вами.' if c['key'] in selected else 'Закреплённая мера в недопустимом плане.'
        elif c['key'] in excluded:
            c['decision'] = 'Исключено вами.'
        elif c['work_after_horizon']:
            c['decision'] = 'Дата работы за горизонтом плана.'
        elif c['key'] in selected:
            c['decision'] = 'Входит в портфель с лучшим найденным результатом при заданных ограничениях.'
        elif c['investment'] > params['budget']:
            c['decision'] = 'Смета превышает весь бюджет.'
        elif c['effect_after_horizon']:
            c['decision'] = 'Экономия начнётся после выбранного горизонта.'
        elif c['value'] <= 0:
            c['decision'] = 'Экономия с учётом осторожности не покрывает смету на этом горизонте.'
        else:
            c['decision'] = 'В доступный бюджет лучше вписался другой набор мер.'
        if c['low'] < c['investment'] < c['gross']:
            c['decision'] += ' При неблагоприятном сценарии смета не окупается. Проверьте допущения.'

    curve = []
    baseline = central = adverse = favorable = 0
    payback = None
    realized = 0
    for index, month in enumerate(months):
        baseline += idle[index]
        spending = sum(c['path'][index]['spending'] for c in chosen)
        savings = sum(c['path'][index]['saving'] for c in chosen)
        central += idle[index] + spending - savings
        adverse += idle[index] + spending - sum(c['path'][index]['low_saving'] for c in chosen)
        favorable += idle[index] + spending - sum(c['path'][index]['high_saving'] for c in chosen)
        realized += savings
        if payback is None and chosen and realized >= spent and realized > 0:
            payback = month
        curve.append({'month': month, 'idle': baseline, 'central': central, 'adverse': adverse, 'favorable': favorable})
    return {'period': period, 'stale': stale, 'curve': curve, 'chosen': chosen, 'diagnostics': diagnostics,
            'options': sorted(options, key=lambda c: (c['key'] not in selected, -c['value'], c['key'])),
            'other': other, 'status': status, 'spent': spent, 'projected': projected,
            'exclusions': exclusions, 'alternative': alternative, 'empty_reason': empty_reason,
            'strategies': strategies, 'sensitivity': sensitivity,
            'covered_objects': len(covered_objects), 'scope_count': len(scope), 'payback': payback,
            'remaining': params['budget'] - spent, 'gross': sum(c['gross'] for c in chosen),
            'low': sum(c['low'] for c in chosen), 'high': sum(c['high'] for c in chosen),
            'value': sum(c['value'] for c in chosen), 'greedy_value': greedy_value}
