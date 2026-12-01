"""Намерения локального помощника: явные правила, без генерации фактов."""
import re
from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True)
class AnalyticalQuery:
    metric: str
    period: str | None
    resource: str | None
    branch_id: int | None
    region: str | None
    by_region: bool
    operation: str
    limit: int | None
    branch_reference_missing: bool


def parse_question(question, today, regions, resources):
    q = question.casefold().replace('ё', 'е')
    metric = classify_question(question)
    branch_label = r'(?:опс|отделени(?:е|я|и|ю|ем))'
    ref = re.search(r'\b'+branch_label+r'\s*(?:[№#]|номер)?\s*(\d{1,12})\b', q)
    branch_id = int(ref[1]) if ref else None
    missing_ref = branch_id is None and bool(re.search(r'\b(?:в|для|по|у)\s+'+branch_label+r'\b', q))
    examples = {'electricity': 'электр', 'heat': 'тепл', 'water': 'вод', 'gas': 'газ'}
    resource = None
    for code, (label, _) in resources.items():
        term = examples.get(code)
        name = label.casefold().replace('ё', 'е')
        if (term and re.search(r'\b'+term, q)) or re.search(r'(?<!\w)'+re.escape(name)+r'(?!\w)', q):
            resource = code
            break
    region = None
    for name in sorted(regions, key=len, reverse=True):
        normalized = name.casefold().replace('ё', 'е')
        stem = re.sub(r'(?:ый|ий|ой)$', '', normalized)
        if re.search(r'(?<!\w)'+re.escape(stem)+r'\w*\b', q):
            region = name
            break
    by_region = metric == 'anomalies' and bool(re.search(r'\b(?:регион\w*|област\w*)\b', q)) and not region
    minimum = any(word in q for word in ('наименьш', 'меньше всего', 'минимальн', 'минимум'))
    maximum = any(word in q for word in ('наибольш', 'больше всего', 'максимальн', 'максимум', 'сильнее всего'))
    operation = 'min' if minimum else 'max' if maximum else 'list'
    limit = ranked_branch_count(question)
    if by_region and operation in ('min', 'max') and 'топ' not in q and not re.search(r'\b\d+\s+регион', q):
        limit = 1
    return AnalyticalQuery(metric, parse_period(q, today), resource, branch_id, region,
                           by_region, operation, limit, missing_ref)


def parse_period(q, today):
    explicit = re.search(r'\b(20\d{2}-(?:0[1-9]|1[0-2]))\b', q)
    if explicit:
        return explicit[1]
    if re.search(r'\b(?:прошл|предыдущ|последн)\w*\s+(?:календарн\w*\s+)?месяц', q):
        return (today.replace(day=1) - timedelta(days=1)).strftime('%Y-%m')
    if re.search(r'\b(?:этот|текущ\w*)\s+месяц', q):
        return today.strftime('%Y-%m')
    if re.search(r'следующ\w*\s+месяц', q):
        return (today.replace(day=28) + timedelta(days=4)).strftime('%Y-%m')
    prefixes = ('январ','феврал','март','апрел','ма','июн','июл','август','сентябр','октябр','ноябр','декабр')
    month = next((i for i, prefix in enumerate(prefixes, 1)
                  if re.search(r'\b'+prefix+(r'(?:й|я|е)\b' if i == 5 else ''), q)), None)
    if month:
        year = re.search(r'\b(20\d{2})\b', q)
        resolved = int(year[1]) if year else today.year - int(month >= today.month)
        return f'{resolved:04}-{month:02}'
    return None


def classify_question(question):
    q = question.casefold().replace('ё', 'е').strip()
    if any(w in q for w in ('сценар', 'окуп', 'инвест')):
        return 'scenario'
    if any(w in q for w in ('прогноз', 'спрогноз', 'предска')) or re.search(r'следующ\w*\s+месяц', q):
        return 'forecast'
    if any(w in q for w in ('стоил', 'потрат', 'затрат', 'расходы', 'расходов', 'обошл', 'платеж', 'начисл')) and not any(w in q for w in ('рассчит', 'формул', 'сниз', 'сократ', 'эконом', 'перерасход')):
        return 'cost'
    if any(w in q for w in ('рекоменд', 'сэконом', 'эконом', 'снизить расход', 'сократить расход', 'перерасход', 'больше нормы', 'выше нормы')):
        return 'recommendations'
    if any(w in q for w in ('аномал', 'подозр', 'отклон', 'скач')):
        return 'anomalies'
    if any(w in q for w in ('работ', 'задач', 'просроч', 'ремонт', 'поверк', 'заявк')):
        return 'works'
    if any(w in q for w in ('тариф', 'стоим', 'цена', 'рассчит')):
        return 'tariffs'
    if any(w in q for w in ('отделен', 'объект', 'филиал', 'реестр')):
        return 'branches'
    return 'help'


def ranked_branch_count(question):
    """Явный запрос рейтинга; максимум 20, чтобы не перегружать ответ."""
    q = question.casefold().replace('ё', 'е')
    match = re.search(r'\b(?:топ[\s-]*|какие\s+)(\d{1,2})\b', q)
    if match:
        return max(1, min(20, int(match.group(1))))
    match = re.search(r'\b(три|четыре|пять|десять)\s+отделен', q)
    if match:
        return {'три':3, 'четыре':4, 'пять':5, 'десять':10}[match.group(1)]
    if any(x in q for x in ('наибольш', 'больше всего', 'топ', 'максимальн', 'сильнее всего', 'наименьш', 'меньше всего', 'минимальн')):
        return 5
    return None


def distinct_branches(items, count):
    seen, result = set(), []
    for item in items:
        key = item['branch_id']
        if key not in seen:
            seen.add(key)
            result.append(item)
            if len(result) >= count:
                break
    return result
