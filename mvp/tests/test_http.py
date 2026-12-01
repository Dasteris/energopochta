"""Приёмочные сценарии через Flask test_client и реальную временную SQLite БД.
Запускаются при наличии Flask (обязательная зависимость приложения).
"""
import importlib
import io
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip('flask')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(scope='module')
def web(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv('ENERGOPOCHTA_INSTANCE_DIR', str(tmp_path_factory.mktemp('energy-http')))
        mp.setenv('APP_ENV', 'development')
        mp.setenv('SEED_DEMO_USERS', '1')
        mp.setenv('COOKIE_SECURE', '0')
        module = importlib.import_module('app')
        module.app.config.update(TESTING=True)
        yield module


def client_for(web, username, password):
    client = web.app.test_client()
    assert client.get('/login').status_code == 200
    with client.session_transaction() as session:
        token = session['_csrf_token']
    assert client.post('/login', data={'username': username, 'password': password, 'csrf_token': token}).status_code == 302
    assert client.get('/').status_code == 200
    return client


def csrf(client):
    with client.session_transaction() as session:
        return session['_csrf_token']


def test_dispatcher_budget_to_linked_work_smoke(web, monkeypatch):
    from html import unescape
    import re
    from datetime import date
    from urllib.parse import parse_qs, urlsplit
    import dispatcher
    from decision_engine import build_plan

    class DemoDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 1)

    monkeypatch.setattr(dispatcher, 'date', DemoDate)
    regional = client_for(web, 'region', 'region123')
    zero = regional.get('/?budget=0').get_data(as_text=True)
    assert 'Смета превышает весь бюджет' in zero
    assert 'name="token"' not in zero
    limited = regional.get('/?budget=3000&risk=0').get_data(as_text=True)
    cautious = regional.get('/?budget=10000&risk=100').get_data(as_text=True)
    brief = regional.get('/?budget=10000&risk=0&horizon=1').get_data(as_text=True)
    default = regional.get('/?budget=10000&risk=0').get_data(as_text=True)
    assert 'Накопленные затраты' in default and 'В плане' in default
    assert 0 < limited.count('В плане') < default.count('В плане')
    assert cautious.count('В плане') < default.count('В плане')
    assert 'покрытие составило 12–63%' in cautious
    assert 'Экономия начнётся после выбранного горизонта' in brief
    with web.db() as connection:
        scope = {r[0] for r in connection.execute("SELECT branch_id FROM branches WHERE region='Центральный'")}
        all_options = build_plan(connection, scope, dict(region='', budget=1_000_000, risk=0, horizon=3, adjustments={}),
                                 DemoDate.today(), lab=False)['options']
    manual = [c['key'] for c in all_options if c['value'] > 0 and c['investment'] <= 1_000_000]
    removed_all = regional.get('/', query_string={'budget': '10000', 'risk': '0', 'exclude': manual}).get_data(as_text=True)
    assert manual and 'Подходящие под бюджет меры исключены вручную' in removed_all and 'name="token"' not in removed_all
    reference = unescape(re.search(r'href="([^"]+)" data-plan-accept>Зафиксировать для сравнения', default)[1])
    variant = regional.get(reference).get_data(as_text=True)
    assert 'Исходный и текущий варианты' in variant and 'При пересборке сохраняется' in variant
    pinned_url = unescape(re.search(r'href="([^"]+)" data-plan-accept>Закрепить', variant)[1])
    pinned = regional.get(pinned_url).get_data(as_text=True)
    assert 'Закреплено вами.' in pinned and 'Исходный и текущий варианты' in pinned
    key = parse_qs(urlsplit(pinned_url).query)['lock'][0]
    delayed = regional.get('/', query_string={'horizon': '1', 'lock': key, 'adjust': key+':3500:1:20:45:65'}).get_data(as_text=True)
    assert 'Дата закреплённой работы за горизонтом плана' in delayed and 'name="token"' not in delayed
    exclusion_url = unescape(re.findall(r'href="([^"]+)" data-plan-accept>Исключить', pinned)[1])
    modified = regional.get(exclusion_url).get_data(as_text=True)
    assert 'Исключено вами.' in modified and 'Закреплено вами.' in modified
    assert regional.get('/?lock=100000:electricity&exclude=100000:electricity').status_code == 400
    token = re.search(r'name="token" value="([^"]+)"', modified)[1]
    employee = client_for(web, 'employee', 'employee123')
    assert employee.post('/dispatcher/accept', data={'csrf_token': csrf(employee), 'token': token}).status_code == 403
    details = {'csrf_token': csrf(regional), 'token': token, 'reviewed_works': 'yes'}
    first = regional.post('/dispatcher/accept', data=details)
    assert first.location.startswith('/dispatcher/plans/')
    assert regional.post('/dispatcher/accept', data=details).location == first.location
    plan_id = int(first.location.rsplit('/', 1)[1])
    items = web.rows('''SELECT p.*,b.region,w.estimated_cost_rub FROM decision_plan_items p
                        JOIN branches b USING(branch_id) JOIN works w USING(work_id) WHERE p.plan_id=?''', (plan_id,))
    assert items and all(item['region'] == 'Центральный' and item['intervention_id'] for item in items)
    assert sum(item['estimated_cost_rub'] for item in items) <= 10000
    assert len({(i['branch_id'], i['resource']) for i in items}) == len(items)
    parameters = json.loads(web.scalar('SELECT parameters FROM decision_plans WHERE id=?', (plan_id,)))
    evidence = json.loads(web.scalar('SELECT evidence FROM decision_plans WHERE id=?', (plan_id,)))
    assert evidence['gross'] - evidence['spent'] == evidence['curve'][-1]['idle'] - evidence['curve'][-1]['central']
    keys = {f"{i['branch_id']}:{i['resource']}" for i in items}
    assert set(parameters['locks']).issubset(keys) and keys.isdisjoint(parameters['excluded'])
    assert all(web.scalar('SELECT resource FROM works WHERE work_id=?', (item['work_id'],)) == item['resource'] for item in items)
    saved = regional.get(first.location).get_data(as_text=True)
    assert 'Открыть работу' in saved and 'Проверка эффекта' in saved
    work_id = items[0]['work_id']
    assert regional.get(f'/works?work_id={work_id}').status_code == 200
    assert regional.post(f'/works/{work_id}/status', data={'status': 'in_progress', 'csrf_token': csrf(regional)}).status_code == 302
    intervention_id = items[0]['intervention_id']
    impact = regional.get('/impact').get_data(as_text=True)
    assert f'id="measure-{intervention_id}"' in impact and 'В работе' in impact
    diagnostic_key = parameters['excluded'][0]
    check = regional.get('/', query_string={'panel': 'checks', 'check': diagnostic_key}).get_data(as_text=True)
    assert 'Обследовать источник перерасхода и уточнить смету' in check
    check_token = re.search(r'name="token" value="([^"]+)"', check)[1]
    check_response = regional.post('/dispatcher/accept', data=dict(details, token=check_token))
    assert check_response.location.startswith('/dispatcher/plans/')
    check_id = int(check_response.location.rsplit('/', 1)[1])
    check_item = web.rows('SELECT * FROM decision_plan_items WHERE plan_id=?', (check_id,))[0]
    assert not check_item['intervention_id'] and json.loads(check_item['evidence'])['kind'] == 'diagnostic'
    # Keep the shared fixture untouched for the existing integration scenarios.
    with web.db() as connection:
        connection.execute('DELETE FROM decision_plan_items WHERE plan_id=?', (check_id,))
        connection.execute('DELETE FROM decision_plans WHERE id=?', (check_id,))
        connection.execute('DELETE FROM works WHERE work_id=?', (check_item['work_id'],))
        connection.execute('DELETE FROM decision_plan_items WHERE plan_id=?', (plan_id,))
        connection.execute('DELETE FROM decision_plans WHERE id=?', (plan_id,))
        for item in items:
            connection.execute('DELETE FROM interventions WHERE id=?', (item['intervention_id'],))
            connection.execute('DELETE FROM works WHERE work_id=?', (item['work_id'],))
        connection.execute("DELETE FROM audit_log WHERE entity_type='decision_plan' AND entity_id IN (?,?)", (str(plan_id), str(check_id)))


