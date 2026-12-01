"""Optional language assistance. Facts and scope stay with the application."""
from dataclasses import replace
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.parse import urlsplit


OPENROUTER = 'https://openrouter.ai/api/v1'
PRIMARY_MODEL = 'baidu/ernie-5.5-flash-preview:free'
ALTERNATIVE_MODEL = 'nvidia/nemotron-3-ultra-550b-a55b'
METRIC_TITLES = {
    'cost': 'Расходы', 'anomalies': 'Сигналы аномалий', 'recommendations': 'Рекомендации',
    'works': 'Работы', 'forecast': 'Прогноз', 'tariffs': 'Тарифы',
    'branches': 'Отделения', 'scenario': 'Окупаемость', 'help': 'Ответ',
}
PUBLIC_STEMS = {
    'опс': 'отделение', 'отделен': 'отделение', 'регион': 'регион', 'област': 'регион',
    'электр': 'электричество', 'тепл': 'тепло', 'вод': 'вода', 'газ': 'газ',
    'прошл': 'прошлый', 'предыдущ': 'прошлый', 'следующ': 'следующий', 'месяц': 'месяц',
    'сколько': 'сколько', 'обошл': 'обошлось', 'стоим': 'стоимость', 'стоил': 'стоило',
    'платеж': 'платёж', 'начисл': 'начисление', 'потрат': 'потратили', 'цена': 'цена',
    'затрат': 'затраты', 'перерасход': 'перерасход', 'расход': 'расход', 'потребл': 'потребление',
    'аномал': 'аномалия', 'отклон': 'отклонение', 'подозрит': 'аномалия',
    'полом': 'поломка', 'скач': 'скачок', 'сигнал': 'сигнал',
    'прогноз': 'прогноз', 'предска': 'предсказать', 'ожида': 'ожидается', 'будет': 'будет',
    'ремонт': 'ремонт', 'работ': 'работа', 'заявк': 'заявка', 'задач': 'задача',
    'просроч': 'просрочено', 'задерж': 'задержка', 'срок': 'срок', 'поверк': 'поверка',
    'рекоменд': 'рекомендация', 'эконом': 'экономия', 'сократ': 'сократить', 'сниз': 'снизить',
    'больше': 'больше', 'меньше': 'меньше', 'наибольш': 'максимум', 'наименьш': 'минимум',
    'максим': 'максимум', 'миним': 'минимум', 'топ': 'топ', 'лидер': 'лидер',
    'тариф': 'тариф', 'формул': 'формула', 'окуп': 'окупаемость', 'влож': 'вложения',
    'реестр': 'реестр', 'список': 'список', 'не': 'не', 'за': 'за', 'по': 'по',
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def public_question(question):
    words = re.findall(r'[а-я]+', question.casefold().replace('ё', 'е'))
    return ' '.join(public for word in words[:100] for stem, public in PUBLIC_STEMS.items()
                    if (word == stem if len(stem) < 4 else word.startswith(stem)))


def local_key(path):
    try:
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            name, sep, value = line.partition('=')
            if sep and name.strip() == 'OPENROUTER_API_KEY':
                key = value.strip().strip('"').strip("'")
                return key if re.fullmatch(r'sk-or-v1-[0-9a-f]{64}', key) else ''
    except (OSError, UnicodeError):
        pass
    return ''


class AssistantModel:
    def __init__(self, base_url, model, key='', *, free_only=False):
        self.base_url = base_url
        self.model = model
        self.key = key
        self.free_only = free_only
        self.failed = False

    @classmethod
    def from_env(cls, root: Path):
        if os.environ.get('AI_PROVIDER') == 'openrouter':
            base_url = os.environ.get('OPENROUTER_BASE_URL', OPENROUTER).rstrip('/')
            paid = os.environ.get('OPENROUTER_USE_PAID_ALTERNATIVE') == '1'
            model = (os.environ.get('OPENROUTER_ALTERNATIVE_MODEL', ALTERNATIVE_MODEL) if paid
                     else os.environ.get('OPENROUTER_MODEL', PRIMARY_MODEL))
            key = local_key(root / '.env') if base_url == OPENROUTER else ''
            if key and (paid or model.endswith(':free')) and re.fullmatch(r'[a-z0-9][a-z0-9._/-]*[a-z0-9](?::free)?', model):
                return cls(base_url, model, key, free_only=not paid)
            return None
        base_url = os.environ.get('AI_BASE_URL', '').strip().rstrip('/')
        if base_url:
            try:
                url = urlsplit(base_url)
            except ValueError:
                return None
            if url.scheme in ('http', 'https') and url.hostname in ('localhost', '127.0.0.1', '::1') and not (url.username or url.password or url.query or url.fragment):
                return cls(base_url, os.environ.get('AI_MODEL', 'qwen2.5:7b'))
        return None

    def request_json(self, task, fields):
        if self.failed:
            return {}
        payload = {'model': self.model, 'temperature': 0, 'max_tokens': 200,
                   'response_format': {'type': 'json_object'},
                   'messages': [{'role': 'system', 'content': task},
                                {'role': 'user', 'content': json.dumps(fields, ensure_ascii=False)}]}
        headers = {'Content-Type': 'application/json'}
        if self.key:
            headers['Authorization'] = 'Bearer ' + self.key
            payload['provider'] = {'data_collection': 'deny', 'require_parameters': True}
            if self.free_only:
                payload['provider']['max_price'] = {'prompt': 0, 'completion': 0, 'request': 0}
        try:
            req = Request(self.base_url + '/chat/completions', json.dumps(payload).encode('utf-8'), headers)
            with build_opener(NoRedirect()).open(req, timeout=7) as response:
                data = json.loads(response.read(65536))
            content = json.loads(data['choices'][0]['message']['content'])
            if isinstance(content, dict):
                return content
        except (OSError, HTTPException, ValueError, TypeError, KeyError, IndexError):
            pass
        self.failed = True
        return {}

    def interpret(self, question, query):
        if query.metric not in ('help', 'branches', 'tariffs'):
            return query
        public = public_question(question)
        if not public:
            return query
        result = self.request_json(
            'Определи тип аналитического запроса по ключевым словам. Верни JSON с полем metric. '
            'Допустимы cost (сумма начислений), anomalies, recommendations, forecast, works, tariffs, branches, scenario, help.',
            {'keywords': public, 'local_metric': query.metric},
        )
        metric = result.get('metric')
        # Never change an unambiguous local interpretation or accept scope changes.
        if isinstance(metric, str) and metric in METRIC_TITLES:
            by_region = metric == 'anomalies' and not query.region and 'регион' in public.split()
            return replace(query, metric=metric, by_region=by_region,
                           limit=1 if by_region and query.operation != 'list' else query.limit)
        return query

    def answer_heading(self, metric, has_records, has_source):
        result = self.request_json(
            'Выбери заголовок ответа по виду выполненной проверки. Верни JSON с полем heading: '
            'metric (назвать тему), summary (краткий итог) или source (ответ по журналу); source только при наличии ссылки. '
            'Фактический результат подставляет сервер.',
            {'metric': metric, 'has_records': bool(has_records), 'has_source': bool(has_source)},
        )
        heading = result.get('heading')
        if heading == 'metric':
            return METRIC_TITLES[metric]
        if heading == 'summary':
            return 'Краткий итог'
        if heading == 'source' and has_source:
            return 'По данным ЭнергоПочты'
        return 'Ответ'
