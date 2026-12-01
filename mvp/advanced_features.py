"""Дополнительные прикладные сценарии ЭнергоПочты.

Модуль подключается к Flask-приложению через register_advanced_routes(app).
Все расчёты прозрачны и выполняются локально на данных операционной БД.
"""
from __future__ import annotations

import os
import uuid
import json
from collections import Counter, defaultdict
from statistics import median
from urllib.request import Request, urlopen
from datetime import date, datetime, timedelta
from pathlib import Path
from math import isclose

from flask import abort, flash, jsonify, redirect, render_template, request, send_from_directory, url_for
from werkzeug.exceptions import HTTPException
from assistant_intent import parse_question, distinct_branches
from decision_engine import active_conflicts
from domain import ValidationError, parse_date, finite_number, resolve_tariff, estimate_impact, reading_cost, MONTHLY_VISITORS_SQL

ALLOWED_IMAGES = {'.png', '.jpg', '.jpeg', '.webp'}


def receipt_differs(photo, tariff, cost):
    return ((photo['ocr_tariff'] is not None
             and not isclose(photo['ocr_tariff'], tariff, rel_tol=0, abs_tol=0.000001))
            or (photo['ocr_amount'] is not None
                and not isclose(photo['ocr_amount'], cost, rel_tol=0, abs_tol=0.010000001)))


