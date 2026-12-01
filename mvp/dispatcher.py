"""Dispatcher routes, signed previews and transactional creation of work orders."""
import json
from contextlib import closing
from datetime import date, datetime, timedelta
from hashlib import sha256
from statistics import mean

from flask import abort, flash, redirect, render_template, request, url_for
from itsdangerous import BadData, URLSafeTimedSerializer

from decision_engine import CATALOG, build_plan, load_profiles, portfolio_metrics, rubles
from domain import ValidationError, finite_number, integer_number
from operational_profile import HORIZONS, month_index, month_label


PLANNER_ROLES = ('admin', 'regional_manager', 'manager', 'maintenance')


def init_dispatcher(connection):
    connection.executescript('''
        CREATE TABLE IF NOT EXISTS decision_plans (
            id INTEGER PRIMARY KEY, created_by INTEGER NOT NULL REFERENCES users(id),
            created_at TEXT NOT NULL, preview_digest TEXT NOT NULL UNIQUE,
            parameters TEXT NOT NULL, evidence TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS decision_plan_items (
            plan_id INTEGER NOT NULL REFERENCES decision_plans(id), branch_id INTEGER NOT NULL REFERENCES branches(branch_id),
            resource TEXT NOT NULL, work_id INTEGER NOT NULL UNIQUE REFERENCES works(work_id),
            intervention_id INTEGER REFERENCES interventions(id), evidence TEXT NOT NULL,
            PRIMARY KEY (plan_id, branch_id, resource));
    ''')


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def form_parameters(form):
    budget = form.get('budget', '50000').strip().replace(' ', '').replace('\u202f', '').replace('\xa0', '').replace(',', '.')
    budget = rubles(finite_number(budget, 'Бюджет', minimum=0, maximum=100_000_000))
    horizon = integer_number(form.get('horizon', 3), 'Горизонт', minimum=min(HORIZONS), maximum=max(HORIZONS))
    risk = integer_number(form.get('risk', 25), 'Осторожность', minimum=0, maximum=100)
    locks, excluded = (scenario_keys(form.getlist(name)) for name in ('lock', 'exclude'))
    if set(locks) & set(excluded):
        raise ValidationError('Мера не может быть закреплена и исключена одновременно.')
    adjustments = {}
    edits = form.getlist('adjust')
    if form.get('edit'):
        edits.append(':'.join(form.get(field, '') for field in ('edit', 'cost', 'lead', 'low', 'mid', 'high')))
    if len(edits) > 65:
        raise ValidationError('Слишком много смет в одном расчёте.')
    for edit in edits:
        parts = edit.split(':')
        if len(parts) != 7 or not parts[0].isascii() or not parts[0].isdigit() or len(parts[0]) > 18 or parts[1] not in CATALOG:
            raise ValidationError('Не удалось определить отделение и ресурс для сметы.')
        branch, resource, cost, lead, *shares = parts
        shares = [finite_number(x, 'Доля', minimum=0, maximum=100) / 100 for x in shares]
        if shares != sorted(shares):
            raise ValidationError('Доли должны идти по возрастанию от нижней оценки к верхней.')
        adjustments[f'{int(branch)}:{resource}'] = [rubles(finite_number(cost, 'Смета', minimum=0, maximum=100_000_000)),
                                                  integer_number(lead, 'Срок', minimum=0, maximum=2), *shares]
    return {'region': form.get('region', '').strip(), 'budget': budget, 'risk': risk,
            'horizon': horizon, 'adjustments': adjustments, 'locks': locks, 'excluded': excluded}


def scenario_keys(values):
    if len(values) > 30:
        raise ValidationError('В одном варианте можно изменить статус до 30 мер каждого вида.')
    keys = set()
    for value in values:
        branch, sep, resource = value.partition(':')
        if not sep or not branch.isascii() or not branch.isdecimal() or len(branch) > 18 or resource not in CATALOG:
            raise ValidationError('Недопустимый ключ мероприятия.')
        keys.add(f'{int(branch)}:{resource}')
    return sorted(keys)


def plan_evidence(plan):
    keys = ('period', 'stale', 'curve', 'status', 'spent', 'projected', 'covered_objects', 'scope_count',
            'payback', 'remaining', 'gross', 'low', 'high', 'value', 'greedy_value')
    return {key: plan[key] for key in keys}


