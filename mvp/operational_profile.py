"""Seasonal profiles built from monthly observations available at the cut-off."""
from collections import defaultdict
from math import ceil, isfinite
from statistics import median


HORIZONS = (1, 2, 3)
COVERAGE = 0.8
MIN_CALIBRATION = 30


def month_index(value):
    return int(value[:4]) * 12 + int(value[5:7]) - 1


def month_label(index):
    year, month = divmod(index, 12)
    return f'{year:04d}-{month + 1:02d}'


def quantile(values):
    if len(values) < MIN_CALIBRATION:
        return None
    index = min(len(values), ceil(COVERAGE * (len(values) + 1))) - 1
    return sorted(values)[index]


def seasonal_levels(series, cutoff, horizon, area):
    """Previous-year seasonal level and observed recent change, both as of cutoff."""
    season = series.get(cutoff + horizon - 12)
    pairs = [(series.get(m), series.get(m - 12)) for m in range(cutoff - 2, cutoff + 1)]
    if not season or any(not current or not previous or previous['consumption'] <= 0
                         for current, previous in pairs):
        return None
    ratios = [intensity(current, area) / intensity(previous, area) for current, previous in pairs]
    normal = intensity(season, area) * area
    growth = median(ratios)
    return normal, normal * growth, growth, ratios


def intensity(reading, area):
    return reading['consumption'] / (reading.get('area') or area)


def calibration(histories, branches, cutoff, origins=None):
    """Pool absolute errors in seasonal units by resource and lead time."""
    errors = defaultdict(list)
    for (branch_id, resource), series in histories.items():
        area = branches[branch_id]['area_m2']
        for horizon in HORIZONS:
            observed_origins = origins if origins is not None else range(cutoff - 8, cutoff - horizon + 1)
            for origin in observed_origins:
                actual = series.get(origin + horizon)
                levels = seasonal_levels(series, origin, horizon, area) if actual else None
                if levels and levels[0] > 0 and origin + horizon <= cutoff:
                    normal, forecast, *_ = levels
                    errors[resource, horizon].append(abs(intensity(actual, area) * area - forecast) / normal)
    return {key: (quantile(sample), len(sample)) for key, sample in errors.items()}


def prepare_profiles(histories, branches, cutoff, horizon):
    bounds = calibration(histories, branches, cutoff)
    patterns = {}
    peers = defaultdict(dict)
    for key, series in histories.items():
        branch_id, resource = key
        branch = branches[branch_id]
        levels = [seasonal_levels(series, cutoff, lead, branch['area_m2'])
                  for lead in range(1, horizon + 1)]
        patterns[key] = levels
        if levels[0] and all(series[month]['consumption'] > 0 for month in range(cutoff - 2, cutoff + 1)):
            for cohort in cohorts(branch, resource):
                peers[cohort][branch_id] = levels[0][2]

    for key, series in histories.items():
        branch_id, resource = key
        branch = branches[branch_id]
        recent = [series.get(m) for m in range(cutoff - 2, cutoff + 1)]
        peer_values = []
        for cohort in cohorts(branch, resource):
            peer_values = [ratio for other, ratio in peers[cohort].items() if other != branch_id]
            if len(peer_values) >= 5:
                break
        peer_growth = median(peer_values) if len(peer_values) >= 5 else None
        levels = patterns[key]
        counts = [bounds.get((resource, lead), (None, 0))[1] for lead in range(1, horizon + 1)]
        profile = {'branch_id': branch_id, 'resource': resource, 'recent': recent, 'path': [],
                   'peer_growth': peer_growth, 'peer_count': len(peer_values), 'calibration_n': min(counts)}
        if any(item and item['consumption'] == 0 for item in recent):
            profile.update(kind='data', reason='Есть нулевое показание. Сверьте его со счётчиком и режимом работы.')
        elif not all(levels):
            profile.update(kind='missing', reason='Нужны три последних месяца и сопоставимые месяцы прошлого года.')
        elif peer_growth is None:
            profile.update(kind='missing', reason='Для сравнения нужно не менее пяти сопоставимых отделений.')
        else:
            _, _, _, ratios = levels[0]
            latest = ratios[-1]
            historical_margin = bounds.get((resource, 1), (None, 0))[0]
            confirming_months = sum(ratio > max(1.08, peer_growth + 0.08) for ratio in ratios)
            if historical_margin is None:
                profile.update(kind='missing', reason='Недостаточно прошлых ошибок для калибровки диапазона.')
            elif abs(latest - median(ratios[:2])) > max(0.35, historical_margin):
                profile.update(kind='data', reason='Последнее показание резко расходится с динамикой предыдущих месяцев. Сверьте первичные данные.')
            elif confirming_months >= 2 and latest > 1.05:
                profile.update(kind='overuse', reason=f'В {confirming_months} из 3 месяцев рост превышает порог и динамику аналогов. Причину уточняет обследование.')
            else:
                profile.update(kind='normal', reason='История и аналоги не подтверждают устойчивый перерасход.')
        if all(levels) and profile['kind'] != 'data':
            for lead, (normal, forecast, *_ratios) in enumerate(levels, 1):
                error = bounds.get((resource, lead), (None, 0))[0]
                scenario = profile['kind'] == 'overuse'
                forecast = forecast if scenario else normal
                radius = normal * error if scenario and error is not None else None
                profile['path'].append({'month': month_label(cutoff + lead), 'normal': normal,
                                        'forecast': forecast,
                                        'low': None if radius is None else max(0, forecast - radius),
                                        'high': None if radius is None else forecast + radius})
        if levels[0]:
            profile['growth'] = levels[0][2]
        yield key, profile


def cohorts(branch, resource):
    climate = branch['climate_zone']
    branch_type = branch['branch_type']
    intensity_band = (branch['monthly_visitors'] or 0) / branch['area_m2']
    hours_band = (branch['open_hours_per_day'] or 0) // 4
    tight = (resource, climate, branch_type, branch['region'], hours_band, int(intensity_band // 10))
    return tight, (resource, climate, branch_type, branch['region']), (resource, climate, branch_type)


def valid_amount(value):
    return value is not None and isfinite(value) and value >= 0