def test_admin_pages_and_pagination(web):
    client = client_for(web, 'admin', 'admin123')
    for path in ['/branches', '/readings', '/works', '/tariffs', '/directories', '/users', '/scenarios', '/impact', '/meter-photos', '/notifications']:
        assert client.get(path).status_code == 200, path
    a = client.get('/api/v1/branches?page=1&per_page=20').get_json()
    b = client.get('/api/v1/branches?page=2&per_page=20').get_json()
    assert a['total'] == b['total'] == 500
    assert len(a['items']) == len(b['items']) == 20
    assert not {x['branch_id'] for x in a['items']} & {x['branch_id'] for x in b['items']}
    bid = a['items'][0]['branch_id']
    assert client.get(f'/branches/{bid}').status_code == 200
    assert client.get(f'/analytics?from=2026-01-01&to=2026-01-31&compare_from=2025-01-01&compare_to=2025-01-31&branch_ids={bid}').status_code == 200
    quarter = client.get('/analytics?from=2026-01-01&to=2026-02-28&grouping=quarter').get_data(as_text=True)
    assert '2026 · 1 кв.' in quarter and '2 / 3' in quarter


def test_employee_and_manager_scope(web):
    for username, password in [('employee', 'employee123'), ('manager', 'manager123')]:
        client = client_for(web, username, password)
        data = client.get('/api/v1/branches').get_json()
        assert data['total'] == 1
        own = data['items'][0]['branch_id']
        other = web.scalar('SELECT MIN(branch_id) FROM branches WHERE branch_id!=?', (own,))
        assert client.get('/branches').status_code == 200
        assert client.get(f'/branches/{own}').status_code == 200
        assert client.get(f'/branches/{other}').status_code == 403
        assert client.get('/users').status_code == 403
        assert client.get(f'/api/v1/readings?branch_id={other}').get_json()['total'] == 0


