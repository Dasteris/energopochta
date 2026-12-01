from __future__ import annotations
import io, json, os, sqlite3, sys, uuid, calendar, secrets, time
from decimal import Decimal
from threading import Lock
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from hashlib import sha256
from pathlib import Path

import pandas as pd
from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, send_file, send_from_directory, session, url_for
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename
from urllib.parse import urlparse
from domain import (ValidationError, parse_date, finite_number, resolve_tariff,
                    validate_branch_payload, validate_custom_value, integer_number, reading_cost, MONTHLY_VISITORS_SQL)
from decision_engine import active_conflicts
from ui_numbers import DISPLAY_FILTERS

ROOT = Path(__file__).resolve().parent
ML_ROOT = ROOT / 'ml'
sys.path.insert(0, str(ML_ROOT))
INSTANCE_DIR = Path(os.environ.get('ENERGOPOCHTA_INSTANCE_DIR', str(ROOT / 'instance')))
DB_PATH = INSTANCE_DIR / 'energopochta.sqlite3'
UPLOAD_DIR = INSTANCE_DIR / 'uploads'
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.jinja_env.filters.update(DISPLAY_FILTERS)
APP_ENV = os.environ.get('APP_ENV', 'development').lower()
SECRET_KEY = os.environ.get('SECRET_KEY', '').strip()
if APP_ENV == 'production' and (len(SECRET_KEY) < 32 or SECRET_KEY in {'change-this-secret-before-public-deploy', 'replace-with-a-random-secret-at-least-32-characters'}):
    raise RuntimeError('Для APP_ENV=production задайте собственный случайный SECRET_KEY длиной не менее 32 символов.')
if APP_ENV == 'production' and os.environ.get('COOKIE_SECURE', '0') != '1':
    raise RuntimeError('Для APP_ENV=production включите COOKIE_SECURE=1 и используйте HTTPS.')