def portfolio_digest(plan):
    options = sorted(plan['options'], key=lambda candidate: candidate['key'])
    return digest([plan_evidence(plan), options])


def review_works(candidates):
    return {work['work_id']: work for candidate in candidates for work in candidate['unscoped_works']}.values()


def save_item(connection, plan_id, candidate, period, user_id, now, form, save_custom):
    cost = candidate['investment'] / 100
    description = candidate['title'] + '. ' + candidate['reason']
    work_id = connection.execute('''INSERT INTO works(branch_id,work_type,planned_date,status,estimated_cost_rub,responsible,description,resource)
                  VALUES(?,?,?,'planned',?,?,?,?)''',
                  (candidate['branch_id'], candidate['title'], candidate['planned_date'], cost,
                   candidate['responsible'], description, candidate['resource'])).lastrowid
    save_custom(connection, 'work', work_id, form)
    intervention_id = None
    if candidate['kind'] == 'overuse':
        recent = candidate['recent']
        avg = mean(r['consumption'] for r in recent)
        avg_cost = mean(r['cost'] for r in recent)
        visitors = mean(r['visitors'] for r in recent) if all(r['visitors'] for r in recent) else 0
        area = mean(r['area'] or candidate['area'] for r in recent)
        start = month_label(month_index(period) - 2) + '-01'
        end = (date.fromisoformat(month_label(month_index(period) + 1) + '-01') - timedelta(days=1)).isoformat()
        intervention_id = connection.execute('''INSERT INTO interventions
               (branch_id,resource,title,action,planned_date,work_id,status,baseline_start,baseline_end,
                baseline_avg_consumption,baseline_avg_cost,baseline_avg_visitors,baseline_avg_tariff,
                baseline_intensity,normalization_unit,created_by,created_at,signal_period)
               VALUES(?,?,?,?,?,?,'planned',?,?,?,?,?,?,?,?,?,?,?)''',
               (candidate['branch_id'], candidate['resource'], candidate['title'], description, candidate['planned_date'],
                work_id, start, end, avg, avg_cost, visitors, avg_cost / avg,
                avg * 1000 / visitors if visitors else avg / area,
                'per_1000_visitors' if visitors else 'per_m2', user_id, now, period)).lastrowid
    connection.execute('INSERT INTO decision_plan_items VALUES(?,?,?,?,?,?)',
                       (plan_id, candidate['branch_id'], candidate['resource'], work_id, intervention_id, encode(candidate)))