def test_integration_token_is_read_only_scoped_and_revocable(web):
    import re
    from hashlib import sha256

    admin = client_for(web,'admin','admin123')
    employee = client_for(web,'employee','employee123')
    user = web.rows("SELECT id,branch_id FROM users WHERE username='employee'")[0]
    outsider = web.scalar('SELECT MAX(branch_id) FROM branches')
    payload = dict(user_id=user['id'],days=14,label='Выгрузка для отчёта',csrf_token=csrf(admin))
    assert employee.post('/users/api-tokens',data=dict(payload,csrf_token=csrf(employee))).status_code == 403
    issued = admin.post('/users/api-tokens',data=payload)
    assert issued.status_code == 201 and 'no-store' in issued.headers['Cache-Control']
    token = re.search(r'value="([A-Za-z0-9_-]{43})" readonly',issued.get_data(as_text=True))[1]
    row = web.rows('SELECT id,digest FROM api_tokens WHERE user_id=?',(user['id'],))[0]
    assert row['digest'] == sha256(token.encode('ascii')).hexdigest()
    assert token not in admin.get('/users').get_data(as_text=True)
    api = web.app.test_client()
    headers = {'Authorization':'Bearer '+token}
    assert api.get('/api/v1/branches').status_code == 401
    assert api.get('/api/v1/summary',headers=headers).get_json()['branches'] == 1
    assert api.get('/api/v1/branches',headers=headers).get_json()['items'][0]['branch_id'] == user['branch_id']
    assert api.get(f'/api/v1/readings?branch_id={outsider}',headers=headers).get_json()['total'] == 0
    assert api.get('/users',headers=headers).status_code == 302
    assert api.post('/api/v1/readings',headers=headers).status_code in {400,405}
    admin.post(f"/users/api-tokens/{row['id']}/revoke", data=dict(csrf_token=csrf(admin)))
    assert api.get('/api/v1/summary',headers=headers).status_code == 401


def test_analytics_aggregates_branch_months_and_requires_matched_coverage(web):
    from flask import template_rendered

    client = client_for(web, 'admin', 'admin123')
    a, b = web.rows('SELECT branch_id, area_m2 FROM branches ORDER BY branch_id LIMIT 2')
    with web.db() as con:
        con.execute("INSERT INTO dictionaries(category,value,display_name,unit) VALUES('resource','analytics_test','Контроль','ед.')")
        con.executemany("""INSERT INTO readings(branch_id,date,resource,consumption,tariff,cost_rub,visitors)
            VALUES(?,?,'analytics_test',?,2,?,100)""", [
                (a['branch_id'],'2027-03-01',20,40), (a['branch_id'],'2027-03-15',30,60),
                (a['branch_id'],'2027-04-01',60,120), (b['branch_id'],'2027-03-01',1000,2000)])
    contexts = []
    def record(sender, template, context, **kwargs):
        contexts.append(context)
    query = dict(resource='analytics_test', compare_from='2027-04-01', compare_to='2027-04-30')
    with template_rendered.connected_to(record, web.app):
        response = client.get('/analytics', query_string=dict(query, **{'from':'2027-03-01','to':'2027-03-31'}))
        assert response.status_code == 200
        ctx = contexts[-1]
        assert ctx['stats']['per_m2'] == pytest.approx((50/a['area_m2'] + 1000/b['area_m2'])/2)
        assert ctx['comparison']['current_monthly_consumption'] == 50
        assert ctx['comparison']['compare_monthly_consumption'] == 60
        assert ctx['comparison']['excluded'] == 1
        client.get('/analytics', query_string=dict(query, **{'from':'2027-03-02','to':'2027-03-31'}))
        assert contexts[-1]['comparison'] is None


def test_single_late_reading_preserves_recommendations(web):
    client = client_for(web, 'admin', 'admin123')
    _, before, _, status = web.get_ml_outputs()
    assert before and status == 'Модели ML загружены'
    bid = web.scalar('SELECT MIN(branch_id) FROM branches')
    assert client.post('/readings', data=dict(branch_id=bid,date='2028-01-03',
                       resource='electricity',consumption=10,tariff=2,csrf_token=csrf(client))).status_code == 302
    _, after, _, status = web.get_ml_outputs()
    assert status == 'Модели ML загружены'
    assert { (r['branch_id'],r['resource'],r['period']) for r in before } == {
        (r['branch_id'],r['resource'],r['period']) for r in after }
    assert client.get('/insights').status_code == 200


def test_network_filters_share_scope_with_summary(web):
    admin = client_for(web,'admin','admin123')
    region = web.scalar('SELECT region FROM branches WHERE branch_id=100000')
    kind = web.scalar('SELECT branch_type FROM branches WHERE branch_id=100000')
    query = dict(region=region,type=kind,month='2026-03')
    expected = web.scalar('SELECT COUNT(*) FROM branches WHERE region=? AND branch_type=?',(region,kind))
    summary = admin.get('/api/v1/summary', query_string=query).get_json()
    assert summary['branches'] == summary['branches_with_readings'] == expected
    assert summary['readings'] == 4*expected
    assert f'Показания есть у {expected} из {expected}' in admin.get('/', query_string=query).get_data(as_text=True)
    employee = client_for(web,'employee','employee123')
    assert employee.get('/api/v1/summary?region=несуществующий&month=2026-03').get_json()['branches'] == 0
    assert admin.get('/api/v1/summary?month=2026-26').status_code == 400


def test_measurement_validates_cost_and_sums_interval_visitors(web):
    client = client_for(web,'admin','admin123')
    bid = web.scalar('SELECT MIN(branch_id) FROM branches')
    base = dict(branch_id=bid, resource='water',tariff='7',csrf_token=csrf(client))
    for date, amount, visitors in [('2027-08-01',50,50),('2027-08-15',100,100)]:
        assert client.post('/readings',data=dict(base,date=date,consumption=amount,visitors=visitors)).status_code==302
    response = client.get(f'/analytics?resource=water&from=2027-08-01&to=2027-08-31&branch_ids={bid}')
    assert '1.0000' in response.get_data(as_text=True)
    client.post('/readings',data=dict(base,date='2027-09-01',consumption='1e308'))
    assert web.scalar("SELECT COUNT(*) FROM readings WHERE branch_id=? AND date='2027-09-01'",(bid,)) == 0