app.secret_key = SECRET_KEY or secrets.token_hex(32)
app.config.update(MAX_CONTENT_LENGTH=12 * 1024 * 1024, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE', '0') == '1')

RESOURCES = {
    'electricity': ('Электроэнергия', 'кВт·ч'),
    'heat': ('Тепло', 'Гкал'),
    'water': ('Вода', 'м³'),
    'gas': ('Газ', 'м³'),
}
ROLES = {
    'admin': 'Администратор', 'regional_manager': 'Региональный менеджер',
    'manager': 'Руководитель отделения', 'employee': 'Сотрудник отделения',
    'maintenance': 'Служба эксплуатации'
}

def resource_catalog(active_only=True):
    try:
        sql = "SELECT value,display_name,unit FROM dictionaries WHERE category='resource'"
        if active_only:
            sql += ' AND active=1'
        items = rows(sql+' ORDER BY value')
        catalog = {}
        for item in items:
            code = item['value']
            default_name, default_unit = RESOURCES.get(code, (code, 'ед.'))
            catalog[code] = (item['display_name'] or default_name, item['unit'] or default_unit)
        return catalog
    except Exception:
        # Только до инициализации БД используем базовый набор.
        return RESOURCES.copy()
DEMO_USERS = {
    'admin': ('admin123', 'admin'), 'region': ('region123', 'regional_manager'),
    'manager': ('manager123', 'manager'), 'employee': ('employee123', 'employee'),
    'service': ('service123', 'maintenance')
}


def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    con.execute('PRAGMA busy_timeout=30000')
    con.execute('PRAGMA synchronous=NORMAL')
    return con


def init_db():
    with db() as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.executescript('''
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT, role TEXT, region TEXT, branch_id INTEGER REFERENCES branches(branch_id), is_active INTEGER NOT NULL DEFAULT 1, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS branches(
          branch_id INTEGER PRIMARY KEY, branch_name TEXT NOT NULL, region TEXT NOT NULL, climate_zone TEXT,
          branch_type TEXT NOT NULL, area_m2 REAL NOT NULL, floors INTEGER DEFAULT 1, open_hours_per_day INTEGER DEFAULT 8,
          monthly_visitors INTEGER DEFAULT 0, responsible TEXT, address TEXT, opening_hours TEXT, photo TEXT, notes TEXT);
        CREATE TABLE IF NOT EXISTS tariffs(id INTEGER PRIMARY KEY AUTOINCREMENT, region TEXT NOT NULL, resource TEXT NOT NULL, tariff REAL NOT NULL, valid_from TEXT DEFAULT '2025-01-01', UNIQUE(region,resource,valid_from));
        CREATE TABLE IF NOT EXISTS readings(
          id INTEGER PRIMARY KEY AUTOINCREMENT, branch_id INTEGER NOT NULL REFERENCES branches(branch_id), date TEXT NOT NULL,
          resource TEXT NOT NULL, consumption REAL NOT NULL CHECK(consumption>=0), tariff REAL NOT NULL CHECK(tariff>=0),
          cost_rub REAL NOT NULL, visitors INTEGER DEFAULT 0, source TEXT DEFAULT 'manual', created_at TEXT DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(branch_id,date,resource));
        CREATE TABLE IF NOT EXISTS works(
          work_id INTEGER PRIMARY KEY AUTOINCREMENT, branch_id INTEGER NOT NULL REFERENCES branches(branch_id), work_type TEXT NOT NULL,
          planned_date TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'planned', estimated_cost_rub REAL DEFAULT 0,
          responsible TEXT, description TEXT, completed_date TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, resource TEXT);
        CREATE TABLE IF NOT EXISTS dictionaries(id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT NOT NULL, value TEXT NOT NULL, active INTEGER DEFAULT 1, display_name TEXT, unit TEXT, UNIQUE(category,value));
        CREATE TABLE IF NOT EXISTS equipment(id INTEGER PRIMARY KEY AUTOINCREMENT, branch_id INTEGER NOT NULL REFERENCES branches(branch_id), equipment_type TEXT NOT NULL, equipment_name TEXT, installed_on TEXT, condition TEXT DEFAULT 'Работает', notes TEXT);
        CREATE TABLE IF NOT EXISTS custom_fields(id INTEGER PRIMARY KEY AUTOINCREMENT, entity TEXT NOT NULL, name TEXT NOT NULL, field_type TEXT NOT NULL, required INTEGER DEFAULT 0, UNIQUE(entity,name));
        CREATE TABLE IF NOT EXISTS custom_values(id INTEGER PRIMARY KEY AUTOINCREMENT, field_id INTEGER REFERENCES custom_fields(id), entity_id TEXT NOT NULL, value TEXT, UNIQUE(field_id,entity_id));
        CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER REFERENCES users(id), action TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT, details TEXT, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS api_tokens(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id),
          label TEXT NOT NULL, digest TEXT NOT NULL UNIQUE, expires_at INTEGER NOT NULL,
          revoked_at INTEGER, created_at INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_readings_date ON readings(date);
        CREATE INDEX IF NOT EXISTS idx_readings_branch ON readings(branch_id);
        CREATE INDEX IF NOT EXISTS idx_works_date ON works(planned_date);
        CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);
        ''')
        # Additive migrations preserve existing local databases.
        if 'resource' not in {r['name'] for r in c.execute('PRAGMA table_info(works)')}:
            c.execute('ALTER TABLE works ADD COLUMN resource TEXT')
        user_cols = {r['name'] for r in c.execute('PRAGMA table_info(users)').fetchall()}
        if 'branch_id' not in user_cols:
            c.execute('ALTER TABLE users ADD COLUMN branch_id INTEGER REFERENCES branches(branch_id)')
        if 'is_active' not in user_cols:
            c.execute('ALTER TABLE users ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1')
        if 'created_at' not in user_cols:
            c.execute('ALTER TABLE users ADD COLUMN created_at TEXT')
        dict_cols = {r['name'] for r in c.execute('PRAGMA table_info(dictionaries)').fetchall()}
        if 'display_name' not in dict_cols:
            c.execute('ALTER TABLE dictionaries ADD COLUMN display_name TEXT')
        if 'unit' not in dict_cols:
            c.execute('ALTER TABLE dictionaries ADD COLUMN unit TEXT')
        reading_cols = {r['name'] for r in c.execute('PRAGMA table_info(readings)')}
        if 'visitors_basis' not in reading_cols:
            c.execute("ALTER TABLE readings ADD COLUMN visitors_basis TEXT NOT NULL DEFAULT 'legacy'")
            c.execute("UPDATE readings SET visitors_basis='monthly' WHERE source IN ('synthetic_import','photo_confirmed')")
        if 'area_at_reading' not in reading_cols:
            c.execute('ALTER TABLE readings ADD COLUMN area_at_reading REAL')
            c.execute('''UPDATE readings SET area_at_reading=(SELECT area_m2 FROM branches
                         WHERE branches.branch_id=readings.branch_id)''')
        field_cols = {r['name'] for r in c.execute('PRAGMA table_info(custom_fields)')}
        if 'active' not in field_cols:
            c.execute('ALTER TABLE custom_fields ADD COLUMN active INTEGER NOT NULL DEFAULT 1')
        if c.execute('SELECT COUNT(*) FROM branches').fetchone()[0] == 0:
            import_data(c)
        branch = c.execute("SELECT branch_id FROM branches WHERE region='Центральный' ORDER BY branch_id LIMIT 1").fetchone()
        if branch is None:
            branch = c.execute('SELECT branch_id FROM branches ORDER BY branch_id LIMIT 1').fetchone()
        demo_branch = int(branch[0]) if branch else None
        c.execute('''UPDATE users SET branch_id=(SELECT MIN(b.branch_id) FROM branches b WHERE b.region=users.region)
                     WHERE role IN ('manager','employee') AND branch_id IS NULL AND region IS NOT NULL''')
        if APP_ENV != 'production' and os.environ.get('SEED_DEMO_USERS', '1') == '1':
            for username, (password, role) in DEMO_USERS.items():
                region = 'Центральный' if role in ('regional_manager','manager','employee') else None
                branch_id = demo_branch if role in ('manager','employee') else None
                c.execute('''INSERT OR IGNORE INTO users(username,password_hash,role,region,branch_id,is_active)
                             VALUES(?,?,?,?,?,1)''', (username, generate_password_hash(password), role, region, branch_id))
        seed_directories(c)


def import_data(c):
    raw = ML_ROOT / 'data' / 'raw'
    branches = pd.read_csv(raw / 'branches.csv').fillna('')
    for r in branches.to_dict('records'):
        c.execute('''INSERT OR IGNORE INTO branches(branch_id,branch_name,region,climate_zone,branch_type,area_m2,floors,
          open_hours_per_day,monthly_visitors,responsible,address,opening_hours) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
          (int(r['branch_id']),r['branch_name'],r['region'],r.get('climate_zone',''),r['branch_type'],float(r['area_m2']),
           int(r['floors']),int(r['open_hours_per_day']),int(r['monthly_visitors']),r.get('responsible',''),
           f"{r['region']}, адрес не задан (демоданные)",f"{r['open_hours_per_day']} ч/день"))
    tariffs = pd.read_csv(raw / 'tariffs.csv')
    for r in tariffs.to_dict('records'):
        c.execute('INSERT OR IGNORE INTO tariffs(region,resource,tariff) VALUES(?,?,?)',(r['region'],r['resource'],float(r['tariff'])))
    readings = pd.read_csv(raw / 'readings.csv')
    # Do not expose synthetic ground-truth anomaly labels in the operational database.
    for r in readings.to_dict('records'):
        c.execute('''INSERT OR IGNORE INTO readings(branch_id,date,resource,consumption,tariff,cost_rub,visitors,source,visitors_basis,area_at_reading)
          VALUES(?,?,?,?,?,?,?,'synthetic_import','monthly',?)''',(int(r['branch_id']),str(r['date'])[:10],r['resource'],float(r['consumption']),
          float(r['tariff']),float(r['cost_rub']),int(r['visitors']),float(r['area_m2'])))
    works = pd.read_csv(raw / 'maintenance.csv').fillna('')
    for r in works.to_dict('records'):
        c.execute('''INSERT OR IGNORE INTO works(work_id,branch_id,work_type,planned_date,status,estimated_cost_rub)
          VALUES(?,?,?,?,?,?)''',(int(r['work_id']),int(r['branch_id']),r['work_type'],str(r['planned_date']),r['status'],float(r['estimated_cost_rub'] or 0)))


def seed_directories(c):
    defaults = {
      'resource': ['electricity','heat','water','gas'],
      'work_type': ['ТО оборудования','Поверка счётчика','Ремонт','Уборка','Энергоаудит'],
      'branch_type': ['городское','сельское','сортировочное','малое'],
      'equipment': ['Счётчик электроэнергии','Тепловой узел','Водомер','Газовый счётчик','Система освещения'],
      'status': ['planned','completed','overdue']
    }
    for cat, values in defaults.items():
        for value in values:
            c.execute('INSERT OR IGNORE INTO dictionaries(category,value) VALUES(?,?)',(cat,value))
    c.execute("INSERT OR IGNORE INTO custom_fields(entity,name,field_type,required) VALUES('branch','Год последнего энергоаудита','date',0)")
    c.execute("INSERT OR IGNORE INTO custom_fields(entity,name,field_type,required) VALUES('branch','Есть резервный источник питания','boolean',0)")


def current_user():
    if 'api_user' in g:
        return g.api_user
    if 'user_id' not in session: return None
    with db() as c:
        user = c.execute('SELECT * FROM users WHERE id=? AND is_active=1',(session['user_id'],)).fetchone()
    if user is None:
        session.clear()
    return user


def csrf_token():
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token


@app.after_request
def security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault('Permissions-Policy', 'camera=(self), microphone=(), geolocation=()')
    if request.path.startswith('/api/v1/'):
        response.headers['Cache-Control'] = 'private, no-store'
    return response


@app.before_request
def protect_csrf():
    if request.method in {'POST', 'PUT', 'PATCH', 'DELETE'}:
        expected = session.get('_csrf_token', '')
        supplied = request.form.get('csrf_token', '') or request.headers.get('X-CSRF-Token', '')
        if not expected or not supplied or not secrets.compare_digest(expected, supplied):
            abort(400, description='Проверка безопасности формы не пройдена. Обновите страницу и повторите действие.')


def safe_next_url(target):
    if not target:
        return url_for('dispatcher_page')
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc or not target.startswith('/') or target.startswith('//') or '\\' in target:
        return url_for('dispatcher_page')
    return target


def validate_image_upload(upload):
    if not upload or not upload.filename:
        raise ValidationError('Выберите изображение.')
    ext = Path(secure_filename(upload.filename)).suffix.lower()
    allowed = {'.png': 'PNG', '.jpg': 'JPEG', '.jpeg': 'JPEG', '.webp': 'WEBP'}
    if ext not in allowed:
        raise ValidationError('Допустимы только PNG, JPG и WEBP.')
    try:
        from PIL import Image
        image = Image.open(upload.stream)
        image.verify()
        if image.format != allowed[ext]:
            raise ValidationError('Формат файла не соответствует расширению.')
        upload.stream.seek(0)
        image = Image.open(upload.stream)
        if image.width > 12000 or image.height > 12000:
            raise ValidationError('Размер изображения слишком большой.')
        upload.stream.seek(0)
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError('Файл не является корректным изображением.') from exc
    return ext


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not current_user(): return redirect(url_for('login', next=request.path))
        return fn(*a, **kw)
    return wrapper


def api_login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        authorization = request.headers.get('Authorization')
        if authorization is not None:
            scheme, _, token = authorization.partition(' ')
            user = None
            if scheme.lower()=='bearer' and token.isascii() and 1 <= len(token) <= 100:
                digest = sha256(token.encode('ascii')).hexdigest()
                with db() as c:
                    user = c.execute('''SELECT u.* FROM api_tokens t JOIN users u ON u.id=t.user_id
                                        WHERE t.digest=? AND t.revoked_at IS NULL AND t.expires_at>? AND u.is_active=1''',
                                     (digest,int(time.time()))).fetchone()
            if user is not None:
                g.api_user = user
                return fn(*args, **kwargs)
        elif current_user() is not None:
            return fn(*args, **kwargs)
        return jsonify(error='Требуется действующий токен API или браузерная сессия.'), 401, {'WWW-Authenticate':'Bearer'}
    return wrapper


def roles_required(*roles):
    def deco(fn):
        @wraps(fn)
        @login_required
        def wrapper(*a, **kw):
            u=current_user()
            if u['role'] not in roles: abort(403)
            return fn(*a, **kw)
        return wrapper
    return deco


def rows(sql, args=()):
    with db() as c: return c.execute(sql,args).fetchall()


def scalar(sql,args=()):
    with db() as c: return c.execute(sql,args).fetchone()[0]


def audit_event(action, entity_type, entity_id=None, details=None):
    user = current_user()
    with db() as c:
        c.execute('''INSERT INTO audit_log(user_id,action,entity_type,entity_id,details,created_at)
                     VALUES(?,?,?,?,?,?)''',
                  (user['id'] if user else None, action, entity_type,
                   str(entity_id) if entity_id is not None else None,
                   json.dumps(details or {}, ensure_ascii=False, default=str),
                   datetime.now().isoformat(timespec='seconds')))


def branch_options():
    where,args=branch_filter('branches')
    return rows('SELECT branch_id,branch_name FROM branches WHERE 1=1'+where+' ORDER BY branch_id',args)


def branch_filter(alias='b'):
    u = current_user()
    if not u:
        return ' AND 1=0', ()
    if u['role'] in ('manager', 'employee'):
        if u['branch_id'] is not None:
            return f" AND {alias}.branch_id=? AND {alias}.region=?", (int(u['branch_id']), u['region'])
        # An unassigned branch account must fail closed rather than see the whole network.
        return ' AND 1=0', ()
    if u['role'] == 'regional_manager':
        return (f" AND {alias}.region=?", (u['region'],)) if u['region'] else (' AND 1=0', ())
    return '', ()


def network_filters():
    region = request.args.get('region', '').strip()
    branch_type = request.args.get('type', '').strip()
    where, args = branch_filter()
    for column, value in (('region', region), ('branch_type', branch_type)):
        if value:
            where += f' AND b.{column}=?'
            args += (value,)
    return where, args, {'region': region, 'type': branch_type}


def network_options():
    where, args = branch_filter()
    entries = rows('SELECT DISTINCT region,branch_type FROM branches b WHERE 1=1'+where,args)
    return sorted({x['region'] for x in entries}), sorted({x['branch_type'] for x in entries})


def month_bounds(period):
    if not period:
        return '', ''
    try:
        start = date.fromisoformat(period+'-01')
        end = start.replace(day=calendar.monthrange(start.year,start.month)[1])
        return start.isoformat(), end.isoformat()
    except ValueError:
        abort(400, description='Укажите месяц в формате ГГГГ-ММ.')

def assert_branch_access(branch_id):
    u = current_user()
    b = rows('SELECT branch_id,region FROM branches WHERE branch_id=?', (branch_id,))
    if not b:
        abort(404)
    if u:
        if u['role'] in ('manager', 'employee'):
            if u['branch_id'] is None or int(u['branch_id']) != int(branch_id):
                abort(403)
        if u['role'] == 'regional_manager' and (not u['region'] or b[0]['region'] != u['region']):
            abort(403)
        if u['role'] in ('manager', 'employee') and u['region'] and b[0]['region'] != u['region']:
            abort(403)
    return b[0]


def mark_overdue():
    with db() as c:
        c.execute("UPDATE works SET status='overdue' WHERE status='planned' AND planned_date < ?",(date.today().isoformat(),))


def _get_ml_outputs_uncached():
    """Run the existing trained ML artifacts against operational readings; fallback stays explicit."""
    try:
        from src.energy_ml.pipeline import load_artifacts, score_readings, forecast_next_month, build_benchmark_for_app, build_recommendations_for_app
        from src.energy_ml.recommendations import prioritize_checks
        cutoff = date.today().replace(day=1).isoformat()
        with db() as c:
            b=pd.read_sql_query('SELECT * FROM branches',c)
            r=pd.read_sql_query('''SELECT r.*,COALESCE(r.area_at_reading,b.area_m2) area_m2,b.region,b.branch_type,b.climate_zone
                                   FROM readings r JOIN branches b USING(branch_id) WHERE r.date<? ORDER BY r.date''',
                                c,params=(cutoff,))
            monthly_visits = pd.read_sql_query(f'''SELECT branch_id,resource,substr(date,1,7)||'-01' date,
                                                  {MONTHLY_VISITORS_SQL} visitors
                                                  FROM readings WHERE date<? GROUP BY branch_id,resource,substr(date,1,7)''',
                                                c,params=(cutoff,))
        r = r[r['resource'].isin(RESOURCES.keys())].copy()
        if r.empty: return [], [], [], 'Нет показаний за завершённые месяцы по ресурсам, поддерживаемым ML-моделями'
        models=load_artifacts(ML_ROOT/'artifacts')
        # Weather and night load exist only for the matching imported synthetic observation.
        raw=pd.read_csv(ML_ROOT/'data'/'raw'/'readings.csv',parse_dates=['date'])
        raw['date']=pd.to_datetime(raw['date'])
        r['date']=pd.to_datetime(r['date'])
        context=raw[['branch_id','date','resource','temperature_c','night_share']].drop_duplicates(
            ['branch_id','date','resource'])
        operational=r.merge(context,on=['branch_id','date','resource'],how='left')
        non_synthetic = operational['source'].ne('synthetic_import')
        operational.loc[non_synthetic, ['temperature_c','night_share']] = float('nan')
        operational['known_context'] = operational[['temperature_c','night_share']].notna().all(axis=1)
        operational['year']=pd.to_datetime(operational['date']).dt.year
        operational['month']=pd.to_datetime(operational['date']).dt.month
        operational['is_synthetic_anomaly']=0
        operational['synthetic_anomaly_type']='none'
        operational['date'] = operational['date'].dt.to_period('M').dt.to_timestamp()
        raw = operational.groupby(['branch_id', 'resource', 'date'], as_index=False).agg(
            consumption=('consumption', 'sum'), cost_rub=('cost_rub', 'sum'),
            tariff=('tariff', 'last'),
            area_m2=('area_m2', 'mean'), region=('region', 'first'),
            branch_type=('branch_type', 'first'), climate_zone=('climate_zone', 'first'),
            temperature_c=('temperature_c', 'mean'), night_share=('night_share', 'mean'),
            known_context=('known_context', 'all'),
            year=('year', 'first'), month=('month', 'first'),
            is_synthetic_anomaly=('is_synthetic_anomaly', 'first'),
            synthetic_anomaly_type=('synthetic_anomaly_type', 'first'))
        raw.loc[~raw['known_context'], ['temperature_c','night_share']] = float('nan')
        monthly_visits['date'] = pd.to_datetime(monthly_visits['date'])
        raw = raw.merge(monthly_visits,on=['branch_id','resource','date'],validate='one_to_one')
        scored=score_readings(raw,models)
        benchmark=build_benchmark_for_app(b,raw)
        rec=build_recommendations_for_app(b,scored,benchmark)
        forecast=forecast_next_month(raw,models)
        scored['period'] = scored['date'].dt.strftime('%Y-%m')
        signal_columns = ['branch_id','resource','date','period','is_anomaly','anomaly_score','history_ratio']
        signals = scored[signal_columns]
        checks = prioritize_checks(rec.to_dict('records'), signals)
        return signals.to_dict('records'), checks, forecast.to_dict('records'), 'Модели ML загружены'
    except Exception as e:
        # The service remains usable if ML dependencies/artifacts are unavailable.
        return [], [], [], f'Резервный режим: {type(e).__name__}: {e}'


_ML_CACHE = {'key': None, 'at': 0.0, 'value': None}
_ML_LOCK = Lock()

def get_ml_outputs():
    """Keep successful inference for the data revision and retry failures briefly."""
    with _ML_LOCK:
        models = tuple((path.name, path.stat().st_mtime_ns) for path in sorted((ML_ROOT / 'artifacts').glob('*_selected.joblib')))
        key = (DB_PATH, date.today().replace(day=1), scalar('SELECT version FROM reading_revision WHERE id=1'), models)
        now = time.monotonic()
        if (_ML_CACHE['key'] == key and _ML_CACHE['value'] is not None
                and (not _ML_CACHE['value'][3].startswith('Резервный режим') or now - _ML_CACHE['at'] < 120)):
            return _ML_CACHE['value']
        value = _get_ml_outputs_uncached()
        _ML_CACHE.update(key=key, at=time.monotonic(), value=value)
        return value


@app.context_processor
def inject_globals():
    u=current_user()
    directory_data={}
    if u:
        for item in rows('SELECT category,value FROM dictionaries WHERE active=1 ORDER BY category,value'):
            directory_data.setdefault(item['category'],[]).append(item['value'])
    return {'current_user':u,'roles':ROLES,'resource_names':resource_catalog(),
            'historical_resources':resource_catalog(active_only=False),
            'today':date.today().isoformat(),'directory_data':directory_data,'csrf_token':csrf_token}


@app.route('/uploads/<path:filename>')
@login_required
def uploaded_file(filename):
    # Uploaded images are private to the branch's access scope.
    refs = rows('''SELECT branch_id FROM branches WHERE photo=?
                  UNION SELECT branch_id FROM floorplans WHERE filename=?
                  UNION SELECT branch_id FROM meter_photos WHERE photo=?''', (filename, filename, filename))
    if not refs:
        abort(404)
    for ref in refs:
        assert_branch_access(ref['branch_id'])
    return send_from_directory(UPLOAD_DIR, filename)

@app.route('/login',methods=['GET','POST'])
def login():
    if request.method=='POST':
        username=request.form.get('username','').strip(); password=request.form.get('password','')
        with db() as c: u=c.execute('SELECT * FROM users WHERE username=? AND is_active=1',(username,)).fetchone()
        if u and check_password_hash(u['password_hash'],password):
            session.clear()
            session['user_id'] = u['id']
            return redirect(safe_next_url(request.args.get('next')))
        flash('Неверный логин или пароль','error')
    return render_template('login.html')

@app.route('/logout', methods=['POST'])
@login_required
def logout():
    session.clear()
    return redirect(url_for('login'))

@app.route('/overview')
@login_required
def dashboard():
    where,args,filters=network_filters()
    previous = date.today().replace(day=1)-timedelta(days=1)
    period = request.args.get('month', previous.strftime('%Y-%m'))
    first,last = month_bounds(period)
    if not first:
        period = previous.strftime('%Y-%m')
        first,last = month_bounds(period)
    reading_filter = where + ' AND r.date BETWEEN ? AND ?'
    reading_args = (*args,first,last)
    n_branches=scalar('SELECT COUNT(*) FROM branches b WHERE 1=1'+where,args)
    entries=rows('''SELECT resource, SUM(cost_rub) cost, COUNT(*) records
                    FROM readings r JOIN branches b USING(branch_id) WHERE 1=1'''+reading_filter+
                 ' GROUP BY resource ORDER BY cost DESC',reading_args)
    covered=scalar('SELECT COUNT(DISTINCT r.branch_id) FROM readings r JOIN branches b USING(branch_id) WHERE 1=1'+reading_filter,reading_args)
    n_readings=sum(r['records'] for r in entries)
    total_cost=sum(r['cost'] for r in entries)
    work_filter = " FROM works w JOIN branches b USING(branch_id) WHERE w.status!='completed'"+where
    pending=scalar('SELECT COUNT(*)'+work_filter,args)
    today = date.today().isoformat()
    overdue_count = scalar('SELECT COUNT(*)'+work_filter+' AND w.planned_date<?',(*args,today))
    overdue=rows('SELECT w.work_id,w.work_type,w.planned_date,b.branch_name'+work_filter+
                 ' AND w.planned_date<? ORDER BY w.planned_date,w.work_id LIMIT 4',(*args,today))
    project_counts = rows("""SELECT COUNT(*) amount,
        SUM(CASE WHEN w.status='completed' AND i.status!='measured' THEN 1 ELSE 0 END) waiting,
        SUM(CASE WHEN w.status='completed' AND i.status='measured' THEN 1 ELSE 0 END) measured
        FROM interventions i JOIN branches b USING(branch_id) LEFT JOIN works w ON w.work_id=i.work_id
        WHERE 1=1"""+where,args)[0]
    recent=rows('''SELECT substr(r.date,1,7) month, SUM(cost_rub) cost
                   FROM readings r JOIN branches b USING(branch_id)
                   WHERE r.date<=?'''+where+''' GROUP BY month ORDER BY month DESC LIMIT 6''',(last,*args))
    top=rows('''SELECT b.branch_id,b.branch_name,b.region,SUM(r.cost_rub) cost FROM branches b JOIN readings r USING(branch_id)
      WHERE 1=1'''+reading_filter+''' GROUP BY b.branch_id ORDER BY cost DESC LIMIT 6''',reading_args)
    recent=list(reversed(recent))
    max_recent_cost=max([float(x['cost']) for x in recent],default=1) or 1
    regions, types = network_options()
    return render_template('dashboard.html',n_branches=n_branches,n_readings=n_readings,total_cost=total_cost,
                           pending=pending,recent=recent,max_recent_cost=max_recent_cost,top=top,covered=covered,
                           period=period,first=first,last=last,filters=filters,regions=regions,types=types,
                           entries=entries,overdue=overdue,overdue_count=overdue_count,project_counts=project_counts)

def pagination_args(default_size=50, max_size=100):
    try:
        page = min(10_000_000, max(1, int(request.args.get('page', 1))))
        per_page = min(max_size, max(10, int(request.args.get('per_page', default_size))))
    except (TypeError, ValueError):
        page, per_page = 1, default_size
    return page, per_page, (page - 1) * per_page


@app.route('/branches')
@login_required
def branches_page():
    region=request.args.get('region',''); typ=request.args.get('type',''); q=request.args.get('q','').strip()
    sql='SELECT * FROM branches WHERE 1=1'; args=[]
    if region: sql+=' AND region=?'; args.append(region)
    if typ: sql+=' AND branch_type=?'; args.append(typ)
    if q: sql+=' AND (branch_name LIKE ? OR address LIKE ? OR responsible LIKE ?)'; args += [f'%{q}%']*3
    where, wargs=branch_filter('branches'); sql+=where; args+=list(wargs)
    total = scalar('SELECT COUNT(*) FROM (' + sql + ')', args)
    page, per_page, offset = pagination_args()
    sql += ' ORDER BY branch_id LIMIT ? OFFSET ?'
    items = rows(sql, args + [per_page, offset])
    regions=rows('SELECT DISTINCT region FROM branches ORDER BY region')
    types=rows('SELECT DISTINCT branch_type FROM branches ORDER BY branch_type')
    return render_template('branches.html',branches=items,regions=regions,types=types,filters={'region':region,'type':typ,'q':q},page=page,per_page=per_page,total=total,pages=max(1,(total+per_page-1)//per_page))

@app.route('/branches/new',methods=['GET','POST'])
@app.route('/branches/<int:branch_id>/edit',methods=['GET','POST'],endpoint='branch_edit')
@roles_required('admin','regional_manager','manager')
def branch_new(branch_id=None):
    user = current_user()
    branch = None
    if branch_id is not None:
        assert_branch_access(branch_id)
        branch = dict(rows('SELECT * FROM branches WHERE branch_id=?',(branch_id,))[0])
    elif user['role']=='manager':
        abort(403)
    if request.method == 'POST':
        try:
            payload = validate_branch_payload(request.form)
            active_types = {x['value'] for x in rows("SELECT value FROM dictionaries WHERE category='branch_type' AND active=1")}
            if payload['branch_type'] not in active_types and (not branch or payload['branch_type']!=branch['branch_type']):
                raise ValidationError('Выберите тип отделения из активного справочника.')
            climate_zone = request.form.get('climate_zone', 'temperate')
            if climate_zone not in ('temperate', 'cold', 'warm'):
                raise ValidationError('Неизвестная климатическая зона.')
            if user['role'] in ('regional_manager','manager') and payload['region']!=user['region']:
                abort(403)
            values = (payload['branch_name'], payload['region'], climate_zone, payload['branch_type'],
                      payload['area_m2'], payload['floors'], payload['open_hours_per_day'], payload['monthly_visitors'],
                      *(request.form.get(field,'').strip() for field in ('responsible','address','opening_hours','notes')))
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                if branch:
                    bid = branch_id
                    c.execute('''UPDATE branches SET branch_name=?,region=?,climate_zone=?,branch_type=?,area_m2=?,floors=?,
                                 open_hours_per_day=?,monthly_visitors=?,responsible=?,address=?,opening_hours=?,notes=?
                                 WHERE branch_id=?''',(*values,bid))
                    c.execute("UPDATE users SET region=? WHERE branch_id=? AND role IN ('manager','employee')",
                              (payload['region'],bid))
                else:
                    bid = int(request.form.get('branch_id') or c.execute('SELECT COALESCE(MAX(branch_id),100000)+1 FROM branches').fetchone()[0])
                    if bid <= 0:
                        raise ValidationError('ID отделения должен быть положительным числом.')
                    c.execute('''INSERT INTO branches(branch_id,branch_name,region,climate_zone,branch_type,area_m2,floors,
                        open_hours_per_day,monthly_visitors,responsible,address,opening_hours,notes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (bid,*values))
                save_entity_custom_values(c, 'branch', bid, request.form)
            audit_event('update' if branch else 'create', 'branch', bid, {'name': payload['branch_name']})
            flash('Карточка обновлена' if branch else 'Отделение добавлено', 'success')
            return redirect(url_for('branch_detail', branch_id=bid))
        except HTTPException:
            raise
        except Exception as e:
            flash(f'Не удалось сохранить: {e}', 'error')
    custom_fields = rows("""SELECT cf.*,cv.value FROM custom_fields cf
                            LEFT JOIN custom_values cv ON cv.field_id=cf.id AND cv.entity_id=?
                            WHERE cf.entity='branch' AND cf.active=1 ORDER BY cf.id""",(str(branch_id or ''),))
    return render_template('branch_form.html',branch=branch,custom_fields=custom_fields)

@app.route('/branches/<int:branch_id>')
@login_required
def branch_detail(branch_id):
    assert_branch_access(branch_id)
    b=rows('SELECT * FROM branches WHERE branch_id=?',(branch_id,))
    if not b: abort(404)
    b=b[0]
    recent=rows('SELECT * FROM readings WHERE branch_id=? ORDER BY date DESC LIMIT 16',(branch_id,))
    works=rows('SELECT * FROM works WHERE branch_id=? ORDER BY planned_date DESC LIMIT 10',(branch_id,))
    total=scalar('SELECT COALESCE(SUM(cost_rub),0) FROM readings WHERE branch_id=?',(branch_id,))
    fields=rows("SELECT cf.*,cv.value FROM custom_fields cf LEFT JOIN custom_values cv ON cv.field_id=cf.id AND cv.entity_id=? WHERE cf.entity='branch' AND cf.active=1",(str(branch_id),))
    equipment = [dict(x) for x in rows('SELECT * FROM equipment WHERE branch_id=? ORDER BY id DESC', (branch_id,))]
    equipment_fields = rows("SELECT * FROM custom_fields WHERE entity='equipment' AND active=1 ORDER BY id")
    for item in equipment:
        item['custom_values'] = {v['field_id']: v['value'] for v in rows('SELECT field_id,value FROM custom_values WHERE entity_id=?', (str(item['id']),))}
    floorplan=rows('SELECT * FROM floorplans WHERE branch_id=?',(branch_id,))
    floorplan=floorplan[0] if floorplan else None
    reference = date.today().replace(day=1)
    last = reference - timedelta(days=1)
    window = [str(p) for p in pd.period_range(end=last, periods=3, freq='M')]
    passport_rows = rows("""SELECT resource, substr(date,1,7) month, SUM(consumption) consumption,
                            SUM(cost_rub) cost FROM readings
                            WHERE branch_id=? AND date>=? AND date<=? GROUP BY resource,month""",
                         (branch_id,window[0]+'-01',last.isoformat()))
    by_resource = {(item['resource'],item['month']): item for item in passport_rows}
    passport = [{'code': code, 'name': name, 'unit': unit,
                 'coverage': sum((code, month) in by_resource for month in window),
                 'latest': by_resource.get((code, window[-1]))}
                for code,(name,unit) in resource_catalog().items()]
    open_works = scalar("SELECT COUNT(*) FROM works WHERE branch_id=? AND status!='completed'", (branch_id,))
    return render_template('branch_detail.html',b=b,readings=recent,works=works,total=total,fields=fields,equipment=equipment,
                           equipment_fields=equipment_fields,floorplan=floorplan,passport=passport,passport_month=window[-1],
                           passport_end=last.isoformat(),open_works=open_works)

def save_entity_custom_values(connection, entity, entity_id, form):
    fields = connection.execute('SELECT * FROM custom_fields WHERE entity=? AND active=1 ORDER BY id', (entity,)).fetchall()
    values = []
    for field in fields:
        raw = form.get(f"field_{field['id']}", '')
        value = {'on': 'Да', 'Да': 'Да', 'Нет': 'Нет', '': ''}.get(raw, raw) if field['field_type'] == 'boolean' else raw
        values.append((field['id'], str(entity_id), validate_custom_value(field, value)))
    for field_id, key, value in values:
        connection.execute('''INSERT INTO custom_values(field_id,entity_id,value) VALUES(?,?,?)
                              ON CONFLICT(field_id,entity_id) DO UPDATE SET value=excluded.value''',
                           (field_id, key, value))


@app.route('/branches/<int:branch_id>/equipment',methods=['POST'])
@roles_required('admin','regional_manager','manager')
def add_equipment(branch_id):
    assert_branch_access(branch_id)
    try:
        equipment_type = request.form.get('equipment_type', '').strip()
        active_equipment = {x['value'] for x in rows("SELECT value FROM dictionaries WHERE category='equipment' AND active=1")}
        if not equipment_type or equipment_type not in active_equipment:
            raise ValidationError('Выберите оборудование из активного справочника.')
        installed_on = request.form.get('installed_on', '').strip()
        if installed_on:
            installed_on = parse_date(installed_on, 'Дата установки').isoformat()
        condition = request.form.get('condition', 'Работает')
        if condition not in ('Работает', 'Требует обслуживания', 'Неисправно'):
            raise ValidationError('Неизвестное состояние оборудования.')
        with db() as c:
            c.execute('INSERT INTO equipment(branch_id,equipment_type,equipment_name,installed_on,condition,notes) VALUES(?,?,?,?,?,?)',
              (branch_id,equipment_type,request.form.get('equipment_name','').strip(),installed_on,condition,request.form.get('notes','').strip()))
            equipment_id = c.execute('SELECT last_insert_rowid()').fetchone()[0]
            save_entity_custom_values(c, 'equipment', equipment_id, request.form)
        audit_event('create', 'equipment', equipment_id, {'branch_id': branch_id, 'equipment_type': equipment_type})
        flash('Оборудование добавлено в карточку отделения', 'success')
    except Exception as exc:
        flash(f'Не удалось добавить оборудование: {exc}', 'error')
    return redirect(url_for('branch_detail',branch_id=branch_id))

@app.route('/branches/<int:branch_id>/custom',methods=['POST'])
@roles_required('admin','regional_manager','manager')
def save_custom_values(branch_id):
    assert_branch_access(branch_id)
    try:
        with db() as c:
            save_entity_custom_values(c, 'branch', branch_id, request.form)
        audit_event('update', 'branch_custom_values', branch_id)
        flash('Дополнительные параметры сохранены', 'success')
    except Exception as exc:
        flash(f'Параметры не сохранены: {exc}', 'error')
    return redirect(url_for('branch_detail', branch_id=branch_id))

@app.route('/branches/<int:branch_id>/photo',methods=['POST'])
@roles_required('admin','regional_manager','manager')
def branch_photo(branch_id):
    assert_branch_access(branch_id)
    f=request.files.get('photo')
    if not f or not f.filename: flash('Выберите файл изображения','error'); return redirect(url_for('branch_detail',branch_id=branch_id))
    try:
        ext = validate_image_upload(f)
    except ValidationError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('branch_detail', branch_id=branch_id))
    name=f'{branch_id}_{uuid.uuid4().hex}{ext}'; f.save(UPLOAD_DIR/name)
    with db() as c: c.execute('UPDATE branches SET photo=? WHERE branch_id=?',(name,branch_id))
    audit_event('upload', 'branch_photo', branch_id)
    flash('Фото сохранено','success'); return redirect(url_for('branch_detail',branch_id=branch_id))

@app.route('/readings',methods=['GET','POST'])
@login_required
def readings_page():
    if request.method=='POST':
        if current_user()['role'] not in ('admin','regional_manager','manager','employee'): abort(403)
        try:
            bid = int(request.form['branch_id'])
            assert_branch_access(bid)
            d = parse_date(request.form.get('date'), 'Дата показания').isoformat()
            res = request.form['resource']
            cons = finite_number(request.form.get('consumption'), 'Потребление', minimum=0)
            if res not in resource_catalog():
                raise ValidationError('Выберите ресурс из справочника.')
            with db() as c:
                b = c.execute('SELECT region,monthly_visitors,area_m2 FROM branches WHERE branch_id=?', (bid,)).fetchone()
                if not b:
                    raise ValidationError('Отделение не найдено.')
                tariff = resolve_tariff(c, b['region'], res, d, request.form.get('tariff'))
                visits = request.form.get('visitors', '').strip()
                visitors = integer_number(visits or b['monthly_visitors'] or 0, 'Посетители', minimum=0, maximum=100_000_000)
                cost = reading_cost(cons,tariff)
                c.execute('''INSERT INTO readings(branch_id,date,resource,consumption,tariff,cost_rub,visitors,source,visitors_basis,area_at_reading)
                VALUES(?,?,?,?,?,?,?,'manual',?,?) ON CONFLICT(branch_id,date,resource) DO UPDATE SET consumption=excluded.consumption,
                tariff=excluded.tariff,cost_rub=excluded.cost_rub,visitors=excluded.visitors,source='manual',
                visitors_basis=excluded.visitors_basis''',
                (bid,d,res,cons,tariff,cost,visitors,'interval' if visits else 'monthly',b['area_m2']))
            audit_event('upsert', 'reading', f'{bid}:{d}:{res}', {'source': 'manual', 'cost_rub': cost})
            flash('Показание сохранено. Стоимость пересчитана по тарифу','success')
        except HTTPException: raise
        except Exception as e: flash(f'Ошибка сохранения: {e}','error')
        return redirect(url_for('readings_page'))
    filters=request.args; bid=filters.get('branch_id',''); resource=filters.get('resource',''); start=filters.get('from',''); end=filters.get('to','')
    try:
        if start: parse_date(start, 'Начало периода')
        if end: parse_date(end, 'Конец периода')
    except ValidationError:
        abort(400)
    if start and end and end < start: abort(400)
    if resource and resource not in resource_catalog(active_only=False): abort(400)
    if bid:
        try: bid = int(bid); assert_branch_access(bid)
        except ValueError: abort(400)
    sql='''SELECT r.*,b.branch_name,b.region FROM readings r JOIN branches b USING(branch_id) WHERE 1=1'''; args=[]
    if bid: sql+=' AND r.branch_id=?'; args.append(bid)
    if resource: sql+=' AND r.resource=?'; args.append(resource)
    if start: sql+=' AND r.date>=?'; args.append(start)
    if end: sql+=' AND r.date<=?'; args.append(end)
    where,wargs=branch_filter(); sql+=where; args+=list(wargs)
    count_sql = 'SELECT COUNT(*) FROM readings r JOIN branches b USING(branch_id) WHERE 1=1'
    count_args = []
    if bid: count_sql += ' AND r.branch_id=?'; count_args.append(bid)
    if resource: count_sql += ' AND r.resource=?'; count_args.append(resource)
    if start: count_sql += ' AND r.date>=?'; count_args.append(start)
    if end: count_sql += ' AND r.date<=?'; count_args.append(end)
    count_sql += where; count_args += list(wargs)
    total = scalar(count_sql, count_args)
    page, per_page, offset = pagination_args()
    sql += ' ORDER BY r.date DESC,r.branch_id LIMIT ? OFFSET ?'
    items=rows(sql,args+[per_page,offset]); bs=branch_options()
    pages = max(1, (total + per_page - 1) // per_page)
    page_params = {'branch_id': bid, 'resource': resource, 'from': start, 'to': end}
    prev_url = url_for('readings_page', page=page-1, **page_params) if page > 1 else None
    next_url = url_for('readings_page', page=page+1, **page_params) if page < pages else None
    return render_template('readings.html',items=items,branches=bs,filters=filters,page=page,per_page=per_page,total=total,pages=pages,prev_url=prev_url,next_url=next_url)

@app.route('/readings/import', methods=['POST'])
@roles_required('admin', 'regional_manager', 'manager')
def readings_import():
    f = request.files.get('file')
    if not f or not f.filename:
        flash('Выберите CSV-файл.', 'error')
        return redirect(url_for('readings_page'))
    try:
        df = pd.read_csv(f)
        required = {'branch_id', 'date', 'resource', 'consumption'}
        if not required.issubset(df.columns):
            raise ValidationError('Обязательные колонки: branch_id,date,resource,consumption.')
        if df.empty:
            raise ValidationError('CSV-файл не содержит строк.')
        if len(df) > 20_000:
            raise ValidationError('За один импорт можно загрузить не более 20 000 строк.')
        prepared = []
        errors = []
        u = current_user()
        with db() as c:
            for index, row in enumerate(df.to_dict('records'), start=2):
                try:
                    bid = integer_number(row.get('branch_id'), 'ID отделения', minimum=1)
                    d = parse_date(str(row.get('date', '')), 'Дата').isoformat()
                    resource = str(row.get('resource', '')).strip()
                    if resource not in resource_catalog():
                        raise ValidationError(f'Неизвестный ресурс: {resource}.')
                    consumption = finite_number(row.get('consumption'), 'Потребление', minimum=0)
                    branch = c.execute('SELECT region,monthly_visitors,area_m2 FROM branches WHERE branch_id=?', (bid,)).fetchone()
                    if not branch:
                        raise ValidationError(f'Отделение {bid} не найдено.')
                    if u['role'] in ('regional_manager', 'manager') and (not u['region'] or branch['region'] != u['region']):
                        raise ValidationError(f'Нет доступа к отделению {bid}.')
                    if u['role'] in ('manager', 'employee'):
                        assert_branch_access(bid)
                    explicit = row.get('tariff')
                    if pd.isna(explicit):
                        explicit = None
                    tariff = resolve_tariff(c, branch['region'], resource, d, explicit)
                    visitors_raw = row.get('visitors')
                    monthly_visits = pd.isna(visitors_raw)
                    if monthly_visits:
                        visitors_raw = branch['monthly_visitors']
                    visitors = integer_number(visitors_raw, 'Посетители', minimum=0, maximum=100_000_000)
                    prepared.append((bid, d, resource, consumption, tariff, reading_cost(consumption,tariff),
                                     visitors, 'monthly' if monthly_visits else 'interval',branch['area_m2']))
                except Exception as exc:
                    errors.append(f'Строка {index}: {exc}')
        if errors:
            preview = '; '.join(errors[:5])
            extra = f' Ещё ошибок: {len(errors)-5}.' if len(errors) > 5 else ''
            raise ValidationError(f'Импорт отменён: проверка не пройдена. {preview}.{extra}')
        with db() as c:
            c.executemany('''INSERT INTO readings(branch_id,date,resource,consumption,tariff,cost_rub,visitors,source,visitors_basis,area_at_reading)
                VALUES(?,?,?,?,?,?,?,'csv_import',?,?)
                ON CONFLICT(branch_id,date,resource) DO UPDATE SET consumption=excluded.consumption,
                tariff=excluded.tariff,cost_rub=excluded.cost_rub,visitors=excluded.visitors,source='csv_import',
                visitors_basis=excluded.visitors_basis''', prepared)
        audit_event('import', 'readings', None, {'count': len(prepared), 'source': 'csv_import'})
        flash(f'Успешно импортировано или обновлено записей: {len(prepared)}.', 'success')
    except Exception as exc:
        flash(f'Импорт не выполнен: {exc}', 'error')
    return redirect(url_for('readings_page'))

@app.route('/works',methods=['GET','POST'])
@login_required
def works_page():
    mark_overdue()
    role=current_user()['role']
    if request.method=='POST':
        if role not in ('admin','regional_manager','manager','employee','maintenance'): abort(403)
        try:
            bid=int(request.form['branch_id']); assert_branch_access(bid); typ=request.form['work_type']; d=request.form['planned_date']; status=request.form.get('status','planned')
            if status not in ('planned', 'completed'):
                raise ValidationError('Недопустимый статус работы.')
            if status == 'completed' and role == 'employee':
                abort(403)
            active_work_types = {x['value'] for x in rows("SELECT value FROM dictionaries WHERE category='work_type' AND active=1")}
            if not typ or typ not in active_work_types or len(typ) > 120:
                raise ValidationError('Выберите вид работы из активного справочника.')
            resource = request.form.get('resource') or None
            if resource and resource not in resource_catalog():
                raise ValidationError('Выберите ресурс из активного справочника.')
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                if resource and status != 'completed' and (bid, resource) in active_conflicts(c, None):
                    raise ValidationError('По этому отделению и ресурсу уже запланирована работа.')
                c.execute('''INSERT INTO works(branch_id,work_type,planned_date,status,estimated_cost_rub,responsible,description,completed_date,resource)
                VALUES(?,?,?,?,?,?,?,?,?)''',(bid,typ,parse_date(d, 'Дата работы').isoformat(),status,finite_number(request.form.get('estimated_cost_rub') or 0, 'Стоимость работы', minimum=0),request.form.get('responsible','').strip(),
                request.form.get('description','').strip(),date.today().isoformat() if status=='completed' else None,resource))
                work_id = c.execute('SELECT last_insert_rowid()').fetchone()[0]
                save_entity_custom_values(c, 'work', work_id, request.form)
            audit_event('create', 'work', work_id, {'branch_id': bid, 'work_type': typ})
            flash('Работа добавлена в журнал','success')
        except HTTPException: raise
        except Exception as e: flash(f'Ошибка: {e}','error')
        return redirect(url_for('works_page'))
    status=request.args.get('status',''); sql='SELECT w.*,b.branch_name,b.region FROM works w JOIN branches b USING(branch_id) WHERE 1=1'; args=[]
    if status not in ('', 'planned', 'in_progress', 'completed', 'overdue'):
        abort(400)
    status_filter = ''
    if status == 'overdue':
        status_filter = " AND w.status!='completed' AND w.planned_date<?"
        args.append(date.today().isoformat())
    elif status:
        status_filter = ' AND w.status=?'
        args.append(status)
    sql += status_filter
    where,wargs,network=network_filters()
    branch_id = request.args.get('branch_id',type=int)
    if request.args.get('branch_id') and branch_id is None:
        abort(400)
    if branch_id is not None:
        assert_branch_access(branch_id)
        where += ' AND w.branch_id=?'
        wargs += (branch_id,)
    focused_work = request.args.get('work_id', type=int)
    work_date = None
    if 'work_id' in request.args and focused_work is None:
        abort(400)
    if focused_work is not None:
        match = rows('''SELECT w.planned_date,i.id intervention_id FROM works w JOIN branches b USING(branch_id)
                     LEFT JOIN interventions i ON i.work_id=w.work_id WHERE w.work_id=?'''+where,
                     (focused_work,*wargs))
        if not match:
            abort(404)
        work_date = match[0]['planned_date']
        where += ' AND w.work_id=?'
        wargs += (focused_work,)
    day_filter = request.args.get('day','')
    if day_filter:
        try:
            parse_date(day_filter)
        except ValidationError:
            abort(400)
    month_text=day_filter[:7] or request.args.get('month') or (work_date[:7] if work_date else date.today().strftime('%Y-%m'))
    try: month_date=datetime.strptime(month_text,'%Y-%m').date()
    except ValueError: month_date=date.today().replace(day=1); month_text=month_date.strftime('%Y-%m')
    month_start, month_end = month_bounds(month_text)
    month_filter = request.args.get('show_month')=='1'
    conditions = where
    if day_filter:
        conditions += ' AND w.planned_date=?'
        args += [*wargs,day_filter]
    elif month_filter:
        conditions += ' AND w.planned_date BETWEEN ? AND ?'
        args += [*wargs,month_start,month_end]
    else:
        args += list(wargs)
    count_sql = 'SELECT COUNT(*) FROM works w JOIN branches b USING(branch_id) WHERE 1=1'
    count_sql += status_filter
    total = scalar(count_sql+conditions,args)
    page, per_page, offset = pagination_args()
    sql += conditions + ' ORDER BY planned_date DESC,w.work_id DESC LIMIT ? OFFSET ?'
    prev_month = (month_date-timedelta(days=1)).strftime('%Y-%m') if month_date.year>1 or month_date.month>1 else month_text
    next_month = (date.fromisoformat(month_end)+timedelta(days=1)).strftime('%Y-%m') if month_end!='9999-12-31' else month_text
    cal_rows=rows('''SELECT w.*,b.branch_name FROM works w JOIN branches b USING(branch_id)
      WHERE w.planned_date BETWEEN ? AND ?'''+where,(month_start,month_end,*wargs))
    by_day={}
    for item in cal_rows: by_day.setdefault(item['planned_date'],[]).append(item)
    weeks=[]
    for week in calendar.Calendar(firstweekday=0).monthdatescalendar(month_date.year,month_date.month):
        weeks.append([{'date':d.isoformat(),'day':d.day,'in_month':d.month==month_date.month,'tasks':by_day.get(d.isoformat(),[])} for d in week])
    month_label=f"{['январь','февраль','март','апрель','май','июнь','июль','август','сентябрь','октябрь','ноябрь','декабрь'][month_date.month-1]} {month_date.year}"
    work_items = [dict(x) for x in rows(sql,args+[per_page,offset])]
    work_fields = rows("SELECT * FROM custom_fields WHERE entity='work' AND active=1 ORDER BY id")
    work_ids = {str(item['work_id']): item for item in work_items}
    for item in work_items:
        item['custom_values'] = {}
    if work_ids and work_fields:
        for value in rows('''SELECT cv.entity_id, cv.field_id, cv.value FROM custom_values cv
                           JOIN custom_fields cf ON cf.id=cv.field_id WHERE cf.entity='work'
                           AND cv.entity_id IN ('''+','.join('?' for _ in work_ids)+')', tuple(work_ids)):
            work_ids[value['entity_id']]['custom_values'][value['field_id']] = value['value']
    pages = max(1, (total + per_page - 1) // per_page)
    selection = dict(status=status,month=month_text,branch_id=branch_id,work_id=focused_work,**network,
                     day=day_filter or None,show_month='1' if month_filter else None)
    prev_url = url_for('works_page',page=page-1,per_page=per_page,**selection) if page>1 else None
    next_url = url_for('works_page',page=page+1,per_page=per_page,**selection) if page<pages else None
    return render_template('works.html',works=work_items,branches=branch_options(),status=status,work_fields=work_fields,total=total,page=page,pages=pages,prev_url=prev_url,next_url=next_url,focused_work=focused_work,
      calendar_weeks=weeks,month_label=month_label,month_text=month_text,prev_month=prev_month,next_month=next_month,
      branch_id=branch_id,day_filter=day_filter,month_filter=month_filter,network=network,
      intervention_id=match[0]['intervention_id'] if focused_work is not None else None)

@app.route('/works/<int:work_id>/status',methods=['POST'])
@roles_required('admin','regional_manager','manager','maintenance')
def work_status(work_id):
    work=rows('''SELECT w.branch_id,i.signal_period,COALESCE(w.resource,i.resource,p.resource) resource
                 FROM works w LEFT JOIN interventions i USING(work_id) LEFT JOIN decision_plan_items p USING(work_id)
                 WHERE w.work_id=?''',(work_id,))
    if not work: abort(404)
    assert_branch_access(work[0]['branch_id'])
    status=request.form.get('status')
    if status not in ('planned','in_progress','completed','overdue'): abort(400)
    completed_date = None
    if status == 'completed':
        try:
            completed_date = parse_date(request.form.get('completed_date') or date.today().isoformat(), 'Дата завершения').isoformat()
        except ValidationError:
            abort(400)
        if completed_date > date.today().isoformat():
            abort(400, description='Дата завершения не может быть в будущем.')
        signal_period = work[0]['signal_period']
        if signal_period and completed_date[:7] <= signal_period:
            abort(400, description='Дата завершения должна быть позже месяца исходного сигнала.')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        if status != 'completed' and work[0]['resource'] and (work[0]['branch_id'], work[0]['resource']) in active_conflicts(c, None, work_id):
            abort(400, description='По ресурсу уже есть связанная незавершённая работа.')
        previous = c.execute('SELECT status,completed_date FROM works WHERE work_id=?', (work_id,)).fetchone()
        c.execute('UPDATE works SET status=?,completed_date=? WHERE work_id=?',(status,completed_date,work_id))
        if previous and (previous['status'] != status or previous['completed_date'] != completed_date):
            c.execute("UPDATE interventions SET status='planned',post_start=NULL,post_end=NULL,post_avg_consumption=NULL,post_avg_cost=NULL,post_avg_visitors=NULL,post_avg_tariff=NULL,post_intensity=NULL,estimated_monthly_saving_rub=NULL,saving_pct=NULL,measurement_note=NULL WHERE work_id=?", (work_id,))
    audit_event('update_status', 'work', work_id, {'status': status, 'completed_date': completed_date})
    flash('Статус работы обновлён','success')
    if request.form.get('focused_work') == str(work_id):
        return redirect(url_for('works_page',work_id=work_id,_anchor='work-journal'))
    return redirect(url_for('works_page'))

@app.route('/tariffs',methods=['GET','POST'])
@roles_required('admin','regional_manager')
def tariffs_page():
    if request.method=='POST':
        try:
            region=request.form['region'].strip(); resource=request.form['resource']; tariff=finite_number(request.form['tariff'].strip().replace(',', '.'), 'Тариф', minimum=0); valid=parse_date(request.form.get('valid_from') or date.today().isoformat(), 'Дата начала действия').isoformat()
            u=current_user()
            if u['role'] == 'regional_manager' and (not u['region'] or region != u['region']): abort(403)
            if not region or not rows('SELECT 1 FROM branches WHERE region=? LIMIT 1', (region,)):
                raise ValidationError('Выберите регион, в котором есть отделения.')
            if resource not in resource_catalog():
                raise ValidationError('Выберите активный ресурс из справочника.')
            with db() as c:
                c.execute('INSERT INTO tariffs(region,resource,tariff,valid_from) VALUES(?,?,?,?) ON CONFLICT(region,resource,valid_from) DO UPDATE SET tariff=excluded.tariff',
                          (region,resource,tariff,valid))
            audit_event('upsert', 'tariff', f'{region}:{resource}:{valid}', {'tariff': tariff})
            flash('Тариф сохранён. Новые показания будут использовать последний действующий тариф.','success')
        except HTTPException: raise
        except Exception as e: flash(f'Не удалось сохранить тариф: {e}','error')
        return redirect(url_for('tariffs_page', region=request.form.get('region'), resource=request.form.get('resource')))
    u=current_user()
    regions=rows('SELECT DISTINCT region FROM branches ORDER BY region')
    tariffs=rows('SELECT * FROM tariffs ORDER BY region,resource,valid_from DESC')
    if u['role'] == 'regional_manager':
        if not u['region']: abort(403)
        regions=[r for r in regions if r['region']==u['region']]
        tariffs=[t for t in tariffs if t['region']==u['region']]
    selected_region = request.args.get('region', '')
    selected_resource = request.args.get('resource', '')
    editing_id = request.args.get('edit', type=int)
    history_id = request.args.get('history', type=int)
    editing = next((t for t in tariffs if t['id'] == editing_id), None)
    history = next((t for t in tariffs if t['id'] == history_id), None)
    if (editing_id and not editing) or (history_id and not history):
        abort(404)
    active = {}
    today = date.today().isoformat()
    filtered = [t for t in tariffs if (not selected_region or t['region'] == selected_region)
                and (not selected_resource or t['resource'] == selected_resource)]
    for row in filtered:
        if row['valid_from'] <= today:
            active.setdefault((row['region'], row['resource']), row)
    selected_history = [t for t in tariffs if history and (t['region'], t['resource']) == (history['region'], history['resource'])]
    selected_history = [dict(t) for t in selected_history]
    for index, row in enumerate(selected_history):
        previous = selected_history[index + 1]['tariff'] if index + 1 < len(selected_history) else None
        row['difference'] = Decimal(str(row['tariff'])) - Decimal(str(previous)) if previous is not None else None
    upcoming = [t for t in filtered if t['valid_from'] > today]
    return render_template('tariffs.html', tariffs=active.values(), regions=regions, editing=editing,
                           history=selected_history, upcoming=upcoming, selected_region=selected_region,
                           selected_resource=selected_resource)

@app.route('/analytics')
@login_required
def analytics():
    ranking = 'low' if request.args.get('rank') == 'low' else 'high'
    grouping = request.args.get('grouping', 'month')
    if grouping not in ('month', 'quarter', 'year'):
        grouping = 'month'
    start = request.args.get('from', '').strip()
    end = request.args.get('to', '').strip()
    compare_start = request.args.get('compare_from', '').strip()
    compare_end = request.args.get('compare_to', '').strip()
    resource = request.args.get('resource')
    raw_branch_ids = request.args.getlist('branch_ids')
    selected_branch_ids = []
    error = None
    active_resources = resource_catalog()
    available_resources = resource_catalog(active_only=False)
    if not available_resources:
        resource = None
        error = 'В справочнике нет ресурсов. Добавьте ресурс.'
    elif not resource:
        resource = 'electricity' if 'electricity' in active_resources else next(iter(active_resources or available_resources))
    elif resource not in available_resources:
        resource = next(iter(active_resources or available_resources))
        error = 'Выбранный ресурс отсутствует. Показан ресурс из справочника.'
    try:
        if start: parse_date(start, 'Начало основного периода')
        if end: parse_date(end, 'Конец основного периода')
        if start and end and end < start: raise ValidationError('Конец основного периода раньше его начала.')
        if compare_start: parse_date(compare_start, 'Начало периода сравнения')
        if compare_end: parse_date(compare_end, 'Конец периода сравнения')
        if compare_start and compare_end and compare_end < compare_start: raise ValidationError('Конец периода сравнения раньше его начала.')
        if len(raw_branch_ids) > 5: raise ValidationError('Для сравнения выберите не более пяти отделений.')
        for raw_id in raw_branch_ids:
            branch_id = int(raw_id)
            assert_branch_access(branch_id)
            if branch_id not in selected_branch_ids: selected_branch_ids.append(branch_id)
    except (ValidationError, ValueError) as exc:
        error = str(exc) if isinstance(exc, ValidationError) else 'Некорректный ID отделения в фильтре.'
        start = end = compare_start = compare_end = ''
        selected_branch_ids = []
    where, wargs, network = network_filters()

    def load_period(period_start, period_end, branch_ids=None):
        sql = f"""SELECT r.branch_id,b.branch_name,b.region,substr(r.date,1,7) date,
                 SUM(r.consumption) consumption,SUM(r.cost_rub) cost_rub,{MONTHLY_VISITORS_SQL} visitors,
                 SUM(r.consumption)/NULLIF(AVG(COALESCE(r.area_at_reading,b.area_m2)),0) per_m2
                 FROM readings r JOIN branches b USING(branch_id) WHERE r.resource=?"""
        args = [resource]
        if period_start: sql += ' AND r.date>=?'; args.append(period_start)
        if period_end: sql += ' AND r.date<=?'; args.append(period_end)
        if branch_ids:
            sql += ' AND r.branch_id IN (' + ','.join('?' for _ in branch_ids) + ')'
            args += list(branch_ids)
        sql += where + ' GROUP BY r.branch_id,substr(r.date,1,7)'; args += list(wargs)
        return pd.DataFrame([dict(x) for x in rows(sql, args)])

    data = load_period(start, end, selected_branch_ids or None)
    if data.empty:
        stats = {}; chart = []; leaders = []
    else:
        stats = {'consumption': float(data.consumption.sum()), 'cost': float(data.cost_rub.sum()),
                 'per_m2': float(data.per_m2.mean()),
                 'per_visitor': (float(data.loc[data.visitors > 0, 'consumption'].sum()) / float(data.loc[data.visitors > 0, 'visitors'].sum())) if float(data.loc[data.visitors > 0, 'visitors'].sum()) > 0 else None}
        by = data.assign(date=data.date.astype(str).str[:7]).groupby('date', as_index=False).agg(consumption=('consumption','sum'), cost=('cost_rub','sum')).sort_values('date')
        chart = by.to_dict('records')
        leaders = (data.groupby(['branch_id','branch_name','region'], as_index=False)
                   .agg(per_m2=('per_m2','mean'), cost=('cost_rub','sum')).dropna(subset=['per_m2'])
                   .sort_values(['per_m2', 'branch_id'], ascending=[ranking == 'low', True]).head(12).to_dict('records'))
    branch_comparison = []
    if selected_branch_ids and not data.empty:
        data = data.assign(covered_consumption=data.consumption.where(data.visitors>0),
                           covered_visitors=data.visitors.where(data.visitors>0))
        grouped = data.groupby(['branch_id','branch_name','region'], as_index=False).agg(
            total_consumption=('consumption','sum'), total_cost=('cost_rub','sum'), per_m2=('per_m2','mean'),
            covered_consumption=('covered_consumption','sum'), covered_visitors=('covered_visitors','sum'),
            months=('date', lambda values: values.astype(str).str[:7].nunique()))
        for item in grouped.to_dict('records'):
            item['avg_monthly_consumption'] = item['total_consumption'] / max(1, item['months'])
            item['avg_monthly_cost'] = item['total_cost'] / max(1, item['months'])
            item['per_visitor'] = (item['covered_consumption'] / item['covered_visitors']
                                   if item['covered_visitors'] else None)
            branch_comparison.append(item)
    comparison = None
    if compare_start and compare_end:
        compare = load_period(compare_start, compare_end, selected_branch_ids or None)
        def full_month_count(first, last):
            if not first or not last:
                return 0
            first, last = date.fromisoformat(first), date.fromisoformat(last)
            if first.day != 1 or last.day != calendar.monthrange(last.year, last.month)[1]:
                return 0
            return (last.year - first.year) * 12 + last.month - first.month + 1

        months_a = full_month_count(start, end)
        months_b = full_month_count(compare_start, compare_end)
        if not months_a or not months_b:
            error = error or 'Для сравнения задайте две пары дат от первого до последнего дня месяца.'
        elif not compare.empty and not data.empty:
            complete_a = data.groupby('branch_id').date.nunique()
            complete_b = compare.groupby('branch_id').date.nunique()
            comparable = set(complete_a[complete_a == months_a].index) & set(complete_b[complete_b == months_b].index)
            a = data[data.branch_id.isin(comparable)]
            b = compare[compare.branch_id.isin(comparable)]
            a_consumption = float(a.consumption.sum()) / months_a
            b_consumption = float(b.consumption.sum()) / months_b
            a_cost = float(a.cost_rub.sum()) / months_a
            b_cost = float(b.cost_rub.sum()) / months_b
            def change(a, b): return ((a-b)/b*100) if b else None
            comparison = {'current_monthly_consumption': a_consumption, 'compare_monthly_consumption': b_consumption,
                          'current_monthly_cost': a_cost, 'compare_monthly_cost': b_cost,
                          'consumption_change_pct': change(a_consumption, b_consumption),
                          'cost_change_pct': change(a_cost, b_cost),
                          'current_months': months_a, 'compare_months': months_b,
                          'branches': len(comparable), 'excluded': len((set(complete_a.index) | set(complete_b.index) | set(selected_branch_ids)) - comparable)}
            if not comparable:
                comparison = None
                error = error or 'Нет отделений с показаниями за каждый месяц обоих периодов.'
        else:
            error = error or 'Для сравнения в обоих периодах должны быть показания выбранного ресурса.'
    represented = {}
    for point in chart:
        year, month = point['date'].split('-')
        label = (year if grouping == 'year' else f'{year} · {1 + (int(month)-1)//3} кв.'
                 if grouping == 'quarter' else point['date'])
        row = represented.setdefault(label, dict(label=label, consumption=0, cost=0, months=0))
        row['consumption'] += point['consumption']
        row['cost'] += point['cost']
        row['months'] += 1
    trend = list(represented.values())
    trend_max = max((x['consumption'] for x in trend), default=0)
    regions, types = network_options()
    options = rows('SELECT b.branch_id,b.branch_name FROM branches b WHERE 1=1'+where+' ORDER BY b.branch_name',wargs)
    rank_urls = {rank: url_for('analytics', _anchor='branch-rank', **dict(request.args.to_dict(flat=False), rank=rank))
                 for rank in ('high', 'low')}
    return render_template('analytics.html', stats=stats, leaders=leaders, resource=resource, grouping=grouping,
                           trend=trend, trend_max=trend_max, trend_months={'month': 1, 'quarter': 3, 'year': 12}[grouping],
                           ranking=ranking, rank_urls=rank_urls,
                           filters={'from':start,'to':end,'compare_from':compare_start,'compare_to':compare_end},
                           comparison=comparison, analytics_error=error,
                           branches=options, network=network, regions=regions, types=types,
                           selected_branch_ids=selected_branch_ids, branch_comparison=branch_comparison)

@app.route('/insights')
@login_required
def insights():
    branch_id = request.args.get('branch_id', type=int)
    if branch_id is not None:
        assert_branch_access(branch_id)
    scored,recs,forecast,ml_status=get_ml_outputs()
    where,args,filters = network_filters()
    if branch_id is not None:
        where += ' AND b.branch_id=?'
        args += (branch_id,)
    branch_names = {r['branch_id']:r['branch_name'] for r in rows(
        'SELECT b.branch_id,b.branch_name FROM branches b WHERE 1=1'+where,args)}
    resource = request.args.get('resource','')
    period = request.args.get('month', '').strip()
    if period:
        month_bounds(period)
    priority = request.args.get('priority', '')
    if priority not in ('', 'high', 'medium', 'low'):
        abort(400, description='Неизвестный приоритет проверки.')
    if resource and resource not in resource_catalog(active_only=False):
        abort(400)
    def matches(item):
        return item['branch_id'] in branch_names and (not resource or item['resource']==resource)

    detected = sorted((x for x in scored if x['is_anomaly'] and matches(x)
                       and (not period or (x.get('period') or str(x['date'])[:7]) == period)),
                      key=lambda x:x['anomaly_score'],reverse=True)
    linked = {(r['branch_id'],r['resource'],r['signal_period']):r['id'] for r in rows(
        'SELECT i.id,i.branch_id,i.resource,i.signal_period FROM interventions i JOIN branches b USING(branch_id)'
        ' WHERE i.signal_period IS NOT NULL'+where,args)}
    recommendations = []
    for x in recs:
        if not matches(x) or (period and x['period'] != period):
            continue
        level = x.get('review_level', 'low')
        if not priority or level == priority:
            key = (x['branch_id'], x['resource'], x['period'])
            recommendations.append(dict(x, intervention_id=linked.get(key), level=level))
    levels = {'high': 0, 'medium': 1, 'low': 2}
    recommendations.sort(key=lambda x: (bool(x['intervention_id']), levels[x['level']], -x['estimated_monthly_saving_rub']))
    count = len(recommendations)
    page = min(max(1,request.args.get('page',1,type=int)),max(1,(count+8)//9))
    regions,types = network_options()
    return render_template('insights.html',detected=detected[:50], detected_count=len(detected),
                           recommendations=recommendations[(page-1)*9:page*9],
                           forecast=[x for x in forecast if matches(x)][:50], ml_status=ml_status,
                           branch_title=branch_names.get(branch_id), branch_names=branch_names,
                           regions=regions,types=types,filters=filters,resource=resource, branch_id=branch_id,
                           recommendation_count=count, page=page, pages=max(1,(count+8)//9), period=period, priority=priority,
                           open_count=sum(not x['intervention_id'] for x in recommendations))

@app.route('/directories', methods=['GET', 'POST'])
@roles_required('admin', 'regional_manager')
def directories():
    if current_user()['role'] == 'regional_manager' and not current_user()['region']:
        abort(403)
    if request.method == 'POST':
        try:
            category = request.form.get('category', '').strip()
            value = request.form.get('value', '').strip()
            display_name = request.form.get('display_name', '').strip() or None
            unit = request.form.get('unit', '').strip() or None
            if category not in {'resource', 'work_type', 'branch_type', 'equipment', 'custom'}:
                raise ValidationError('Неизвестная категория справочника.')
            if not value or len(value) > 80:
                raise ValidationError('Название или код элемента обязательно (до 80 символов).')
            if category == 'resource' and (not display_name or not unit):
                raise ValidationError('Для нового ресурса обязательно укажите отображаемое название и единицу измерения.')
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                if category=='resource':
                    ensure_resource_unit(c,value,unit)
                c.execute('''INSERT INTO dictionaries(category,value,display_name,unit) VALUES(?,?,?,?)
                             ON CONFLICT(category,value) DO UPDATE SET display_name=excluded.display_name,unit=excluded.unit''',
                          (category, value, display_name, unit))
            audit_event('upsert', 'dictionary', f'{category}:{value}', {'display_name': display_name, 'unit': unit})
            flash('Элемент справочника сохранён.', 'success')
        except Exception as exc:
            flash(f'Не удалось сохранить элемент: {exc}', 'error')
        return redirect(url_for('directories'))
    sections = {'branch_type': 'Типы отделений', 'resource': 'Ресурсы', 'equipment': 'Оборудование',
                'work_type': 'Виды работ', 'fields': 'Дополнительные поля', 'custom': 'Другие значения'}
    section = request.args.get('tab', 'resource')
    if section not in sections:
        abort(400)
    items = rows('SELECT * FROM dictionaries WHERE category=? ORDER BY value', (section,))
    fields = rows('SELECT * FROM custom_fields ORDER BY entity,id') if section == 'fields' else []
    return render_template('directories.html', items=items, fields=fields, sections=sections, section=section)


def ensure_resource_unit(connection, code, new_unit):
    existing = connection.execute("SELECT unit FROM dictionaries WHERE category='resource' AND value=?",(code,)).fetchone()
    if not existing:
        return
    current = existing['unit'] or RESOURCES.get(code,(code,'ед.'))[1]
    if current == new_unit:
        return
    references = connection.execute("""SELECT EXISTS(SELECT 1 FROM readings WHERE resource=?)
             OR EXISTS(SELECT 1 FROM tariffs WHERE resource=?)
             OR EXISTS(SELECT 1 FROM meter_photos WHERE resource=?)
             OR EXISTS(SELECT 1 FROM scenarios WHERE resource=?)
             OR EXISTS(SELECT 1 FROM interventions WHERE resource=?)""",(code,)*5).fetchone()[0]
    if references:
        raise ValidationError('Ресурс уже используется. Для другой единицы добавьте ресурс с новым кодом.')

@app.route('/directories/fields',methods=['POST'])
@roles_required('admin')
def add_custom_field():
    try:
        entity = request.form.get('entity')
        if entity not in ('branch', 'equipment', 'work') or request.form.get('field_type') not in ('text','number','date','boolean'):
            raise ValidationError('Выберите отделение, оборудование или работу и допустимый тип поля.')
        name = request.form.get('name', '').strip()
        if not name or len(name) > 100:
            raise ValidationError('Название поля обязательно (до 100 символов).')
        with db() as c: c.execute('INSERT INTO custom_fields(entity,name,field_type,required) VALUES(?,?,?,?)',
            (entity,name,request.form['field_type'],int('required' in request.form)))
        audit_event('create', 'custom_field', name, {'entity': entity, 'type': request.form['field_type']})
        flash('Дополнительное поле создано','success')
    except Exception as e: flash(f'Не удалось создать поле: {e}','error')
    return redirect(url_for('directories', tab='fields'))


@app.route('/directories/fields/<int:field_id>/update',methods=['POST'])
@roles_required('admin')
def update_custom_field(field_id):
    name = request.form.get('name','').strip()
    if not name or len(name)>100:
        flash('Укажите название поля длиной до 100 символов.', 'error')
        return redirect(url_for('directories', tab='fields'))
    active = int('active' in request.form)
    try:
        with db() as c:
            changed = c.execute('UPDATE custom_fields SET name=?,active=? WHERE id=?',(name,active,field_id))
            if not changed.rowcount:
                abort(404)
        audit_event('update','custom_field',field_id,{'name':name,'active':bool(active)})
        flash('Настройка поля сохранена. Значения остаются в карточках при повторном включении.', 'success')
    except sqlite3.IntegrityError:
        flash('Поле с таким названием уже есть у этой сущности.', 'error')
    return redirect(url_for('directories', tab='fields'))

@app.route('/directories/toggle/<int:item_id>',methods=['POST'])
@roles_required('admin')
def toggle_dictionary(item_id):
    with db() as c: c.execute('UPDATE dictionaries SET active=1-active WHERE id=?',(item_id,))
    audit_event('toggle_active', 'dictionary', item_id)
    return redirect(url_for('directories'))


@app.route('/directories/<int:item_id>/update', methods=['POST'])
@roles_required('admin')
def update_dictionary(item_id):
    try:
        item = rows('SELECT category,value FROM dictionaries WHERE id=?', (item_id,))
        if not item:
            abort(404)
        category = item[0]['category']
        display_name = request.form.get('display_name', '').strip() or None
        unit = request.form.get('unit', '').strip() or None
        if category == 'resource' and (not display_name or not unit):
            raise ValidationError('Для ресурса нужны название и единица измерения.')
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            if category=='resource':
                ensure_resource_unit(c,item[0]['value'],unit)
            c.execute('UPDATE dictionaries SET display_name=?,unit=? WHERE id=?', (display_name, unit, item_id))
        audit_event('update', 'dictionary', item_id)
        flash('Параметры справочника обновлены.', 'success')
    except Exception as exc:
        flash(f'Не удалось обновить справочник: {exc}', 'error')
    return redirect(url_for('directories'))


@app.route('/users', methods=['GET', 'POST'])
@roles_required('admin')
def users_page():
    if request.method == 'POST':
        try:
            username = request.form.get('username', '').strip()
            password = request.form.get('password', '')
            if not username or len(username) < 3 or len(username) > 64:
                raise ValidationError('Логин должен содержать от 3 до 64 символов.')
            if len(password) < 10:
                raise ValidationError('Пароль должен содержать не менее 10 символов.')
            with db() as c:
                role, region, branch_id = user_assignment(c, request.form)
                c.execute('''INSERT INTO users(username,password_hash,role,region,branch_id,is_active,created_at)
                             VALUES(?,?,?,?,?,1,?)''',
                          (username, generate_password_hash(password), role, region, branch_id, datetime.now().isoformat(timespec='seconds')))
            audit_event('create', 'user', username, {'role': role, 'region': region, 'branch_id': branch_id})
            flash('Пользователь создан.', 'success')
        except Exception as exc:
            flash(f'Не удалось создать пользователя: {exc}', 'error')
        return redirect(url_for('users_page'))
    return render_users()


def user_assignment(connection, form):
    role = form.get('role', '')
    if role not in ROLES:
        raise ValidationError('Неизвестная роль пользователя.')
    if role in ('manager', 'employee'):
        branch_id = integer_number(form.get('branch_id'), 'Отделение', minimum=1, maximum=2**53-1)
        branch = connection.execute('SELECT region FROM branches WHERE branch_id=?', (branch_id,)).fetchone()
        if not branch:
            raise ValidationError('Выбранное отделение не найдено.')
        return role, branch['region'], branch_id
    if role == 'regional_manager':
        region = form.get('region', '').strip()
        if not region or not connection.execute('SELECT 1 FROM branches WHERE region=? LIMIT 1', (region,)).fetchone():
            raise ValidationError('Выберите регион из реестра.')
        return role, region, None
    return role, None, None


@app.post('/users/<int:user_id>/access')
@roles_required('admin')
def update_user_access(user_id):
    if user_id == current_user()['id']:
        abort(403)
    try:
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            old = c.execute('SELECT role,region,branch_id FROM users WHERE id=?', (user_id,)).fetchone()
            if not old:
                abort(404)
            assignment = user_assignment(c, request.form)
            if tuple(old) != assignment:
                c.execute('UPDATE users SET role=?,region=?,branch_id=? WHERE id=?', (*assignment, user_id))
                c.execute('UPDATE api_tokens SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL', (int(time.time()), user_id))
        if tuple(old) != assignment:
            audit_event('update_access', 'user', user_id, dict(zip(('role','region','branch_id'), assignment)))
            flash('Область доступа обновлена. Прежние токены отозваны.', 'success')
    except ValidationError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('users_page', edit=user_id, _anchor='account-form'))
    return redirect(url_for('users_page'))


def render_users(issued_token=None):
    users = rows('''SELECT u.*,b.branch_name FROM users u LEFT JOIN branches b ON b.branch_id=u.branch_id
                    ORDER BY u.id''')
    audit = rows('''SELECT a.*,u.username FROM audit_log a LEFT JOIN users u ON u.id=a.user_id
                    ORDER BY a.id DESC LIMIT 50''')
    regions = rows('SELECT DISTINCT region FROM branches ORDER BY region')
    branches = rows('SELECT branch_id,branch_name,region FROM branches ORDER BY region,branch_name')
    tokens = [dict(row) for row in rows('''SELECT t.id,t.label,t.expires_at,u.username FROM api_tokens t
                  JOIN users u ON u.id=t.user_id
                  WHERE t.revoked_at IS NULL AND t.expires_at>? AND u.is_active=1 ORDER BY t.id DESC''',(int(time.time()),))]
    for token in tokens:
        token['expiry'] = datetime.fromtimestamp(token['expires_at'],tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    q = request.args.get('q', '').strip().casefold()
    role = request.args.get('role', '')
    edit_id = request.args.get('edit', type=int)
    editing = next((u for u in users if u['id'] == edit_id and u['id'] != current_user()['id']), None) if edit_id else None
    account_rows = [u for u in users if (not role or u['role'] == role)
                    and (not q or q in ' '.join((u['username'], u['region'] or '', u['branch_name'] or '')).casefold())]
    return render_template('users.html', users=account_rows, active_users=[u for u in users if u['is_active']],
                           regions=regions, branches=branches, audit=audit, editing=editing, q=q, selected_role=role,
                           tokens=tokens, issued_token=issued_token)


@app.route('/users/api-tokens', methods=['POST'])
@roles_required('admin')
def create_api_token():
    try:
        user_id = integer_number(request.form.get('user_id'),'Учётная запись',minimum=1,maximum=2**53-1)
        days = integer_number(request.form.get('days'),'Срок в днях',minimum=1,maximum=90)
        label = request.form.get('label','').strip()
        if not label or len(label)>80:
            raise ValidationError('Введите название интеграции длиной до 80 символов.')
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            owner = c.execute('SELECT id FROM users WHERE id=? AND is_active=1',(user_id,)).fetchone()
            if not owner:
                raise ValidationError('Выберите активную учётную запись.')
            token_id = c.execute('INSERT INTO api_tokens(user_id,label,digest,expires_at,created_at) VALUES(?,?,?,?,?)',
                                 (user_id,label,sha256(token.encode('ascii')).hexdigest(),now+days*86400,now)).lastrowid
        audit_event('create','api_token',token_id,{'user_id':user_id,'days':days})
        return render_users(issued_token=token), 201, {'Cache-Control':'private, no-store'}
    except ValidationError as exc:
        flash(str(exc),'error')
        return redirect(url_for('users_page',_anchor='api-tokens'))


@app.route('/users/api-tokens/<int:token_id>/revoke',methods=['POST'])
@roles_required('admin')
def revoke_api_token(token_id):
    with db() as c:
        affected = c.execute('UPDATE api_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL',
                             (int(time.time()),token_id)).rowcount
    if affected:
        audit_event('revoke','api_token',token_id)
        flash('Токен отозван. Интеграция больше не может его использовать.','success')
    return redirect(url_for('users_page',_anchor='api-tokens'))


@app.route('/users/<int:user_id>/reset-password', methods=['POST'])
@roles_required('admin')
def reset_user_password(user_id):
    password = request.form.get('password', '')
    if len(password) < 10:
        flash('Новый пароль должен содержать не менее 10 символов.', 'error')
    elif user_id == current_user()['id']:
        flash('Для изменения собственного пароля используйте отдельную процедуру.', 'error')
    else:
        with db() as c:
            c.execute('UPDATE users SET password_hash=? WHERE id=?', (generate_password_hash(password), user_id))
        audit_event('reset_password', 'user', user_id)
        flash('Пароль пользователя обновлён.', 'success')
    return redirect(url_for('users_page'))


@app.route('/users/<int:user_id>/toggle', methods=['POST'])
@roles_required('admin')
def toggle_user(user_id):
    if user_id == current_user()['id']:
        flash('Нельзя отключить собственную учётную запись.', 'error')
    else:
        with db() as c:
            c.execute('UPDATE users SET is_active=1-is_active WHERE id=?', (user_id,))
            c.execute('''UPDATE api_tokens SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL
                         AND EXISTS(SELECT 1 FROM users WHERE id=? AND is_active=0)''',(int(time.time()),user_id,user_id))
        audit_event('toggle_active', 'user', user_id)
        flash('Статус учётной записи изменён.', 'success')
    return redirect(url_for('users_page'))


@app.cli.command('create-admin')
def create_admin_command():
    # Создать администратора для чистого production-развёртывания.
    import getpass
    username = input('Логин администратора: ').strip()
    password = getpass.getpass('Пароль (не менее 12 символов): ')
    if not username or len(password) < 12:
        raise SystemExit('Нужен логин и пароль длиной не менее 12 символов.')
    with db() as c:
        c.execute("INSERT INTO users(username,password_hash,role,is_active,created_at) VALUES(?,?,'admin',1,?)",
                  (username, generate_password_hash(password), datetime.now().isoformat(timespec='seconds')))
    print('Администратор создан.')

@app.route('/export/<kind>')
@login_required
def export_data(kind):
    queries={
      'branches':'SELECT * FROM branches','readings':'SELECT r.*,b.branch_name,b.region FROM readings r JOIN branches b USING(branch_id)',
      'works':'SELECT w.*,b.branch_name,b.region FROM works w JOIN branches b USING(branch_id)',
      'tariffs':'SELECT * FROM tariffs'
    }
    if kind not in queries: abort(404)
    with db() as c:
        query = queries[kind]
        u = current_user()
        if kind == 'branches':
            scope_sql, scope_args = branch_filter('branches')
            query += ' WHERE 1=1' + scope_sql
        elif kind in ('readings', 'works'):
            scope_sql, scope_args = branch_filter('b')
            query += ' WHERE 1=1' + scope_sql
        else:
            if u and u['role'] == 'regional_manager':
                scope_sql, scope_args = (' AND region=?', (u['region'],)) if u['region'] else (' AND 1=0', ())
            elif u and u['role'] in ('manager', 'employee'):
                if u['branch_id'] is not None:
                    branch = c.execute('SELECT region FROM branches WHERE branch_id=?', (u['branch_id'],)).fetchone()
                    scope_sql, scope_args = (' AND region=?', (branch['region'],)) if branch else (' AND 1=0', ())
                else:
                    scope_sql, scope_args = (' AND 1=0', ())
            else:
                scope_sql, scope_args = ('', ())
            query += ' WHERE 1=1' + scope_sql
        df = pd.read_sql_query(query, c, params=scope_args)
    out=io.BytesIO(); fmt=request.args.get('format','csv')
    if fmt=='xlsx':
        with pd.ExcelWriter(out,engine='openpyxl') as writer: df.to_excel(writer,index=False,sheet_name=kind[:31])
        out.seek(0); return send_file(out,as_attachment=True,download_name=f'{kind}.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    text=df.to_csv(index=False).encode('utf-8-sig'); return send_file(io.BytesIO(text),as_attachment=True,download_name=f'{kind}.csv',mimetype='text/csv')

@app.route('/api/v1/branches')
@api_login_required
def api_branches():
    where, args = branch_filter('branches')
    page, per_page, offset = pagination_args(100, 100)
    total = scalar('SELECT COUNT(*) FROM branches WHERE 1=1' + where, args)
    data = rows('SELECT * FROM branches WHERE 1=1' + where + ' ORDER BY branch_id LIMIT ? OFFSET ?', args + (per_page, offset))
    return jsonify({'items': [dict(x) for x in data], 'page': page, 'per_page': per_page, 'total': total, 'pages': max(1, (total + per_page - 1) // per_page)})

@app.route('/api/v1/readings')
@api_login_required
def api_readings():
    bid = request.args.get('branch_id')
    sql = 'SELECT r.* FROM readings r JOIN branches b USING(branch_id) WHERE 1=1'; args = []
    if bid:
        try: bid = int(bid)
        except ValueError: abort(400)
        sql += ' AND r.branch_id=?'; args.append(bid)
    where, wargs = branch_filter('b'); sql += where; args += list(wargs)
    page, per_page, offset = pagination_args(100, 100)
    count_sql = 'SELECT COUNT(*) FROM readings r JOIN branches b USING(branch_id) WHERE 1=1' + where
    count_args = list(wargs)
    if bid: count_sql += ' AND r.branch_id=?'; count_args.append(bid)
    total = scalar(count_sql, count_args)
    sql += ' ORDER BY r.date DESC,r.id DESC LIMIT ? OFFSET ?'
    data = rows(sql, args + [per_page, offset])
    return jsonify({'items': [dict(x) for x in data], 'page': page, 'per_page': per_page, 'total': total, 'pages': max(1, (total + per_page - 1) // per_page)})

@app.route('/health')
def health():
    return jsonify({'status':'ok','service':'energopochta-mvp'})

@app.errorhandler(400)
def bad_request(e): return render_template('error.html',code=400,message=getattr(e, 'description', 'Некорректный запрос.')),400
@app.errorhandler(403)
def forbidden(e): return render_template('error.html',code=403,message='Недостаточно прав для этого действия.'),403
@app.errorhandler(404)
def not_found(e): return render_template('error.html',code=404,message='Страница или запись не найдена.'),404


def init_advanced_db():
    """Idempotent additive schema migration for the expanded product scenarios."""
    with db() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS floorplans(
          branch_id INTEGER PRIMARY KEY REFERENCES branches(branch_id), filename TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS scenarios(
          id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, branch_id INTEGER REFERENCES branches(branch_id),
          resource TEXT NOT NULL, saving_pct REAL NOT NULL, investment_rub REAL NOT NULL,
          baseline_monthly_consumption REAL NOT NULL, baseline_monthly_cost REAL NOT NULL,
          monthly_saving_rub REAL NOT NULL, annual_saving_rub REAL NOT NULL, payback_months REAL,
          created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS interventions(
          id INTEGER PRIMARY KEY AUTOINCREMENT, branch_id INTEGER NOT NULL REFERENCES branches(branch_id),
          resource TEXT NOT NULL, title TEXT NOT NULL, action TEXT NOT NULL, planned_date TEXT NOT NULL,
          work_id INTEGER REFERENCES works(work_id), status TEXT NOT NULL DEFAULT 'planned',
          baseline_start TEXT, baseline_end TEXT, baseline_avg_consumption REAL DEFAULT 0, baseline_avg_cost REAL DEFAULT 0,
          post_start TEXT, post_end TEXT, post_avg_consumption REAL, post_avg_cost REAL,
          estimated_monthly_saving_rub REAL, saving_pct REAL, measurement_note TEXT,
          created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS meter_photos(
          id INTEGER PRIMARY KEY AUTOINCREMENT, branch_id INTEGER NOT NULL REFERENCES branches(branch_id),
          resource TEXT NOT NULL, photo TEXT NOT NULL, date TEXT NOT NULL, ocr_value REAL,
          ocr_status TEXT NOT NULL DEFAULT 'manual_review', ocr_note TEXT, uploaded_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_interventions_branch ON interventions(branch_id);
        CREATE INDEX IF NOT EXISTS idx_meter_photos_branch ON meter_photos(branch_id);
        CREATE INDEX IF NOT EXISTS idx_scenarios_created ON scenarios(created_at);
        CREATE TABLE IF NOT EXISTS reading_revision(id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL);
        INSERT OR IGNORE INTO reading_revision VALUES(1,0);
        CREATE TRIGGER IF NOT EXISTS revision_readings_insert AFTER INSERT ON readings
          BEGIN UPDATE reading_revision SET version=version+1 WHERE id=1; END;
        CREATE TRIGGER IF NOT EXISTS revision_readings_update AFTER UPDATE ON readings
          BEGIN UPDATE reading_revision SET version=version+1 WHERE id=1; END;
        CREATE TRIGGER IF NOT EXISTS revision_readings_delete AFTER DELETE ON readings
          BEGIN UPDATE reading_revision SET version=version+1 WHERE id=1; END;
        CREATE TRIGGER IF NOT EXISTS revision_branches_update AFTER UPDATE OF area_m2,region,branch_type,climate_zone,branch_name ON branches
          BEGIN UPDATE reading_revision SET version=version+1 WHERE id=1; END;
        CREATE TRIGGER IF NOT EXISTS revision_branches_insert AFTER INSERT ON branches
          BEGIN UPDATE reading_revision SET version=version+1 WHERE id=1; END;
        CREATE TRIGGER IF NOT EXISTS revision_branches_delete AFTER DELETE ON branches
          BEGIN UPDATE reading_revision SET version=version+1 WHERE id=1; END;
        ''')
        scenario_columns = {r['name'] for r in c.execute('PRAGMA table_info(scenarios)')}
        for name, declaration in {'baseline_start':'TEXT','baseline_end':'TEXT','baseline_months':'INTEGER'}.items():
            if name not in scenario_columns:
                c.execute(f'ALTER TABLE scenarios ADD COLUMN {name} {declaration}')
        photo_columns = {r['name'] for r in c.execute('PRAGMA table_info(meter_photos)').fetchall()}
        for name, declaration in {'document_type': "TEXT NOT NULL DEFAULT 'period'", 'ocr_confidence': 'REAL',
                                  'ocr_details': 'TEXT', 'ocr_tariff': 'REAL', 'ocr_amount': 'REAL',
                                  'previous_register': 'REAL', 'confirmed_consumption': 'REAL'}.items():
            if name not in photo_columns:
                c.execute(f'ALTER TABLE meter_photos ADD COLUMN {name} {declaration}')
        columns = {r['name'] for r in c.execute('PRAGMA table_info(interventions)').fetchall()}
        additions = {
            'signal_snapshot': 'TEXT',
            'signal_period': 'TEXT',
            'measurement_revision': 'INTEGER',
            'baseline_avg_visitors': 'REAL DEFAULT 0',
            'baseline_avg_tariff': 'REAL DEFAULT 0',
            'baseline_intensity': 'REAL DEFAULT 0',
            'normalization_unit': "TEXT DEFAULT 'per_1000_visitors'",
            'post_avg_visitors': 'REAL',
            'post_avg_tariff': 'REAL',
            'post_intensity': 'REAL',
        }
        for name, declaration in additions.items():
            if name not in columns:
                c.execute(f'ALTER TABLE interventions ADD COLUMN {name} {declaration}')
        c.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_intervention_signal
                     ON interventions(branch_id,resource,signal_period) WHERE signal_period IS NOT NULL''')


init_db()
init_advanced_db()

from dispatcher import init_dispatcher, register_dispatcher
with db() as connection:
    init_dispatcher(connection)
register_dispatcher(app, db, current_user, login_required, roles_required, branch_filter, save_entity_custom_values, dashboard)

from advanced_features import register_advanced_routes
register_advanced_routes(app, {'db':db,'rows':rows,'scalar':scalar,'current_user':current_user,
    'login_required':login_required,'api_login_required':api_login_required,
    'roles_required':roles_required,'assert_branch_access':assert_branch_access,
    'branch_filter':branch_filter,'network_filters':network_filters,'month_bounds':month_bounds,
    'get_ml_outputs':get_ml_outputs,'resource_catalog':resource_catalog,
    'save_entity_custom_values':save_entity_custom_values,
    'ROOT':ROOT,'UPLOAD_DIR':UPLOAD_DIR,'validate_image_upload':validate_image_upload,'audit_event':audit_event})

if __name__=='__main__':
    app.run(host=os.environ.get('ENERGOPOCHTA_HOST','127.0.0.1'),port=int(os.environ.get('PORT',8000)),debug=False)
