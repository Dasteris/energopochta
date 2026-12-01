"""Expose the real Flask app to its same-browser static Pages transport."""
from contextlib import closing
from datetime import date
from pathlib import Path
from shutil import copyfile
from urllib.parse import unquote
import hashlib
import hmac
import json
import os
import sys

import jinja2

base = Path('/energopochta')
sys.path[:0] = [str(base / 'vendor'), str(base)]
database = Path(demo_data_dir) / 'energopochta.sqlite3'
if not database.exists():
    copyfile(base / 'synthetic.sqlite3', database)
os.environ.update(
    ENERGOPOCHTA_INSTANCE_DIR=demo_data_dir,
    APP_ENV='development',
    COOKIE_SECURE='0',
    SEED_DEMO_USERS='1',
    AI_PROVIDER='',
    AI_BASE_URL='',
    AI_API_KEY='',
)

import werkzeug.security

# This runtime has no OpenSSL PBKDF2. Use HMAC-SHA256 for the local demo accounts.
def browser_pbkdf2(name, password, salt, iterations, dklen=None):
    size = hashlib.new(name).digest_size
    target = dklen or size
    digest = hmac.new(password, digestmod=name)
    derived = bytearray()
    for block in range(1, (target + size - 1) // size + 1):
        value = digest.copy()
        value.update(salt + block.to_bytes(4, 'big'))
        last = value.digest()
        combined = int.from_bytes(last, 'big')
        for _ in range(iterations - 1):
            value = digest.copy()
            value.update(last)
            last = value.digest()
            combined ^= int.from_bytes(last, 'big')
        derived.extend(combined.to_bytes(size, 'big'))
    return bytes(derived[:target])


if not hasattr(hashlib, 'pbkdf2_hmac'):
    hashlib.pbkdf2_hmac = browser_pbkdf2
generate = werkzeug.security.generate_password_hash


def portable_password_hash(password, method='scrypt', salt_length=16):
    algorithm = 'pbkdf2:sha256:6000' if method == 'scrypt' else method
    return generate(password, method=algorithm, salt_length=salt_length)


werkzeug.security.generate_password_hash = portable_password_hash

import app as project
import advanced_features
import decision_engine
import dispatcher
from assistant_intent import classify_question
from browser_optimizer import optimize, PortfolioTooLarge

native_optimizer = decision_engine.optimize
decision_engine.optimize = optimize


def enable_native_optimizer():
    decision_engine.optimize = native_optimizer


class DemoDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 1)


project.date = advanced_features.date = dispatcher.date = DemoDate
application = project.app
application.config['USE_X_SENDFILE'] = False
application.config['PROPAGATE_EXCEPTIONS'] = True
client = application.test_client()
with client.session_transaction(base_url=demo_origin) as session:
    session['user_id'] = project.scalar("SELECT id FROM users WHERE username='admin'")


def browser_request(method, path, query, serialized_headers, body):
    headers = json.loads(serialized_headers)
    payload = bytes(body.to_py()) if hasattr(body, 'to_py') else bytes(body)
    try:
        response = client.open(
            path=unquote(path), query_string=query, method=method,
            base_url=demo_origin, data=payload, headers=headers,
            environ_overrides={'SCRIPT_NAME': demo_prefix},
        )
    except PortfolioTooLarge:
        if method != 'GET':
            raise
        return 0, '[]', b''
    response.direct_passthrough = False
    result = response.get_data()
    if response.mimetype == 'text/html':
        result = result.replace(b'="/uploads/', ('="' + demo_prefix + '/uploads/').encode())
    fields = [
        (key, value) for key, value in response.headers
        if key.lower() not in ('set-cookie', 'content-length', 'transfer-encoding')
    ]
    if method not in ('GET', 'HEAD', 'OPTIONS'):
        with closing(project.db()) as connection:
            connection.execute('PRAGMA wal_checkpoint(FULL)').fetchone()
    return response.status_code, json.dumps(fields), result