def test_branch_edit_keeps_historical_area_and_archived_field_values(web):
    admin = client_for(web,'admin','admin123')
    branch = dict(web.rows('SELECT * FROM branches ORDER BY branch_id LIMIT 1')[0])
    bid = branch['branch_id']
    fields = web.rows("SELECT id FROM custom_fields WHERE entity='branch' AND name='Есть резервный источник питания'")
    field = fields[0]['id']
    analytical_url = f'/analytics?resource=water&from=2026-02-01&to=2026-02-28&branch_ids={bid}'
    old = admin.get(analytical_url).get_data(as_text=True).split('Среднее на м²')[2]
    payload = dict(branch, area_m2=branch['area_m2']*2, address='Контрольная улица',
                   csrf_token=csrf(admin), **{f'field_{field}':'Да'})
    for key in ('notes','responsible','opening_hours','address'):
        payload[key] = payload[key] or ''
    assert admin.post(f'/branches/{bid}/edit',data=payload).status_code == 302
    assert 'Контрольная улица' in admin.get(f'/branches/{bid}').get_data(as_text=True)
    assert admin.get(analytical_url).get_data(as_text=True).split('Среднее на м²')[2] == old
    route = f'/directories/fields/{field}/update'
    assert admin.post(route,data=dict(name='Резервный источник',csrf_token=csrf(admin))).status_code == 302
    assert f'field_{field}' not in admin.get(f'/branches/{bid}/edit').get_data(as_text=True)
    assert admin.post(route,data=dict(name='Резервный источник',active='on',csrf_token=csrf(admin))).status_code == 302
    assert web.scalar('SELECT value FROM custom_values WHERE field_id=? AND entity_id=?',(field,str(bid)))=='Да'
    employee=client_for(web,'employee','employee123')
    assert employee.get(f'/branches/{bid}/edit').status_code==403
    own=employee.get('/api/v1/branches').get_json()['items'][0]['branch_id']
    assert employee.post('/works',data=dict(branch_id=own,work_type='Уборка',planned_date='2026-01-01',
                     status='completed',csrf_token=csrf(employee))).status_code==403


def test_assistant_totals_are_scoped_and_link_to_source(web):
    client = client_for(web,'employee','employee123')
    own = client.get('/api/v1/branches').get_json()['items'][0]['branch_id']
    other = web.scalar('SELECT MAX(branch_id) FROM branches')
    query = f'Сколько стоило электричество за октябрь 2026 в ОПС {own}?'
    response = client.post('/assistant',data=dict(question=query,csrf_token=csrf(client))).get_data(as_text=True)
    expected = web.scalar("""SELECT SUM(cost_rub) FROM readings
                             WHERE branch_id=? AND resource='electricity' AND date LIKE '2026-10%'""",(own,))
    from ui_numbers import display_number
    assert display_number(expected, 2) in response
    assert 'Сверить с аналитикой за этот период' in response
    synonym = client.post('/assistant',data=dict(question=query.replace('ОПС','отделении'),
                          csrf_token=csrf(client))).get_data(as_text=True)
    assert display_number(expected, 2) in synonym
    unresolved = client.post('/assistant',data=dict(question=query.replace(str(own),'на Вокзальной'),
                             csrf_token=csrf(client))).get_data(as_text=True)
    assert 'Укажите номер отделения' in unresolved
    outside = client.post('/assistant',data=dict(question=query.replace(str(own),str(other)),
                          csrf_token=csrf(client))).get_data(as_text=True)
    assert 'отсутствует в вашей области доступа' in outside


def test_assistant_forecast_respects_requested_branch_resource_and_month(web, monkeypatch):
    client = client_for(web,'employee','employee123')
    own = client.get('/api/v1/branches').get_json()['items'][0]['branch_id']
    other = web.scalar('SELECT MAX(branch_id) FROM branches')
    forecasts = [dict(branch_id=branch_id,resource=resource,forecast_date='2027-04-01',
                     forecast_consumption=amount,forecast_cost_rub=amount*3)
                 for branch_id,resource,amount in [(own,'gas',10),(own,'water',90),(other,'gas',80)]]
    # The route captures the service function. Supply independent inference data through its cache.
    monkeypatch.setattr(web,'_get_ml_outputs_uncached',lambda: ([],[],forecasts,'Контроль'))
    monkeypatch.setattr(web,'_ML_CACHE',{'key':None,'at':0,'value':None})
    def ask(question):
        return client.post('/assistant',data=dict(question=question,csrf_token=csrf(client))).get_data(as_text=True)
    assert 'Показано строк: 1' in ask(f'Покажи прогноз газа для ОПС {own} за 2027-04')
    assert 'Нет прогноза для заданных параметров за 2027-05' in ask(f'Покажи прогноз газа для ОПС {own} за 2027-05')
    assert 'отсутствует в вашей области доступа' in ask(f'Покажи прогноз газа для ОПС {other} за 2027-04')