def register_dispatcher(app, db, current_user, login_required, roles_required, branch_filter, save_custom, overview):
    serializer = URLSafeTimedSerializer(app.secret_key, salt='dispatcher-preview-v1')
    references = URLSafeTimedSerializer(app.secret_key, salt='dispatcher-reference-v1')

    def scoped_branches(connection):
        where, args = branch_filter('b')
        return {r['branch_id']: r['region'] for r in connection.execute('SELECT b.branch_id,b.region FROM branches b WHERE 1=1' + where, args)}

    def seal(user, params, plan, items, diagnostic=False):
        return serializer.dumps({'user': user['id'], 'params': params, 'keys': sorted(c['key'] for c in items),
                                 'evidence': digest(sorted(items, key=lambda c: c['key'])), 'period': plan['period'],
                                 'portfolio': None if diagnostic else portfolio_digest(plan),
                                 'diagnostic': diagnostic, 'status': plan['status'], 'greedy_value': plan['greedy_value']})

    @app.get('/')
    @login_required
    def dispatcher_page():
        if 'month' in request.args or 'type' in request.args:
            return overview()
        user = current_user()
        if user['role'] not in PLANNER_ROLES:
            return render_template('dispatcher_employee.html')
        try:
            params = form_parameters(request.args)
        except ValidationError as exc:
            abort(400, description=str(exc))
        reference_token = request.args.get('ref', '')
        reference_params = None
        reference_note = ''
        comparison = None
        if reference_token:
            try:
                reference = references.loads(reference_token, max_age=4 * 60 * 60)
                if reference['user'] != user['id']:
                    abort(403)
                reference_params = reference['params']
            except BadData:
                reference_token = ''
                reference_note = 'Срок варианта для сравнения истёк. Зафиксируйте его заново.'
        with closing(db()) as connection:
            connection.execute('BEGIN')
            scope = scoped_branches(connection)
            now = date.today()
            snapshot = load_profiles(connection, now, params['horizon'])
            plan = build_plan(connection, scope.keys(), params, now, profiles_snapshot=snapshot)
            if reference_params:
                if params['region'] != reference_params['region']:
                    reference_note = 'Сравнение доступно для одной и той же области. Верните регион варианта или выберите новый.'
                else:
                    old_plan = build_plan(connection, scope.keys(), reference_params, now,
                                          profiles_snapshot=snapshot if params['horizon'] == reference_params['horizon'] else None, lab=False)
                    current_keys, old_keys = ({c['key'] for c in item['chosen']} for item in (plan, old_plan))
                    comparison = {'params': reference_params, 'metrics': portfolio_metrics(old_plan['chosen']),
                                  'status': old_plan['status'],
                                  'added': [c for c in plan['chosen'] if c['key'] not in old_keys],
                                  'removed': [c for c in old_plan['chosen'] if c['key'] not in current_keys]}
            custom = connection.execute("SELECT * FROM custom_fields WHERE entity='work' AND active=1 ORDER BY id").fetchall()
            recent = connection.execute('SELECT id,created_at FROM decision_plans WHERE created_by=? ORDER BY id DESC LIMIT 5',
                                        (user['id'],)).fetchall()
        chosen = plan['chosen']
        query = dict(query_params(params), ref=reference_token or None)
        reference_link = references.dumps({'user': user['id'], 'params': params})
        current_metrics = portfolio_metrics(chosen)
        confirmation = seal(user, params, plan, chosen) if chosen else None
        edit = next((c for c in plan['options'] if c['key'] == request.args.get('candidate')), None)
        diagnostics = sorted(plan['diagnostics'], key=lambda c: (c['branch_id'], c['resource']))
        page = max(1, request.args.get('page', 1, type=int))
        panels = {'checks': diagnostics, 'profiles': plan['other'], 'actions': plan['options']}
        panel = request.args.get('panel', 'actions')
        if panel not in panels:
            panel = 'actions'
        candidates = panels[panel]
        pages = max(1, (len(candidates) + 11) // 12)
        page = min(page, pages)
        candidates = candidates[(page - 1) * 12:page * 12]
        diagnostic = next((c for c in diagnostics if c['key'] == request.args.get('check')), None)
        check_token = seal(user, params, plan, [diagnostic], diagnostic=True) if diagnostic else None
        return render_template('dispatcher.html', plan=plan, params=params, regions=sorted(set(scope.values())),
                               confirmation=confirmation, edit=edit, custom=custom, recent=recent, panel=panel,
                               candidates=candidates, diagnostic=diagnostic, check_token=check_token, page=page, pages=pages,
                               plan_review=list(review_works(chosen)),
                               check_review=list(review_works([diagnostic])) if diagnostic else [],
                               query=query, reference_token=reference_token, reference_link=reference_link,
                               restore_query=dict(query_params(reference_params), ref=reference_token) if reference_params else None,
                               reference_note=reference_note, comparison=comparison, current_metrics=current_metrics,
                               constrained_options={c['key']: c for c in plan['options']},
                               locked_loss=sum(c['value'] <= 0 for c in chosen),
                               effect_points=effect_points(plan['curve']))

    @app.post('/dispatcher/accept')
    @roles_required(*PLANNER_ROLES)
    def accept_decision_plan():
        token = request.form.get('token', '')
        try:
            sealed = serializer.loads(token, max_age=900)
        except BadData:
            abort(400, description='Предпросмотр недействителен или устарел. Пересчитайте план.')
        user = current_user()
        if sealed['user'] != user['id']:
            abort(403)
        preview = sha256(token.encode()).hexdigest()
        params = sealed['params']
        try:
            with closing(db()) as connection, connection:
                connection.execute('BEGIN IMMEDIATE')
                verified_user = current_user()
                if not verified_user or verified_user['role'] not in PLANNER_ROLES:
                    abort(403)
                previous = connection.execute('SELECT id FROM decision_plans WHERE preview_digest=?', (preview,)).fetchone()
                if previous:
                    return redirect(url_for('decision_plan', plan_id=previous['id']))
                scope = scoped_branches(connection)
                plan = build_plan(connection, scope.keys(), params, date.today(), sealed=sealed)
                items = ([c for c in plan['diagnostics'] if c['key'] in sealed['keys']]
                         if sealed['diagnostic'] else plan['chosen'])
                if (not items or plan['stale'] or plan['period'] != sealed['period']
                        or digest(sorted(items, key=lambda c: c['key'])) != sealed['evidence']
                        or (not sealed['diagnostic'] and portfolio_digest(plan) != sealed['portfolio'])):
                    raise ValidationError('Показания, тарифы, права или работы изменились. Пересчитайте план.')
                if not sealed['diagnostic']:
                    locks = set(params.get('locks', []))
                    keys = {c['key'] for c in items}
                    if (plan['status'] == 'infeasible' or plan['remaining'] < 0 or not locks.issubset(keys)
                            or keys.intersection(params.get('excluded', []))
                            or any(c['value'] <= 0 and c['key'] not in locks for c in items)
                            or len({c['group'] for c in items}) != len(items)):
                        raise ValidationError('Портфель не удовлетворяет бюджету или ограничениям.')
                    if any(c['value'] <= 0 for c in items) and request.form.get('confirmed_locked_loss') != 'yes':
                        raise ValidationError('Подтвердите закреплённые меры с неположительным чистым эффектом.')
                related = list(review_works(items))
                if related and request.form.get('reviewed_works') != 'yes':
                    raise ValidationError('Сверьте связанные работы без указанного ресурса и отметьте проверку в форме.')
                now = datetime.now().isoformat(timespec='seconds')
                evidence = ({'period': plan['period'], 'spent': items[0]['investment'], 'diagnostic': True}
                            if sealed['diagnostic'] else plan_evidence(plan))
                if not sealed['diagnostic']:
                    evidence['options'] = plan['options']
                    evidence['model'] = 'seasonal-profile-v1'
                evidence['reviewed_works'] = [work['work_id'] for work in related]
                plan_id = connection.execute('''INSERT INTO decision_plans(created_by,created_at,preview_digest,parameters,evidence)
                             VALUES(?,?,?,?,?)''', (user['id'], now, preview, encode(params), encode(evidence))).lastrowid
                for candidate in items:
                    save_item(connection, plan_id, candidate, plan['period'], user['id'], now, request.form, save_custom)
                connection.execute('''INSERT INTO audit_log(user_id,action,entity_type,entity_id,details,created_at)
                                      VALUES(?,'accept','decision_plan',?,?,?)''',
                                   (user['id'], str(plan_id), encode({'items': len(items)}), now))
        except ValidationError as exc:
            flash(str(exc), 'error')
            query = query_params(params)
            if sealed['diagnostic']:
                query.update(panel='checks', check=sealed['keys'][0], _anchor='decisions')
            return redirect(url_for('dispatcher_page', **query))
        return redirect(url_for('decision_plan', plan_id=plan_id))

    @app.get('/dispatcher/plans/<int:plan_id>')
    @roles_required(*PLANNER_ROLES)
    def decision_plan(plan_id):
        with closing(db()) as connection:
            saved = connection.execute('SELECT * FROM decision_plans WHERE id=? AND created_by=?',
                                       (plan_id, current_user()['id'])).fetchone()
            if not saved:
                abort(404)
            scope = scoped_branches(connection)
            items = connection.execute('SELECT * FROM decision_plan_items WHERE plan_id=? ORDER BY work_id', (plan_id,)).fetchall()
        if any(row['branch_id'] not in scope for row in items):
            abort(403)
        return render_template('dispatcher_plan.html', saved=saved, evidence=json.loads(saved['evidence']),
                               params=json.loads(saved['parameters']),
                               items=[(row, json.loads(row['evidence'])) for row in items])

def query_params(params):
    return {'region': params['region'], 'budget': params['budget'] / 100, 'risk': params['risk'],
            'horizon': params['horizon'], 'lock': params.get('locks', []), 'exclude': params.get('excluded', []),
            'adjust': [':'.join(map(str, (key, cost / 100, lead, *(round(x * 100, 8) for x in shares))))
                       for key, (cost, lead, *shares) in params['adjustments'].items()]}


def effect_points(curve):
    points = [dict(month=row['month'], net=row['idle'] - row['central']) for row in curve]
    scale = max([abs(p['net']) for p in points] + [1])
    return [dict(point, size=abs(point['net']) / scale * 50) for point in points]
