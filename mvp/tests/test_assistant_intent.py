from datetime import date

from assistant_intent import classify_question, ranked_branch_count, distinct_branches, parse_question


def test_intents_are_not_confused():
    cases = {
        'Какие отделения': 'branches',
        'Какой следующий шаг?': 'help',
        'Какие пять отделений имеют наибольший перерасход электроэнергии?': 'recommendations',
        'Какие отделения имеют аномальный расход?': 'anomalies',
        'Сколько стоило электричество за 2026-10?': 'cost',
        'Покажи прогноз газа на следующий месяц': 'forecast',
        'Как оценить окупаемость сценария экономии?': 'scenario',
        'Какие работы просрочены?': 'works',
        'Как рассчитывается тариф?': 'tariffs',
    }
    for q, intent in cases.items():
        assert classify_question(q) == intent


def test_top_distinct_branches():
    assert ranked_branch_count('Какие пять отделений имеют перерасход?') == 5
    assert ranked_branch_count('топ-3 отделений') == 3
    assert ranked_branch_count('топ 99 отделений') == 20
    assert ranked_branch_count('Какие отделения?') is None
    assert distinct_branches([{'branch_id':1,'v':10},{'branch_id':1,'v':9},{'branch_id':2,'v':8}],2) == [{'branch_id':1,'v':10},{'branch_id':2,'v':8}]


def test_query_combines_period_region_and_operation():
    resources = {'water': ('Вода', 'м³')}
    query = parse_question('В каком регионе за прошлый месяц было больше всего аномалий?',
                           date(2027, 1, 1), ['Черноземный'], resources)
    assert (query.metric, query.by_region, query.period, query.operation, query.limit) == ('anomalies', True, '2026-12', 'max', 1)
    query = parse_question('Какой прогноз потребления воды в ОПС 100000 в Чернозёмном регионе за 2026-10?',
                           date(2026, 12, 1), ['Черноземный'], resources)
    assert (query.metric, query.branch_id, query.region, query.resource, query.period) == ('forecast', 100000, 'Черноземный', 'water', '2026-10')
    assert classify_question('Какие мероприятия позволяют сократить расходы?') == 'recommendations'