def test_assistant_counts_all_overdue_work_beyond_preview(web):
    from datetime import date
    client = client_for(web,'admin','admin123')
    expected = web.scalar("SELECT COUNT(*) FROM works WHERE status!='completed' AND planned_date<?",(date.today().isoformat(),))
    assert expected>10
    response = client.post('/assistant',data=dict(question='Какие работы просрочены?',csrf_token=csrf(client)))
    body = response.get_data(as_text=True)
    assert f'Просроченных работ: {expected}.' in body
    assert 'Показано записей: 10.' in body


def test_assistant_groups_anomalies_in_requested_month_and_scope(web, monkeypatch):
    from datetime import date
    import advanced_features

    class DemoDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 1)

    monkeypatch.setattr(advanced_features, 'date', DemoDate)
    central = web.scalar("SELECT MIN(branch_id) FROM branches WHERE region='Центральный'")
    other = web.scalar("SELECT MIN(branch_id) FROM branches WHERE region='Черноземный'")
    detected = [dict(branch_id=branch, date=period + '-01', resource=resource, is_anomaly=1, anomaly_score=.9)
                for branch, period, resource in [(central, '2026-10', 'electricity'), (central, '2026-11', 'heat'),
                                                   (other, '2026-11', 'heat'), (other, '2026-11', 'water')]]
    monkeypatch.setattr(web, '_get_ml_outputs_uncached', lambda: (detected, [], [], 'Контроль'))
    monkeypatch.setattr(web, '_ML_CACHE', {'key': None, 'at': 0, 'value': None})
    for login, password, expected in [('admin','admin123','Черноземный — 2'), ('region','region123','Центральный — 1')]:
        client = client_for(web, login, password)
        question = 'В каком регионе за прошлый месяц было больше всего аномалий?'
        body = client.post('/assistant', data=dict(question=question, csrf_token=csrf(client))).get_data(as_text=True)
        assert expected + ' сигналов за 2026-11' in body
        assert 'month=2026-11' in body
        empty = client.post('/assistant', data=dict(question=question.replace('прошлый месяц','2026-09'),
                                                   csrf_token=csrf(client))).get_data(as_text=True)
        assert 'За 2026-09 нет оценённых показаний' in empty


def test_tariff_editor_keeps_history_and_region_permissions(web):
    admin = client_for(web, 'admin', 'admin123')
    regional = client_for(web, 'region', 'region123')
    tariff = web.rows("SELECT * FROM tariffs WHERE region='Черноземный' AND resource='heat' ORDER BY valid_from DESC LIMIT 1")[0]
    assert regional.get(f'/tariffs?edit={tariff["id"]}').status_code == 404
    body = admin.get(f'/tariffs?edit={tariff["id"]}').get_data(as_text=True)
    assert 'Изменить ставку' in body and f'value="{tariff["tariff"]}"' in body
    data = dict(region=tariff['region'],resource=tariff['resource'],tariff='1,2345',
                valid_from='2090-01-01',csrf_token=csrf(admin))
    assert admin.post('/tariffs', data=data).status_code == 302
    assert web.scalar("SELECT tariff FROM tariffs WHERE valid_from='2090-01-01'") == 1.2345
    assert web.scalar('SELECT tariff FROM tariffs WHERE id=?', (tariff['id'],)) == tariff['tariff']
    assert '2090-01-01' in admin.get(f'/tariffs?history={tariff["id"]}').get_data(as_text=True)
    with web.db() as connection:
        connection.execute("DELETE FROM tariffs WHERE valid_from='2090-01-01'")


def test_existing_user_access_edit_revalidates_scope_and_revokes_tokens(web):
    admin = client_for(web, 'admin', 'admin123')
    with web.db() as connection:
        uid = connection.execute("INSERT INTO users(username,password_hash,role,is_active) VALUES('qa_access','unused','maintenance',1)").lastrowid
        token = connection.execute('INSERT INTO api_tokens(user_id,label,digest,expires_at,created_at) VALUES(?,?,?,?,?)',
                                   (uid, 'qa', 'qa-access-digest', 4_000_000_000, 1)).lastrowid
    target = web.scalar("SELECT MIN(branch_id) FROM branches WHERE region='Черноземный'")
    assert admin.get(f'/users?edit={uid}').status_code == 200
    admin.post(f'/users/{uid}/access', data={'role': 'manager', 'branch_id': target, 'csrf_token': csrf(admin)})
    user = web.rows('SELECT role,region,branch_id FROM users WHERE id=?', (uid,))[0]
    assert tuple(user) == ('manager', 'Черноземный', target)
    assert web.scalar('SELECT revoked_at FROM api_tokens WHERE id=?', (token,)) is not None
    region = client_for(web, 'region', 'region123')
    assert region.post(f'/users/{uid}/access', data={'role': 'admin', 'csrf_token': csrf(region)}).status_code == 403


def test_intervention_respects_required_work_fields(web):
    client = client_for(web, 'admin', 'admin123')
    bid = web.scalar('SELECT MIN(branch_id) FROM branches')
    with web.db() as con:
        field = con.execute("""INSERT INTO custom_fields(entity,name,field_type,required)
                               VALUES('work','Допуск подтверждён','boolean',1)""").lastrowid
    try:
        payload = dict(branch_id=bid, resource='water', planned_date='2026-12-10', title='Проверка поля',
                       action='Сверить журнал', csrf_token=csrf(client))
        previous = web.scalar('SELECT COUNT(*) FROM works')
        assert 'Допуск подтверждён' in client.get('/impact').get_data(as_text=True)
        response = client.post('/impact', data=payload)
        assert 'Допуск подтверждён' in response.get_data(as_text=True)
        assert web.scalar('SELECT COUNT(*) FROM works') == previous
        assert client.post('/impact',data=dict(payload,**{f'field_{field}':'Да'})).status_code == 302
        assert web.scalar('SELECT value FROM custom_values WHERE field_id=?',(field,)) == 'Да'
    finally:
        with web.db() as con:
            con.execute('UPDATE custom_fields SET active=0 WHERE id=?',(field,))


