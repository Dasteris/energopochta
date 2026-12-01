"""One fixed-origin comparison using only inputs available in the operational DB."""
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from operational_profile import HORIZONS, calibration, month_index, seasonal_levels


def load():
    raw = ROOT / 'ml' / 'data' / 'raw'
    with (raw / 'branches.csv').open(encoding='utf-8', newline='') as source:
        branches = {int(row['branch_id']): {'area_m2': float(row['area_m2'])} for row in csv.DictReader(source)}
    histories = defaultdict(dict)
    with (raw / 'readings.csv').open(encoding='utf-8', newline='') as source:
        for row in csv.DictReader(source):
            key = int(row['branch_id']), row['resource']
            histories[key][month_index(row['date'])] = {'consumption': float(row['consumption']),
                                                       'area': float(row['area_m2']),
                                                       'label': row['synthetic_anomaly_type']}
    return branches, histories


def metrics(rows):
    result = {'n': len(rows)}
    if not rows:
        return result
    actual = sum(row[0] for row in rows)
    for label, column in (('seasonal', 1), ('profile', 2)):
        errors = [abs(row[0] - row[column]) for row in rows]
        result[label] = {'mae': round(mean(errors), 4), 'wape_pct': round(sum(errors) / actual * 100, 2)}
    result['coverage_pct'] = round(100 * mean(row[3] for row in rows), 2)
    return result


def main():
    branches, histories = load()
    cutoff = month_index('2026-09')
    origins = range(month_index('2026-03'), month_index('2026-07'))
    bounds = calibration(histories, branches, cutoff, origins)
    by_resource = defaultdict(list)
    gradual = defaultdict(list)
    by_lead = defaultdict(list)
    for (branch_id, resource), series in histories.items():
        area = branches[branch_id]['area_m2']
        for lead in HORIZONS:
            actual = series.get(cutoff + lead)
            levels = seasonal_levels(series, cutoff, lead, area)
            if not actual or not levels:
                continue
            measured = actual['consumption'] * area / actual['area']
            normal, forecast, *_ = levels
            radius = bounds[resource, lead][0] * normal
            record = (measured, normal, forecast, max(0, forecast - radius) <= measured <= forecast + radius)
            by_resource[resource].append(record)
            by_lead[resource, lead].append(record)
            if actual['label'] == 'gradual_overuse':
                gradual[resource].append(record)
    print(json.dumps({resource: {**metrics(rows), 'gradual_overuse': metrics(gradual[resource]),
                                 'by_lead': {lead: {'coverage_pct': metrics(by_lead[resource, lead])['coverage_pct'],
                                                    'calibration_n': bounds[resource, lead][1]} for lead in HORIZONS}}
                      for resource, rows in sorted(by_resource.items())}, indent=2))


if __name__ == '__main__':
    main()