def register_advanced_routes(app, helpers):
    db = helpers['db']
    rows = helpers['rows']
    scalar = helpers['scalar']
    current_user = helpers['current_user']
    login_required = helpers['login_required']
    api_login_required = helpers['api_login_required']
    roles_required = helpers['roles_required']
    assert_branch_access = helpers['assert_branch_access']
    branch_filter = helpers['branch_filter']
    network_filters = helpers['network_filters']
    month_bounds = helpers['month_bounds']
    get_ml_outputs = helpers['get_ml_outputs']
    resource_catalog = helpers['resource_catalog']
    save_entity_custom_values = helpers['save_entity_custom_values']
    ROOT = helpers['ROOT']
    UPLOAD_DIR = helpers['UPLOAD_DIR']
    validate_image_upload = helpers['validate_image_upload']
    audit_event = helpers['audit_event']

    def accessible_branches():
        where, args = branch_filter('b')
        return rows('SELECT b.branch_id,b.branch_name FROM branches b WHERE 1=1' + where + ' ORDER BY b.branch_name', args)

    def scoped_branch_ids():
        return {int(row['branch_id']) for row in accessible_branches()}

    def find_signal(branch_id, resource, period):
        _, recommendations, _, _ = get_ml_outputs()
        return next((item for item in recommendations
                     if item['branch_id'] == branch_id and item['resource'] == resource
                     and item.get('period') == period), None)

    def month_shift(value, offset):
        month_index = value.year * 12 + value.month - 1 + offset
        year, month0 = divmod(month_index, 12)
        return date(year, month0 + 1, 1)

    def month_end(value):
        return month_shift(value.replace(day=1), 1) - timedelta(days=1)

    def monthly_metrics(branch_id, resource, start, end):
        # Сначала суммируем записи внутри календарного месяца, затем усредняем месяцы.
        params = [resource, start, end]
        sql = f'''SELECT substr(date,1,7) month, SUM(consumption) consumption, SUM(cost_rub) cost,
                        {MONTHLY_VISITORS_SQL} visitors,AVG(area_at_reading) area,
                        CASE WHEN SUM(consumption)>0 THEN SUM(cost_rub)/SUM(consumption) ELSE 0 END tariff,
                        COUNT(*) records
                 FROM readings WHERE resource=? AND date>=? AND date<=?'''
        if branch_id is not None:
            sql += ' AND branch_id=?'
            params.append(branch_id)
        sql += ' GROUP BY substr(date,1,7) ORDER BY month'
        monthly = [dict(x) for x in rows(sql, params)]
        if not monthly:
            return {'n': 0, 'months': 0, 'avg_consumption': 0.0, 'avg_cost': 0.0,
                    'avg_visitors': 0.0, 'avg_tariff': 0.0, 'months_data': []}
        total_consumption = sum(float(x['consumption']) for x in monthly)
        total_cost = sum(float(x['cost']) for x in monthly)
        return {
            'n': sum(int(x['records']) for x in monthly),
            'months': len(monthly),
            'avg_consumption': total_consumption / len(monthly),
            'avg_cost': total_cost / len(monthly),
            'avg_visitors': (sum(float(x['visitors']) for x in monthly) / len(monthly)
                             if all(x['visitors'] and x['visitors'] > 0 for x in monthly) else 0),
            'avg_area': (sum(float(x['area']) for x in monthly) / len(monthly)
                         if all(x['area'] for x in monthly) else None),
            'avg_tariff': total_cost / total_consumption if total_consumption > 0 else 0.0,
            'months_data': monthly,
        }

    def historical_excess(period, resource, allowed):
        start, end = month_bounds(period)
        if end >= date.today().replace(day=1).isoformat():
            return [], 0, 0
        observations = rows('''SELECT r.branch_id,b.branch_name,b.branch_type,b.climate_zone,
                       SUM(r.consumption) consumption,AVG(COALESCE(r.area_at_reading,b.area_m2)) area
                       FROM readings r JOIN branches b USING(branch_id)
                       WHERE r.date BETWEEN ? AND ? AND r.resource=? GROUP BY r.branch_id''',
                            (start, end, resource))
        groups = defaultdict(list)
        for item in observations:
            if item['area'] and item['area'] > 0 and item['climate_zone']:
                groups[item['branch_type'], item['climate_zone']].append((item['branch_id'], item['consumption'] / item['area']))
        result = []
        observed = comparable = 0
        for item in observations:
            branch_id = item['branch_id']
            if branch_id not in allowed:
                continue
            observed += 1
            peers = [intensity for bid, intensity in groups[item['branch_type'], item['climate_zone']] if bid != branch_id]
            if not item['area'] or item['area'] <= 0 or len(peers) < 5:
                continue
            reference = median(peers) * item['area']
            comparable += 1
            if item['consumption'] > reference:
                result.append(dict(item, period=period, resource=resource, peer_consumption=reference,
                                   excess=item['consumption'] - reference, peer_count=len(peers)))
        return result, observed, comparable

    @app.route('/assistant', methods=['GET', 'POST'])
    @login_required
    def assistant_page():
        answer = None
        evidence = []
        region_counts = []
        question = ''
        assistant_mode = 'Локальный ответ'
        source = None
        if request.method == 'POST':
            question = (request.form.get('example_question') or request.form.get('question', '')).strip()[:800]
            q = question.casefold().replace('ё', 'е')
            where, scope_args = branch_filter('b')
            branch_regions = {r['branch_id']: r['region'] for r in rows(
                'SELECT branch_id,region FROM branches b WHERE 1=1' + where, scope_args)}
            regions = {r['region'] for r in rows('SELECT DISTINCT region FROM branches')}
            resources = resource_catalog(active_only=False)
            query = parse_question(question, date.today(), regions, resources)
            intent, period, resource = query.metric, query.period, query.resource
            branch_id, top_count = query.branch_id, query.limit
            allowed = {bid for bid, region in branch_regions.items()
                       if (branch_id is None or bid == branch_id) and (not query.region or region == query.region)}
            source_filters = {'branch_id': branch_id, 'region': query.region, 'resource': resource, 'month': period}
            reference_missing = query.branch_reference_missing
            excess_ranking = intent == 'recommendations' and top_count and any(
                word in q for word in ('перерасход', 'больше нормы', 'выше нормы'))
            if branch_id is not None and branch_id not in allowed:
                answer = 'Этот номер отделения отсутствует в вашей области доступа.'
            elif query.region and not allowed:
                answer = 'В выбранном регионе нет доступных вам отделений.'
            elif reference_missing:
                answer = 'Укажите номер отделения. Например, «Сколько стоило электричество за 2026-10 в ОПС 100000?»'
            elif intent == 'cost':
                if not period or not resource:
                    answer = 'Укажите ресурс и месяц. Например, «Сколько стоило электричество за 2026-10?»'
                else:
                    start,end = month_bounds(period)
                    where,args = branch_filter()
                    if branch_id is not None:
                        where += ' AND b.branch_id=?'
                        args += (branch_id,)
                    if query.region:
                        where += ' AND b.region=?'
                        args += (query.region,)
                    cost = rows('''SELECT COALESCE(SUM(r.cost_rub),0) total,COUNT(*) records,
                                   COUNT(DISTINCT r.branch_id) covered FROM readings r JOIN branches b USING(branch_id)
                                   WHERE r.date BETWEEN ? AND ? AND r.resource=?'''+where,(start,end,resource,*args))[0]
                    label = resource_catalog(active_only=False).get(resource,(resource,''))[0]
                    if cost['records']:
                        amount = f'{cost["total"]:,.2f}'.replace(',',' ').replace('.',',')
                        answer = f'{label}, {period} — {amount} ₽ по {cost["records"]} записям из {cost["covered"]} отделений.'
                        source = url_for('analytics',resource=resource,region=query.region,branch_ids=[branch_id] if branch_id is not None else [],
                                         **{'from':start,'to':end})
                    else:
                        answer = f'{label}, {period} — в выбранной области нет показаний.'
                assistant_mode = 'Сверка по журналу показаний'
            elif intent == 'anomalies':
                scored, _, _, status = get_ml_outputs()
                observed = [x for x in scored if int(x['branch_id']) in allowed
                            and (not resource or x['resource']==resource)
                            and (not period or (x.get('period') or str(x['date'])[:7])==period)]
                found = [x for x in observed if x.get('is_anomaly')]
                if not observed:
                    answer = f'За {period} нет оценённых показаний в выбранной области.' if period else 'В выбранной области нет оценённых показаний.'
                elif query.by_region:
                    counts = Counter({branch_regions[x['branch_id']]: 0 for x in observed})
                    counts.update(branch_regions[x['branch_id']] for x in found)
                    order = 1 if query.operation == 'min' else -1
                    ranked = sorted(counts.items(), key=lambda item: (order * item[1], item[0]))
                    region_counts = ranked[:top_count or 20]
                    name, total = ranked[0]
                    if top_count == 1:
                        ties = [region for region, count in ranked if count == total]
                        region_counts = [(region, total) for region in ties]
                        answer = f'{", ".join(ties)} — {total} сигналов' + (f' за {period}.' if period else '.')
                        if len(ties) == 1:
                            source_filters['region'] = name
                    else:
                        answer = f'Рейтинг регионов по числу сигналов' + (f' за {period}.' if period else '.')
                else:
                    found.sort(key=lambda x: float(x.get('anomaly_score', 0)), reverse=query.operation != 'min')
                    evidence = distinct_branches(found, top_count) if top_count else found[:8]
                    answer = f'Найдено сигналов: {len(found)}.' + (f' Период {period}.' if period else '')
                if observed:
                    source = url_for('insights', _anchor='model-signals', **source_filters)
            elif excess_ranking:
                if not resource:
                    answer = 'Для рейтинга перерасхода укажите один ресурс, например электроэнергию.'
                else:
                    period = period or (date.today().replace(day=1) - timedelta(days=1)).strftime('%Y-%m')
                    found, observed, comparable = historical_excess(period, resource, allowed)
                    order = 1 if query.operation == 'min' else -1
                    found.sort(key=lambda x: (order * x['excess'], x['branch_id']))
                    evidence = found[:top_count]
                    if evidence:
                        answer = (f'{period}. Показано: {len(evidence)} (по превышению расхода над медианой аналогов). '
                                  f'Сопоставимы {comparable} из {observed} отделений с показаниями.')
                    elif not observed:
                        answer = f'За {period} нет показаний за полный месяц в выбранной области.'
                    elif not comparable:
                        answer = f'За {period} недостаточно сопоставимых отделений для рейтинга.'
                    else:
                        answer = f'За {period} расход сопоставимых отделений не превышает медиану аналогов.'
                    if observed:
                        start, end = month_bounds(period)
                        source = url_for('analytics', resource=resource, region=query.region,
                                         branch_ids=[branch_id] if branch_id is not None else [], **{'from':start, 'to':end})
            elif intent == 'recommendations':
                _, recs, _, status = get_ml_outputs()
                found = [x for x in recs if int(x['branch_id']) in allowed
                            and (not resource or x['resource']==resource)
                            and (not period or x['period']==period)]
                found.sort(key=lambda x: float(x.get('estimated_monthly_saving_rub') or 0), reverse=query.operation != 'min')
                evidence = distinct_branches(found, top_count) if top_count else found[:8]
                answer = 'В выбранной области и периоде подходящих рекомендаций нет.'
                if evidence:
                    answer = evidence[0]['recommended_action'].rstrip('.') + f'. Рекомендации с прогнозной экономией ({len(evidence)}).'
                source = url_for('insights', **source_filters)
            elif intent == 'forecast':
                _, _, forecast, status = get_ml_outputs()
                evidence = [x for x in forecast if int(x['branch_id']) in allowed
                            and (branch_id is None or x['branch_id']==branch_id)
                            and (not resource or x['resource']==resource)
                            and (not period or str(x['forecast_date'])[:7]==period)][:8]
                answer = f'Показано строк: {len(evidence)}.'
                if len(evidence) == 1:
                    row = evidence[0]
                    name, unit = resources.get(row['resource'], (row['resource'], 'ед.'))
                    answer = f'{name}, ОПС {row["branch_id"]}, {str(row["forecast_date"])[:7]} — {row["forecast_consumption"]:,.2f} {unit}. ' + answer
                if evidence:
                    source = url_for('insights', _anchor='forecasts', branch_id=branch_id, resource=resource, region=query.region)
                if not evidence:
                    answer = f'Нет прогноза для заданных параметров{(" за "+period) if period else ""}. Статус ML: {status}.'
                    available = sorted({str(x['forecast_date'])[:7] for x in forecast
                                        if int(x['branch_id']) in allowed
                                        and (branch_id is None or x['branch_id']==branch_id)
                                        and (not resource or x['resource']==resource)})
                    if available:
                        answer += ' Доступные периоды для этого объекта и ресурса: ' + ', '.join(available[-6:]) + '.'
                    answer += ' Модель прогнозирует только ближайший месяц после последнего доступного закрытого периода.'
            elif intent == 'works':
                work_where, work_args = branch_filter('b')
                if branch_id is not None:
                    work_where += ' AND b.branch_id=?'
                    work_args += (branch_id,)
                if query.region:
                    work_where += ' AND b.region=?'
                    work_args += (query.region,)
                if period:
                    start, end = month_bounds(period)
                    work_where += ' AND w.planned_date BETWEEN ? AND ?'
                    work_args += (start, end)
                scope = " FROM works w JOIN branches b USING(branch_id) WHERE w.status!='completed'" + work_where
                today = date.today().isoformat()
                late = 'w.planned_date<?'
                count = rows(f'SELECT COUNT(*) open, SUM({late}) overdue'+scope,(today,*work_args))[0]
                only_overdue = 'просроч' in q
                if only_overdue:
                    scope += f' AND {late}'
                    work_args += (today,)
                work_rows = rows('SELECT w.*,b.branch_name'+scope+' ORDER BY w.planned_date,w.work_id LIMIT 10',work_args)
                evidence = [dict(x) for x in work_rows]
                answer = f'Незавершённых работ: {count["open"]}. Просроченных работ: {count["overdue"] or 0}. Показано записей: {len(evidence)}.'
                source = url_for('works_page', region=query.region, branch_id=branch_id, month=period,
                                 show_month=1 if period else None, status='overdue' if only_overdue else None, _anchor='work-journal')
                assistant_mode = 'Сверка по журналу работ'
            elif intent == 'tariffs':
                answer = ('Стоимость показания рассчитывается по формуле: потребление × тариф, действующий для региона, ресурса и даты показания. '
                          'Исторические записи сохраняют применённый тариф, поэтому изменение тарифа не переписывает прошлые начисления. '
                          'Проверьте раздел «Тарифы», если для новой даты не находится действующее значение.')
            elif intent == 'branches':
                n = len(allowed)
                answer = (f'В вашей области доступа находится {n} отделений. Уточните, что нужно: '
                          'список объектов, отделения с аномалиями, максимальный перерасход или прогноз. '
                          'Полный список с поиском и фильтрами доступен в разделе «Отделения».')
            elif intent == 'scenario':
                answer = ('Для оценки инвестиции откройте «Расчёт окупаемости». Выберите объект и ресурс, задайте ожидаемое снижение потребления и стоимость мероприятия. '
                          'Сервис рассчитает месячный и годовой эффект, а также простой срок окупаемости. Результат зависит от введённых предположений.')
            else:
                answer = ('Я — отраслевой помощник ЭнергоПочты. Могу объяснить расчёт тарифов, найти сигналы аномалий, '
                          'показать рекомендации и прогнозы, проверить незавершённые работы или помочь рассчитать сценарий экономии. '
                          'Ответы формируются из данных системы и заранее определённых правил.')
            # Optional OpenAI-compatible endpoint (for example, local Ollama with Qwen).
            # No external model is contacted unless an operator explicitly configures AI_BASE_URL.
            base_url = os.environ.get('AI_BASE_URL', '').strip().rstrip('/')
            if base_url and question and intent in ('tariffs', 'scenario') and not reference_missing and (branch_id is None or branch_id in allowed) and (not query.region or allowed):
                try:
                    safe_rows = []
                    for item in evidence[:8]:
                        safe_rows.append({k: str(item.get(k, '')) for k in (
                            'branch_id', 'branch_name', 'date', 'resource', 'anomaly_score', 'history_ratio',
                            'explanation', 'recommended_action', 'estimated_monthly_saving_rub',
                            'forecast_date', 'forecast_consumption', 'forecast_cost_rub',
                            'work_type', 'planned_date', 'status') if k in item})
                    payload = {
                        'model': os.environ.get('AI_MODEL', 'qwen2.5:7b'),
                        'temperature': 0.2,
                        'messages': [
                            {'role': 'system', 'content': 'Ты отраслевой помощник системы энергоэффективности ОПС. Отвечай по-русски, кратко и предметно. Используй только переданные факты. Не выдумывай показатели, не называй сигнал аномалии доказанной неисправностью, не обещай гарантированную экономию. Если данных недостаточно, скажи об этом. Укажи, что данные демонстрационные.'},
                            {'role': 'user', 'content': 'Вопрос: ' + question + '\n\nПредварительный ответ и правила системы: ' + str(answer) + '\n\nДоступные подтверждающие строки: ' + json.dumps(safe_rows, ensure_ascii=False)}
                        ]
                    }
                    headers = {'Content-Type': 'application/json'}
                    api_key = os.environ.get('AI_API_KEY', '').strip()
                    if api_key:
                        headers['Authorization'] = 'Bearer ' + api_key
                    req = Request(base_url + '/chat/completions', data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST')
                    with urlopen(req, timeout=12) as response:
                        response_data = json.loads(response.read().decode('utf-8'))
                    generated = response_data['choices'][0]['message']['content'].strip()
                    if generated:
                        answer = generated
                        assistant_mode = 'Подключённая модель: ' + os.environ.get('AI_MODEL', 'qwen2.5:7b')
                except Exception:
                    assistant_mode = 'Локальный экспертный режим (LLM недоступна; использован резервный ответ)'
        return render_template('assistant.html', question=question, answer=answer, evidence=evidence,
                               assistant_mode=assistant_mode, source=source, region_counts=region_counts)

    @app.route('/scenarios', methods=['GET', 'POST'])
    @login_required
    def scenarios_page():
        result = None
        if request.method == 'POST':
            if current_user()['role'] not in ('admin', 'regional_manager', 'manager', 'maintenance'):
                abort(403)
            try:
                bid_raw = request.form.get('branch_id', 'all')
                bid = None if bid_raw == 'all' else int(bid_raw)
                if bid is not None:
                    assert_branch_access(bid)
                resource = request.form['resource']
                if resource not in resource_catalog():
                    raise ValueError('Неизвестный ресурс')
                saving_pct = finite_number(request.form.get('saving_pct'), 'Процент экономии', minimum=0.01, maximum=60)
                investment = finite_number(request.form.get('investment_rub') or 0, 'Инвестиции', minimum=0)
                if not 0 < saving_pct <= 60 or investment < 0:
                    raise ValueError('Снижение должно быть от 0 до 60%, инвестиции — неотрицательными')
                first_current_month = date.today().replace(day=1).isoformat()
                max_sql = 'SELECT MAX(r.date) FROM readings r JOIN branches b USING(branch_id) WHERE r.resource=? AND r.date<?'
                max_args = [resource,first_current_month]
                scope_sql, scope_args = branch_filter('b')
                max_sql += scope_sql
                max_args += list(scope_args)
                if bid is not None:
                    max_sql += ' AND r.branch_id=?'
                    max_args.append(bid)
                max_date = scalar(max_sql, max_args)
                if not max_date:
                    raise ValueError('В выбранной области нет показаний ресурса за завершённые месяцы.')
                end = month_end(date.fromisoformat(max_date))
                start = month_shift(end,-5) if end.year>1 or end.month>5 else date.min
                params = [resource, start.isoformat(), end.isoformat()]
                sql = '''SELECT COUNT(DISTINCT substr(date,1,7)) months, COALESCE(SUM(cost_rub),0) cost,
                         COALESCE(SUM(consumption),0) consumption FROM readings r JOIN branches b USING(branch_id)
                         WHERE resource=? AND date>=? AND date<=?'''
                where, wargs = branch_filter('b')
                sql += where
                params += list(wargs)
                if bid is not None:
                    sql += ' AND r.branch_id=?'
                    params.append(bid)
                m = rows(sql, params)[0]
                if int(m['months']) < 1:
                    raise ValueError('Для выбранной области нет показаний за расчётный период')
                months = int(m['months'])
                baseline_cost = float(m['cost']) / months
                baseline_consumption = float(m['consumption']) / months
                monthly_saving = baseline_cost * saving_pct / 100
                annual_saving = monthly_saving * 12
                payback = investment / monthly_saving if monthly_saving > 0 else None
                title = request.form.get('title', '').strip() or f'Снижение потребления: {resource} на {saving_pct:g}%'
                with db() as c:
                    c.execute('''INSERT INTO scenarios(title,branch_id,resource,saving_pct,investment_rub,baseline_monthly_consumption,
                                 baseline_monthly_cost,monthly_saving_rub,annual_saving_rub,payback_months,created_by,created_at,
                                 baseline_start,baseline_end,baseline_months)
                                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                              (title, bid, resource, saving_pct, investment, baseline_consumption, baseline_cost,
                               monthly_saving, annual_saving, payback, current_user()['id'], datetime.now().isoformat(timespec='seconds'),
                               start.isoformat(),end.isoformat(),months))
                    sid = c.execute('SELECT last_insert_rowid()').fetchone()[0]
                audit_event('create', 'scenario', sid, {'branch_id': bid, 'resource': resource, 'saving_pct': saving_pct})
                result = {'id': sid, 'title': title, 'months': months, 'baseline_cost': baseline_cost,
                          'baseline_start':start.isoformat(),'baseline_end':end.isoformat(),
                          'baseline_consumption': baseline_consumption, 'monthly_saving': monthly_saving,
                          'annual_saving': annual_saving, 'payback': payback, 'saving_pct': saving_pct,
                          'investment': investment, 'resource': resource}
                flash('Сценарий рассчитан и сохранён. Это оценка при заданном допущении, а не обещание экономии.', 'success')
            except HTTPException:
                raise
            except Exception as exc:
                flash(f'Не удалось рассчитать сценарий: {exc}', 'error')
        history = rows('''SELECT s.*,b.branch_name FROM scenarios s LEFT JOIN branches b ON b.branch_id=s.branch_id
                          ORDER BY s.id DESC''')
        allowed = scoped_branch_ids()
        history = [x for x in history if (x['branch_id'] is not None and int(x['branch_id']) in allowed) or (x['branch_id'] is None and int(x['created_by'] or -1) == int(current_user()['id']))]
        return render_template('scenarios.html', branches=accessible_branches(),
                               history=history, result=result)

    @app.route('/impact', methods=['GET', 'POST'])
    @login_required
    def impact_page():
        signal_period = request.args.get('signal_period', '')
        signal = None
        if request.method == 'POST':
            if current_user()['role'] not in ('admin', 'regional_manager', 'manager', 'maintenance'):
                abort(403)
            try:
                bid = int(request.form['branch_id'])
                assert_branch_access(bid)
                resource = request.form['resource']
                if resource not in resource_catalog():
                    raise ValidationError('Неизвестный ресурс.')
                signal_period = request.form.get('signal_period', '')
                if signal_period:
                    signal = find_signal(bid, resource, signal_period)
                    if signal is None:
                        raise ValidationError('Сигнал обновился. Откройте актуальную рекомендацию.')
                planned = parse_date(request.form.get('planned_date'), 'Плановая дата')
                if signal and planned.isoformat()[:7] <= signal_period:
                    raise ValidationError('Плановая дата должна быть позже месяца исходного сигнала.')
                title = request.form.get('title', '').strip()
                action = request.form.get('action', '').strip()
                if not title or not action:
                    raise ValidationError('Заполните название мероприятия и описание действия.')
                investment = finite_number(request.form.get('investment_rub') or 0, 'Бюджет', minimum=0)
                baseline_end = planned.replace(day=1) - timedelta(days=1)
                baseline_start = month_shift(planned.replace(day=1), -3)
                baseline = monthly_metrics(bid, resource, baseline_start.isoformat(), baseline_end.isoformat())
                branch_area = rows('SELECT area_m2 FROM branches WHERE branch_id=?', (bid,))[0]['area_m2']
                if baseline['months'] != 3:
                    raise ValidationError('Для базовой линии нужны показания за каждый из трёх полных месяцев перед плановой датой.')
                baseline_intensity = (baseline['avg_consumption'] * 1000 / baseline['avg_visitors']
                                      if baseline['avg_visitors'] > 0
                                      else baseline['avg_consumption'] / float(baseline['avg_area'] or branch_area))
                with db() as c:
                    c.execute('BEGIN IMMEDIATE')
                    if signal and c.execute('''SELECT 1 FROM interventions
                            WHERE branch_id=? AND resource=? AND signal_period=?''',
                            (bid,resource,signal_period)).fetchone():
                        raise ValidationError('Для этого сигнала уже создано мероприятие.')
                    if (bid, resource) in active_conflicts(c, baseline_start.isoformat()):
                        raise ValidationError('По этому отделению и ресурсу уже есть связанная работа.')
                    c.execute('''INSERT INTO works(branch_id,work_type,planned_date,status,estimated_cost_rub,responsible,description,resource)
                                 VALUES(?,?,?,'planned',?,?,?,?)''',
                              (bid, 'Мероприятие по энергоэффективности', planned.isoformat(), investment,
                               request.form.get('responsible', '').strip(), action, resource))
                    work_id = c.execute('SELECT last_insert_rowid()').fetchone()[0]
                    save_entity_custom_values(c,'work',work_id,request.form)
                    c.execute('''INSERT INTO interventions(branch_id,resource,title,action,planned_date,work_id,status,
                                 baseline_start,baseline_end,baseline_avg_consumption,baseline_avg_cost,
                                 baseline_avg_visitors,baseline_avg_tariff,baseline_intensity,normalization_unit,
                                 created_by,created_at,signal_period,signal_snapshot)
                                 VALUES(?,?,?,?,?,?,'planned',?,?,?,?,?,?,?,?,?,?,?,?)''',
                              (bid, resource, title, action, planned.isoformat(), work_id,
                               baseline_start.isoformat(), baseline_end.isoformat(), baseline['avg_consumption'],
                               baseline['avg_cost'], baseline['avg_visitors'], baseline['avg_tariff'],
                               baseline_intensity,
                               'per_1000_visitors' if baseline['avg_visitors'] > 0 else 'per_m2',
                               current_user()['id'], datetime.now().isoformat(timespec='seconds'),
                               signal_period if signal else None, json.dumps(signal, ensure_ascii=False, allow_nan=False) if signal else None))
                audit_event('create', 'intervention', work_id, {'branch_id': bid, 'resource': resource, 'baseline_start': baseline_start.isoformat(), 'baseline_end': baseline_end.isoformat()})
                flash('Мероприятие создано и связано с задачей календаря. База рассчитана по трём полным месяцам.', 'success')
                return redirect(url_for('impact_page',_anchor='impact-journal'))
            except HTTPException:
                raise
            except Exception as exc:
                flash(f'Не удалось создать мероприятие: {exc}', 'error')
        where,args,filters = network_filters()
        items = [dict(x) for x in rows('''SELECT i.*,b.branch_name,w.status work_status,w.completed_date,w.responsible FROM interventions i
                            JOIN branches b USING(branch_id) LEFT JOIN works w ON w.work_id=i.work_id
                            WHERE 1=1'''+where+' ORDER BY i.id DESC',args)]
        revision = scalar('SELECT version FROM reading_revision WHERE id=1')
        for item in items:
            item['signal'] = json.loads(item['signal_snapshot']) if item['signal_snapshot'] else None
            item['review_needed'] = item['status']=='measured' and item['measurement_revision'] != revision
            item['stage'] = 'В работе' if item['work_status'] == 'in_progress' else 'Запланировано'
            if item['work_status'] == 'overdue':
                item['stage'] = 'Просрочено'
            if item['completed_date'] and item['work_status']=='completed':
                follow_up = month_shift(date.fromisoformat(item['completed_date']),1)
                item['earliest_start'] = follow_up.isoformat()
                item['earliest_end'] = (month_shift(follow_up,3)-timedelta(days=1)).isoformat()
                if item['status'] == 'measured':
                    item['stage'] = 'Результат оценён'
                elif item['earliest_end'] > date.today().isoformat():
                    item['stage'] = 'Ожидаются данные'
                else:
                    check = monthly_metrics(item['branch_id'], item['resource'], item['earliest_start'], item['earliest_end'])
                    item['stage'] = 'Готово к оценке' if check['months'] == 3 else 'Ожидаются данные'
        prefill = {'branch_id': request.args.get('branch_id', ''), 'resource': request.args.get('resource', ''),
                   'title': request.args.get('title', ''), 'action': request.args.get('action', '')}
        if prefill['branch_id']:
            branch_id = request.args.get('branch_id', type=int)
            if branch_id is None:
                abort(400)
            assert_branch_access(branch_id)
            if signal_period and request.method == 'GET':
                signal = find_signal(branch_id, prefill['resource'], signal_period)
                if signal is None:
                    flash('Сигнал обновился. Откройте актуальную рекомендацию.', 'error')
                    return redirect(url_for('insights', branch_id=branch_id))
                prefill.update(title=signal['diagnosis'], action=signal['check'])
        if prefill['resource'] not in resource_catalog():
            prefill['resource'] = ''
        work_fields = rows("SELECT * FROM custom_fields WHERE entity='work' AND active=1 ORDER BY id")
        return render_template('impact.html', items=items, branches=accessible_branches(), prefill=prefill, signal=signal,
                               show_create=bool(signal or prefill['branch_id'] or request.args.get('create') or request.method == 'POST'),
                               work_fields=work_fields,filters=filters)

    @app.route('/impact/<int:intervention_id>/evaluate', methods=['POST'])
    @roles_required('admin', 'regional_manager', 'manager', 'maintenance')
    def evaluate_impact(intervention_id):
        item = rows('SELECT * FROM interventions WHERE id=?', (intervention_id,))
        if not item:
            abort(404)
        item = item[0]
        assert_branch_access(item['branch_id'])
        work_state = rows('SELECT status,completed_date FROM works WHERE work_id=?', (item['work_id'],))
        if not work_state or work_state[0]['status'] != 'completed' or not work_state[0]['completed_date']:
            flash('Сначала завершите связанную работу в календаре. Только после этого можно оценивать эффект.', 'error')
            return redirect(url_for('impact_page'))
        try:
            revision = scalar('SELECT version FROM reading_revision WHERE id=1')
            start = parse_date(request.form.get('post_start'), 'Начало периода после выполнения')
            end = parse_date(request.form.get('post_end'), 'Конец периода после выполнения')
            if end < start or start.day != 1 or end != month_end(end):
                raise ValidationError('Укажите полный календарный период: с первого по последний день месяца.')
            baseline_start = date.fromisoformat(item['baseline_start'])
            baseline_end = date.fromisoformat(item['baseline_end'])
            baseline_months = (baseline_end.year - baseline_start.year) * 12 + baseline_end.month - baseline_start.month + 1
            post_months = (end.year - start.year) * 12 + end.month - start.month + 1
            if post_months != baseline_months:
                raise ValidationError(f'Период после выполнения должен включать {baseline_months} полных месяцев, как базовый период.')
            if end > date.today():
                raise ValidationError('Период оценки ещё не завершён.')
            if baseline_end >= date.fromisoformat(work_state[0]['completed_date']):
                raise ValidationError('Базовый период должен завершиться до фактического выполнения работы.')
            if item['signal_period'] and work_state[0]['completed_date'][:7] <= item['signal_period']:
                raise ValidationError('Работа завершена раньше исходного сигнала. Проверьте дату завершения.')
            if start <= date.fromisoformat(work_state[0]['completed_date']):
                raise ValidationError('Период оценки должен начинаться после фактического завершения работы.')
            before = monthly_metrics(item['branch_id'], item['resource'], item['baseline_start'], item['baseline_end'])
            after = monthly_metrics(item['branch_id'], item['resource'], start.isoformat(), end.isoformat())
            if before['months'] != baseline_months or after['months'] != post_months:
                raise ValidationError('Недостаточно данных: в каждом месяце обоих периодов должно быть показание выбранного ресурса.')
            branch = rows('SELECT area_m2 FROM branches WHERE branch_id=?', (item['branch_id'],))[0]
            area = float(branch['area_m2'])
            if before['avg_visitors'] > 0 and after['avg_visitors'] > 0:
                unit = 'на 1000 посетителей'
                baseline_intensity = before['avg_consumption'] * 1000 / before['avg_visitors']
                post_intensity = after['avg_consumption'] * 1000 / after['avg_visitors']
                scale = before['avg_visitors'] / 1000
            else:
                unit = 'на м²'
                scale = before['avg_area'] or area
                baseline_intensity = before['avg_consumption'] / scale
                post_intensity = after['avg_consumption'] / (after['avg_area'] or area)
            # Сопоставимая контрольная группа: тот же тип и климатическая зона,
            # полное покрытие обоих периодов, исключаем отделения с мероприятиями.
            cohort = rows("""SELECT branch_id,area_m2 FROM branches
                 WHERE branch_id!=? AND branch_type=(SELECT branch_type FROM branches WHERE branch_id=?)
                 AND climate_zone=(SELECT climate_zone FROM branches WHERE branch_id=?)
                 AND NOT EXISTS (SELECT 1 FROM interventions i WHERE i.branch_id=branches.branch_id
                     AND i.resource=? AND i.planned_date BETWEEN ? AND ?)""",
                 (item['branch_id'],item['branch_id'],item['branch_id'],item['resource'],item['baseline_start'],end.isoformat()))
            peer_ratios = []
            for peer in cohort:
                pb = monthly_metrics(peer['branch_id'], item['resource'], item['baseline_start'], item['baseline_end'])
                pa = monthly_metrics(peer['branch_id'], item['resource'], start.isoformat(), end.isoformat())
                if pb['months'] != baseline_months or pa['months'] != post_months or pb['avg_consumption'] <= 0:
                    continue
                if unit == 'на 1000 посетителей':
                    if pb['avg_visitors'] <= 0 or pa['avg_visitors'] <= 0: continue
                    ratio = (pa['avg_consumption']/pa['avg_visitors']) / (pb['avg_consumption']/pb['avg_visitors'])
                else:
                    ratio = ((pa['avg_consumption']/(pa['avg_area'] or peer['area_m2'])) /
                             (pb['avg_consumption']/(pb['avg_area'] or peer['area_m2'])))
                peer_ratios.append(ratio)
            effect = estimate_impact(baseline_intensity, post_intensity, scale, before['avg_tariff'], peer_ratios)
            change_pct = effect['adjusted_pct']
            estimated_monthly_saving = effect['monthly_saving']
            if effect['peer_factor'] is not None:
                peer_note = (f"Поправка по медианному тренду {effect['peer_count']} сопоставимых ОПС того же типа и климатической зоны: "
                             f"{(effect['peer_factor']-1)*100:+.1f}%. Без поправки изменение составило {effect['observed_pct']:+.1f}%.")
            else:
                peer_note = f"Недостаточно сопоставимых ОПС ({effect['peer_count']}, требуется не менее 5); показана динамика без поправки."
            note = (f'Сопоставлены средние месячные итоги за {baseline_months} полных месяцев; нормировка: {unit}; '
                    f'тариф для денежной оценки — средневзвешенный тариф базового периода ({before["avg_tariff"]:.4f} ₽/ед.). '
                    + peer_note + ' Тренд группы частично учитывает общую сезонность и внешние условия, но не заменяет погодную модель. Это оценка, не причинное доказательство.')
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                if c.execute('SELECT version FROM reading_revision WHERE id=1').fetchone()[0] != revision:
                    raise ValidationError('Показания изменились во время расчёта. Повторите оценку.')
                c.execute('''UPDATE interventions SET status='measured',post_start=?,post_end=?,post_avg_consumption=?,
                             post_avg_cost=?,post_avg_visitors=?,post_avg_tariff=?,post_intensity=?,
                             baseline_avg_consumption=?,baseline_avg_cost=?,baseline_avg_visitors=?,baseline_avg_tariff=?,baseline_intensity=?,normalization_unit=?,
                             estimated_monthly_saving_rub=?,saving_pct=?,measurement_note=?,measurement_revision=? WHERE id=?''',
                          (start.isoformat(), end.isoformat(), after['avg_consumption'], after['avg_cost'],
                           after['avg_visitors'], after['avg_tariff'], post_intensity,
                           before['avg_consumption'], before['avg_cost'], before['avg_visitors'], before['avg_tariff'], baseline_intensity,
                           'per_1000_visitors' if unit == 'на 1000 посетителей' else 'per_m2',
                           estimated_monthly_saving, change_pct, note, revision, intervention_id))
            audit_event('evaluate', 'intervention', intervention_id, {'saving_pct': change_pct, 'estimated_monthly_saving_rub': estimated_monthly_saving})
            flash(f'Оценка сохранена: изменение удельного потребления {change_pct:+.1f}%; расчётное изменение затрат {estimated_monthly_saving:,.2f} ₽/мес. Это наблюдаемое изменение, не причинное доказательство.', 'success')
        except Exception as exc:
            flash(f'Не удалось оценить эффект: {exc}', 'error')
        return redirect(url_for('impact_page'))

    @app.route('/branches/<int:branch_id>/floorplan', methods=['POST'])
    @roles_required('admin', 'regional_manager', 'manager')
    def upload_floorplan(branch_id):
        assert_branch_access(branch_id)
        f = request.files.get('floorplan')
        if not f or not f.filename:
            flash('Выберите файл плана помещения.', 'error')
            return redirect(url_for('branch_detail', branch_id=branch_id))
        try:
            ext = validate_image_upload(f)
        except ValueError as exc:
            flash(str(exc), 'error')
            return redirect(url_for('branch_detail', branch_id=branch_id))
        if ext not in ALLOWED_IMAGES:
            flash('План должен быть изображением PNG, JPG или WEBP.', 'error')
            return redirect(url_for('branch_detail', branch_id=branch_id))
        name = f'floor_{branch_id}_{uuid.uuid4().hex}{ext}'
        f.save(UPLOAD_DIR / name)
        with db() as c:
            c.execute('''INSERT INTO floorplans(branch_id,filename,updated_at) VALUES(?,?,?)
                         ON CONFLICT(branch_id) DO UPDATE SET filename=excluded.filename,updated_at=excluded.updated_at''',
                      (branch_id, name, datetime.now().isoformat(timespec='seconds')))
        audit_event('upload', 'floorplan', branch_id)
        flash('План помещения сохранён.', 'success')
        return redirect(url_for('branch_detail', branch_id=branch_id))

    @app.route('/meter-photos', methods=['GET', 'POST'])
    @login_required
    def meter_photos_page():
        if request.method == 'POST':
            if current_user()['role'] not in ('admin', 'regional_manager', 'manager', 'employee', 'maintenance'):
                abort(403)
            try:
                bid = int(request.form['branch_id'])
                assert_branch_access(bid)
                resource = request.form['resource']
                photo_date = parse_date(request.form.get('date') or date.today().isoformat(), 'Дата фотографии').isoformat()
                if resource not in resource_catalog():
                    raise ValueError('Неизвестный ресурс')
                f = request.files.get('photo')
                if not f or not f.filename:
                    raise ValueError('Выберите фотографию счётчика')
                document_type = request.form.get('document_type', 'period')
                if document_type not in {'receipt', 'cumulative', 'period'}:
                    raise ValidationError('Выберите вид документа.')
                ext = validate_image_upload(f)
                name = f'meter_{bid}_{uuid.uuid4().hex}{ext}'
                f.save(UPLOAD_DIR / name)
                ocr_value = None
                ocr_confidence = None
                ocr_details = ''
                ocr_tariff = ocr_amount = None
                ocr_status = 'manual_review'
                ocr_note = 'Фото сохранено. OCR недоступен; введите значение вручную.'
                try:
                    from ocr import extract_document
                    extracted = extract_document(UPLOAD_DIR / name, document_type)
                    ocr_value, ocr_confidence = extracted['value'], extracted['confidence']
                    ocr_tariff = extracted['fields'].get('tariff')
                    ocr_amount = extracted['fields'].get('amount')
                    labels = {'consumption':'Расход / показание', 'tariff':'Тариф', 'amount':'К оплате'}
                    ocr_details = '; '.join(f'{labels[k]}: {v:g}' for k,v in extracted['fields'].items())
                    if ocr_value is not None:
                        ocr_status = 'needs_confirmation'
                        ocr_note = 'Обязательно сверьте цифры с оригиналом. OCR ничего не начисляет автоматически.'
                    else:
                        ocr_note = 'Не найдено однозначное значение с достаточной оценкой уверенности. Введите значение вручную.'
                except Exception:
                    pass
                with db() as c:
                    c.execute("""INSERT INTO meter_photos(branch_id,resource,photo,date,ocr_value,ocr_status,ocr_note,uploaded_by,created_at,
                                 document_type,ocr_confidence,ocr_details,ocr_tariff,ocr_amount) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                              (bid,resource,name,photo_date,ocr_value,ocr_status,ocr_note,current_user()['id'],datetime.now().isoformat(timespec='seconds'),
                               document_type,ocr_confidence,ocr_details,ocr_tariff,ocr_amount))
                audit_event('upload', 'meter_photo', name, {'branch_id': bid, 'resource': resource, 'ocr_candidate_found': ocr_value is not None})
                flash(ocr_note, 'success' if ocr_value is not None else 'error')
            except HTTPException:
                raise
            except Exception as exc:
                flash(f'Фото не обработано: {exc}', 'error')
            return redirect(url_for('meter_photos_page'))
        photo_where, photo_args = branch_filter('b')
        photos = [dict(row) for row in rows('''SELECT p.*,b.branch_name,
                    (SELECT t.tariff FROM tariffs t WHERE t.region=b.region AND t.resource=p.resource
                     AND t.valid_from<=p.date ORDER BY t.valid_from DESC LIMIT 1) journal_tariff
                    FROM meter_photos p JOIN branches b USING(branch_id) WHERE 1=1''' +
                    photo_where + ' ORDER BY p.id DESC LIMIT 100', photo_args)]
        for photo in photos:
            tariff = photo['journal_tariff']
            if photo['document_type']=='receipt' and tariff is not None and photo['ocr_value'] is not None:
                try:
                    photo['estimate'] = reading_cost(photo['ocr_value'], tariff)
                    photo['differs'] = receipt_differs(photo,tariff,photo['estimate'])
                except ValidationError:
                    pass
        branches = accessible_branches()
        return render_template('meter_photos.html', photos=photos, branches=branches)

    @app.route('/meter-photos/<int:photo_id>/confirm', methods=['POST'])
    @login_required
    def confirm_meter_photo(photo_id):
        p = rows('SELECT * FROM meter_photos WHERE id=?', (photo_id,))
        if not p:
            abort(404)
        p = p[0]
        assert_branch_access(p['branch_id'])
        try:
            if p['ocr_status'] == 'confirmed':
                raise ValidationError('Этот документ уже подтверждён.')
            value = finite_number(request.form.get('consumption'), 'Показание', minimum=0)
            previous = None
            consumption = value
            if p['document_type'] == 'cumulative':
                previous = finite_number(request.form.get('previous_register'), 'Предыдущее показание счётчика', minimum=0)
                if previous > value:
                    raise ValidationError('Новое накопительное показание меньше предыдущего. Проверьте ввод или замену счётчика.')
                consumption = value - previous
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                state = c.execute('SELECT ocr_status FROM meter_photos WHERE id=?',(photo_id,)).fetchone()
                if not state or state['ocr_status']=='confirmed':
                    raise ValidationError('Этот документ уже подтверждён.')
                if not c.execute("SELECT 1 FROM dictionaries WHERE category='resource' AND value=? AND active=1",
                                 (p['resource'],)).fetchone():
                    raise ValidationError('Ресурс в архиве. Для подтверждения включите его в справочнике.')
                b = c.execute('SELECT region,monthly_visitors,area_m2 FROM branches WHERE branch_id=?',
                              (p['branch_id'],)).fetchone()
                tariff = resolve_tariff(c, b['region'], p['resource'], p['date'])
                cost = reading_cost(consumption,tariff)
                if p['document_type']=='receipt' and receipt_differs(p,tariff,cost) and 'ack_difference' not in request.form:
                    raise ValidationError(f'Расхождение с квитанцией. По тарифу справочника {tariff:g} ₽/ед. '
                                          f'сумма в журнале составит {cost:.2f} ₽. Подтвердите расхождение.')
                c.execute('''INSERT INTO readings(branch_id,date,resource,consumption,tariff,cost_rub,visitors,source,visitors_basis,area_at_reading)
                             VALUES(?,?,?,?,?,?,?,'photo_confirmed','monthly',?) ON CONFLICT(branch_id,date,resource) DO UPDATE SET
                             consumption=excluded.consumption,tariff=excluded.tariff,cost_rub=excluded.cost_rub,
                             visitors=excluded.visitors,source='photo_confirmed',visitors_basis='monthly' ''',
                          (p['branch_id'], p['date'], p['resource'], consumption, tariff, cost,
                           b['monthly_visitors'],b['area_m2']))
                c.execute("UPDATE meter_photos SET ocr_status='confirmed',ocr_value=?,previous_register=?,confirmed_consumption=?,ocr_note='Показание подтверждено пользователем и внесено в журнал.' WHERE id=?", (value,previous,consumption,photo_id))
            audit_event('confirm', 'meter_photo', photo_id, {'branch_id': p['branch_id'], 'resource': p['resource'],
                        'journal_tariff':tariff,'journal_cost':cost,'receipt_difference_confirmed':
                        p['document_type']=='receipt' and receipt_differs(p,tariff,cost)})
            flash('Подтверждённое показание добавлено в журнал.', 'success')
        except Exception as exc:
            flash(f'Не удалось подтвердить показание: {exc}', 'error')
        return redirect(url_for('meter_photos_page'))

    @app.route('/notifications')
    @login_required
    def notifications_page():
        where,args = branch_filter()
        cutoff = (date.today() + timedelta(days=14)).isoformat()
        tasks = rows("""SELECT w.*,b.branch_name FROM works w JOIN branches b USING(branch_id)
                        WHERE w.status!='completed' AND (w.planned_date<=? OR w.status='overdue')"""+
                     where+' ORDER BY w.planned_date', (cutoff,*args))
        today = date.today().isoformat()
        overdue = [x for x in tasks if x['planned_date'] < today or x['status'] == 'overdue']
        upcoming = [x for x in tasks if today <= x['planned_date'] <= cutoff and x['status'] != 'overdue']
        return render_template('notifications.html', overdue=overdue, upcoming=upcoming)

    @app.route('/api/v1/summary')
    @api_login_required
    def api_summary():
        where, args, _ = network_filters()
        month = request.args.get('month','')
        first,last = month_bounds(month)
        reading_where = where + (' AND r.date BETWEEN ? AND ?' if first else '')
        reading_args = (*args,first,last) if first else args
        n = scalar('SELECT COUNT(*) FROM branches b WHERE 1=1' + where, args)
        stats = rows('''SELECT COALESCE(SUM(r.cost_rub),0) cost,COUNT(*) records,COUNT(DISTINCT r.branch_id) covered
                        FROM readings r JOIN branches b USING(branch_id) WHERE 1=1'''+reading_where,reading_args)[0]
        pending = scalar("SELECT COUNT(*) FROM works w JOIN branches b USING(branch_id) WHERE w.status!='completed'" + where, args)
        return jsonify({'branches': n, 'recorded_cost_rub': round(float(stats['cost']), 2), 'unfinished_works': pending,
                        'month': month or None, 'readings':stats['records'], 'branches_with_readings':stats['covered'],
                        'data_notice': 'Синтетические демонстрационные данные'})

    @app.route('/manifest.webmanifest')
    def pwa_manifest():
        return send_from_directory(ROOT / 'static', 'manifest.webmanifest', mimetype='application/manifest+json')

    @app.route('/service-worker.js')
    def service_worker():
        response = send_from_directory(ROOT / 'static', 'service-worker.js', mimetype='application/javascript')
        response.headers['Service-Worker-Allowed'] = '/'
        response.headers['Cache-Control'] = 'no-cache'
        return response