def test_signal_creates_one_work_with_persisted_evidence(web):
    client = client_for(web, 'admin', 'admin123')
    _, recommendations, _, _ = web.get_ml_outputs()
    signal = next(r for r in recommendations if r['resource'] == 'electricity')
    branch_id = signal['branch_id']
    card = client.get(f'/branches/{branch_id}').get_data(as_text=True)
    assert 'Энергопаспорт' in card and f'/insights?branch_id={branch_id}' in card
    params = dict(branch_id=branch_id, resource=signal['resource'], signal_period=signal['period'])
    draft = client.get('/impact', query_string=params).get_data(as_text=True)
    assert 'Потенциал при назначении' in draft and signal['diagnosis'] in draft
    submission = dict(params, csrf_token=csrf(client), planned_date='2026-12-15',
                      title=signal['diagnosis'], action=signal['check'])
    past = client.post('/impact',data=dict(submission,planned_date=signal['period']+'-01'))
    assert 'Плановая дата должна быть позже месяца исходного сигнала' in past.get_data(as_text=True)
    assert client.post('/impact', data=submission).status_code == 302
    saved = web.rows('SELECT * FROM interventions WHERE signal_period=?', (signal['period'],))[0]
    snapshot = json.loads(saved['signal_snapshot'])
    signals = client.get('/insights',query_string=dict(branch_id=branch_id,resource=signal['resource'])).get_data(as_text=True)
    assert f'/impact#measure-{saved["id"]}' in signals
    assert 'Рекомендации' in signals
    assert 'Вернуться к оценке эффекта' in client.get(f'/works?work_id={saved["work_id"]}').get_data(as_text=True)
    early = client.post(f"/works/{saved['work_id']}/status",data=dict(csrf_token=csrf(client),
                        status='completed',completed_date=signal['period']+'-01'))
    assert early.status_code == 400
    assert snapshot['estimated_monthly_saving_rub'] == signal['estimated_monthly_saving_rub']
    assert snapshot['history'] == signal['history']
    original_work_count = web.scalar('SELECT COUNT(*) FROM works')
    duplicate = client.post('/impact', data=submission).get_data(as_text=True)
    assert 'уже создано мероприятие' in duplicate
    assert web.scalar('SELECT COUNT(*) FROM works') == original_work_count
    assert 'Обоснование' in client.get('/impact').get_data(as_text=True)


def test_tariff_csrf_and_atomic_import(web):
    client = client_for(web, 'admin', 'admin123')
    branch = web.rows('SELECT branch_id,region FROM branches ORDER BY branch_id LIMIT 1')[0]
    bid = branch['branch_id']
    data = {'branch_id': str(bid), 'date': '2027-01-01', 'resource': 'electricity', 'consumption': '12', 'tariff': '3.5'}
    assert client.post('/readings', data=data).status_code == 400
    data['csrf_token'] = csrf(client)
    assert client.post('/readings', data=data).status_code == 302
    row = web.rows('SELECT cost_rub FROM readings WHERE branch_id=? AND date=? AND resource=?', (bid, data['date'], 'electricity'))
    assert row[0]['cost_rub'] == pytest.approx(42)
    with web.db() as con:
        con.execute("INSERT INTO dictionaries(category,value,display_name,unit) VALUES('resource','http_test','Тестовый ресурс','ед.')")
    missing = dict(data, resource='http_test', tariff='')
    client.post('/readings', data=missing)
    assert web.scalar("SELECT COUNT(*) FROM readings WHERE resource='http_test'") == 0
    invalid_csv = f'branch_id,date,resource,consumption,tariff\n{bid},2027-02-01,electricity,5,3\n{bid},bad-date,electricity,4,3\n'
    client.post('/readings/import', data={'csrf_token': csrf(client), 'file': (io.BytesIO(invalid_csv.encode()), 'test.csv')}, content_type='multipart/form-data')
    assert web.scalar("SELECT COUNT(*) FROM readings WHERE date='2027-02-01'") == 0


def test_impact_end_to_end(web):
    client = client_for(web, 'admin', 'admin123')
    bid = web.scalar('SELECT MIN(branch_id) FROM branches')
    client.post('/impact', data={'csrf_token': csrf(client), 'branch_id': bid, 'resource': 'electricity', 'planned_date': '2025-05-01', 'title': 'HTTP test', 'action': 'Проверка', 'investment_rub': 0})
    item = web.rows("SELECT id,work_id FROM interventions WHERE title='HTTP test'")[0]
    work_url = f"/works?work_id={item['work_id']}#work-journal"
    assert work_url in client.get('/impact').get_data(as_text=True)
    assert 'Все работы и календарь' in client.get(work_url).get_data(as_text=True)
    result = client.post(f"/works/{item['work_id']}/status", data={'csrf_token': csrf(client),
                         'status': 'completed', 'completed_date': '2025-05-15', 'focused_work':str(item['work_id'])})
    assert result.location == work_url
    evaluation = client.get('/impact').get_data(as_text=True)
    assert 'value="2025-06-01"' in evaluation
    assert 'value="2025-08-31"' in evaluation
    client.post(f"/impact/{item['id']}/evaluate", data={'csrf_token': csrf(client), 'post_start': '2025-06-01', 'post_end': '2025-08-31'})
    result = web.rows('SELECT status,estimated_monthly_saving_rub FROM interventions WHERE id=?', (item['id'],))[0]
    assert result['status'] == 'measured'
    assert result['estimated_monthly_saving_rub'] is not None
    assert 'Пересчитать результат' in client.get('/impact').get_data(as_text=True)
    with web.db() as con:
        con.execute("""UPDATE readings SET consumption=consumption*2,cost_rub=cost_rub*2
                      WHERE branch_id=? AND resource='electricity' AND date='2025-06-01'""",(bid,))
    assert 'изменились после оценки' in client.get('/impact').get_data(as_text=True)
    client.post(f"/impact/{item['id']}/evaluate", data={'csrf_token': csrf(client), 'post_start': '2025-06-01', 'post_end': '2025-08-31'})
    updated = web.scalar('SELECT estimated_monthly_saving_rub FROM interventions WHERE id=?',(item['id'],))
    assert updated < result['estimated_monthly_saving_rub']
    assert 'изменились после оценки' not in client.get('/impact').get_data(as_text=True)


def test_work_calendar_day_and_branch_filters_control_the_journal(web):
    from flask import template_rendered
    admin = client_for(web,'admin','admin123')
    first,second = [row['branch_id'] for row in web.rows('SELECT branch_id FROM branches ORDER BY branch_id LIMIT 2')]
    with web.db() as c:
        c.executemany("INSERT INTO works(branch_id,work_type,planned_date) VALUES(?,'Уборка',?)",
                      [(first,'2027-11-05')]*3+[(first,'2027-11-06'),(second,'2027-11-05')])
    records=[]
    def capture(sender,template,context,**kwargs):
        records.append(context)
    with template_rendered.connected_to(capture,web.app):
        response = admin.get(f'/works?day=2027-11-05&branch_id={first}')
        assert response.status_code == 200 and 'Показать работы за 2027-11-05' in response.get_data(as_text=True)
        assert records[-1]['total'] == 3
        assert all(w['branch_id']==first and w['planned_date']=='2027-11-05' for w in records[-1]['works'])
        admin.get(f'/works?month=2027-11&show_month=1&branch_id={first}')
        assert records[-1]['total'] == 4


def test_scenario_persists_closed_baseline_and_excludes_future_reading(web):
    from datetime import date, timedelta

    client = client_for(web,'admin','admin123')
    bid = web.scalar('SELECT MIN(branch_id) FROM branches')
    first_current = date.today().replace(day=1)
    end = first_current-timedelta(days=1)
    with web.db() as c:
        c.execute("""INSERT INTO dictionaries(category,value,display_name,unit)
                     VALUES('resource','scenario_cutoff','Проверка сценария','ед.')""")
        c.executemany("""INSERT INTO readings(branch_id,date,resource,consumption,tariff,cost_rub)
                         VALUES(?,?,'scenario_cutoff',?,2,?)""",
                      [(bid,end.replace(day=1).isoformat(),50,100),(bid,first_current.isoformat(),500,1000)])
    response = client.post('/scenarios',data=dict(branch_id=bid,resource='scenario_cutoff',
                           saving_pct=10,investment_rub=100,csrf_token=csrf(client)))
    assert 'Сценарий сохранён.' in response.get_data(as_text=True)
    row = web.rows("SELECT * FROM scenarios WHERE resource='scenario_cutoff'")[0]
    assert row['baseline_end'] == end.isoformat()
    assert row['baseline_months'] == 1
    assert row['monthly_saving_rub'] == 10 and row['payback_months'] == 10
    zero = client.post('/scenarios', data=dict(branch_id=bid, resource='scenario_cutoff',
                       saving_pct=10, investment_rub=0, csrf_token=csrf(client))).get_data(as_text=True)
    assert 'Сразу' in zero and 'scenario_cutoff' not in zero.split('<h2 id="scenario-result">',1)[1].split('</h2>',1)[0]
    assert web.scalar("SELECT payback_months FROM scenarios WHERE resource='scenario_cutoff' ORDER BY id DESC") == 0
    assert 'Сразу' in client.get('/scenarios').get_data(as_text=True)


def test_receipt_requires_acknowledgement_before_recording_a_conflicting_tariff(web, monkeypatch):
    from PIL import Image
    import ocr

    client = client_for(web,'admin','admin123')
    branch_id = web.scalar('SELECT MIN(branch_id) FROM branches')
    day = '2025-01-15'
    region = web.scalar('SELECT region FROM branches WHERE branch_id=?',(branch_id,))
    expected_tariff = web.scalar("""SELECT tariff FROM tariffs
                                   WHERE region=? AND resource='electricity' AND valid_from<=?
                                   ORDER BY valid_from DESC LIMIT 1""",(region,day))
    parsed_tariff = expected_tariff + 1
    fields = {'consumption':125.5,'tariff':parsed_tariff,'amount':125.5*parsed_tariff}
    monkeypatch.setattr(ocr,'extract_document',lambda *args: {'value':125.5,'confidence':96,'fields':fields})
    source = io.BytesIO()
    Image.new('RGB',(24,24),'white').save(source,'PNG')
    source.seek(0)
    form = dict(branch_id=branch_id,resource='electricity',document_type='receipt',date=day,
                photo=(source,'receipt.png'),csrf_token=csrf(client))
    assert client.post('/meter-photos',data=form).status_code == 302
    photo_id = web.scalar('SELECT MAX(id) FROM meter_photos')
    assert 'отличаются от расчёта журнала' in client.get('/meter-photos').get_data(as_text=True)
    url = f'/meter-photos/{photo_id}/confirm'
    confirm = dict(consumption='125.5',csrf_token=csrf(client))
    rejected = client.post(url,data=confirm,follow_redirects=True)
    assert 'Подтвердите расхождение' in rejected.get_data(as_text=True)
    query = "SELECT cost_rub FROM readings WHERE branch_id=? AND resource='electricity' AND date=?"
    assert not web.rows(query,(branch_id,day))
    assert client.post(url,data=dict(confirm,ack_difference='on')).status_code == 302
    assert web.scalar(query,(branch_id,day)) == pytest.approx(125.5*expected_tariff)
    duplicate = client.post(url,data=dict(confirm,consumption='199',ack_difference='on'),follow_redirects=True)
    assert 'уже подтверждён' in duplicate.get_data(as_text=True)
    assert web.scalar(query,(branch_id,day)) == pytest.approx(125.5*expected_tariff)


def test_resource_history_preserves_units_and_survives_archival(web):
    client = client_for(web,'admin','admin123')
    bid = web.scalar('SELECT MIN(branch_id) FROM branches')
    code = 'unit_history_test'
    token = csrf(client)
    values = dict(category='resource',value=code,display_name='Контрольный ресурс',unit='кг',csrf_token=token)
    client.post('/directories',data=values)
    item_id = web.scalar('SELECT id FROM dictionaries WHERE category=? AND value=?',('resource',code))
    payload = dict(branch_id=bid,resource=code,date='2025-01-15',consumption=25,tariff=6,csrf_token=token)
    client.post('/readings',data=payload)
    individual = client.post(f'/directories/{item_id}/update',data=dict(display_name='Контрольный ресурс',unit='т',csrf_token=token),
                             follow_redirects=True)
    assert 'Для другой единицы добавьте ресурс' in individual.get_data(as_text=True)
    generic = client.post('/directories',data=dict(values,unit='т'),follow_redirects=True)
    assert 'Для другой единицы добавьте ресурс' in generic.get_data(as_text=True)
    assert web.scalar('SELECT unit FROM dictionaries WHERE id=?',(item_id,)) == 'кг'
    client.post(f'/directories/toggle/{item_id}',data=dict(csrf_token=token))
    journal = client.get('/readings',query_string=dict(resource=code))
    assert journal.status_code == 200 and '150,00' in journal.get_data(as_text=True)
    analytic = client.get('/analytics',query_string=dict(resource=code,branch_ids=bid))
    assert analytic.status_code == 200 and '25,00 кг' in analytic.get_data(as_text=True)
    client.post('/readings',data=dict(payload,date='2025-01-16'))
    assert web.scalar('SELECT COUNT(*) FROM readings WHERE resource=?',(code,)) == 1


def test_assistant_examples_and_top_excess(web, monkeypatch):
    import re
    client = client_for(web, 'admin', 'admin123')
    branch_ids = [r['branch_id'] for r in web.rows('SELECT branch_id FROM branches ORDER BY branch_id LIMIT 3')]
    recs = []
    for i, bid in enumerate(branch_ids):
        recs.append(dict(branch_id=bid, branch_name=f'ОПС {bid}', resource='electricity',
                         period='2026-10', estimated_excess_consumption=100-i*10,
                         estimated_monthly_saving_rub=200+i*50, explanation='Тест', recommended_action='Проверить'))
    monkeypatch.setattr(web,'_get_ml_outputs_uncached',lambda: ([],recs,[],'Контроль'))
    monkeypatch.setattr(web,'_ML_CACHE',{'key':None,'at':0,'value':None})
    response = client.post('/assistant', data=dict(example_question='Какие пять отделений имеют наибольший перерасход электроэнергии за 2026-10?', csrf_token=csrf(client)))
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '2026-10. Показано: 5' in body and 'по превышению расхода над медианой аналогов' in body
    result_table = body.split('Данные, на которых основан ответ', 1)[1]
    excess = [float(value.replace('\u202f', '').replace(',', '.'))
              for value in re.findall(r'class="excess-amount">([\d\u202f]+,\d+) ', result_table)]
    assert len(excess) == 5 and excess == sorted(excess, reverse=True) and excess[-1] > 0
    assert 'from=2026-10-01' in body and 'to=2026-10-31' in body
    missing = client.post('/assistant', data=dict(question='Какие отделения имеют наибольший перерасход электроэнергии за 2024-01?', csrf_token=csrf(client)))
    assert 'За 2024-01 нет показаний за полный месяц' in missing.get_data(as_text=True)
    measures = client.post('/assistant', data=dict(question='Какие мероприятия позволяют сократить расходы?', csrf_token=csrf(client)))
    assert 'Проверить. Рекомендации с прогнозной экономией (3).' in measures.get_data(as_text=True)
    response = client.post('/assistant', data=dict(question='какие отделения', csrf_token=csrf(client)))
    assert 'Уточните, что нужно' in response.get_data(as_text=True)
