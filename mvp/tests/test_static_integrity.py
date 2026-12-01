import ast
import csv
import unittest
import re
import sys
from pathlib import Path

import pandas as pd

from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / 'ml' / 'data' / 'raw'
sys.path.insert(0, str(ROOT / 'ml'))
sys.path.insert(0, str(ROOT))
from ui_numbers import DISPLAY_FILTERS


class ProjectIntegrityTests(unittest.TestCase):
    def test_python_sources_compile(self):
        for path in [ROOT / 'app.py', ROOT / 'advanced_features.py', *list((ROOT / 'ml' / 'src').rglob('*.py'))]:
            ast.parse(path.read_text(encoding='utf-8'), filename=str(path))

    def test_templates_parse(self):
        env = Environment(loader=FileSystemLoader(ROOT / 'templates'))
        env.filters.update(DISPLAY_FILTERS)
        for path in (ROOT / 'templates').glob('*.html'):
            env.get_template(path.name)

    def test_synthetic_dataset_relations(self):
        with (RAW / 'branches.csv').open(encoding='utf-8-sig', newline='') as f:
            branches = list(csv.DictReader(f))
        with (RAW / 'readings.csv').open(encoding='utf-8-sig', newline='') as f:
            readings = list(csv.DictReader(f))
        with (RAW / 'maintenance.csv').open(encoding='utf-8-sig', newline='') as f:
            works = list(csv.DictReader(f))
        branch_ids = {r['branch_id'] for r in branches}
        keys = set()
        self.assertEqual(len(branches), 500)
        self.assertEqual(len(readings), 48000)
        self.assertEqual(len(works), 2497)
        self.assertEqual({r['resource'] for r in readings}, {'electricity', 'heat', 'water', 'gas'})
        for r in readings:
            self.assertIn(r['branch_id'], branch_ids)
            self.assertGreaterEqual(float(r['consumption']), 0)
            key = (r['branch_id'], r['date'], r['resource'])
            self.assertNotIn(key, keys)
            keys.add(key)
        for w in works:
            self.assertIn(w['branch_id'], branch_ids)

    def test_saved_ml_models_accept_operational_dataset(self):
        from src.energy_ml.pipeline import (load_artifacts, score_readings,
            forecast_next_month, build_benchmark_for_app, build_recommendations_for_app)
        branches = pd.read_csv(RAW / 'branches.csv')
        source = pd.read_csv(RAW / 'readings.csv', parse_dates=['date'])
        operational = source.drop(columns=['is_synthetic_anomaly', 'synthetic_anomaly_type']).copy()
        operational['is_synthetic_anomaly'] = 0
        operational['synthetic_anomaly_type'] = 'none'
        models = load_artifacts(ROOT / 'ml' / 'artifacts')
        scored = score_readings(operational, models)
        benchmark = build_benchmark_for_app(branches, operational)
        recommendations = build_recommendations_for_app(branches, scored, benchmark)
        forecast = forecast_next_month(operational, models)
        self.assertEqual(len(scored), len(operational))
        self.assertEqual(len(benchmark), 500 * 4)
        self.assertGreater(len(recommendations), 0)
        self.assertEqual(len(forecast), 500 * 4)

    def test_advanced_product_workflows_are_wired(self):
        source = (ROOT / 'advanced_features.py').read_text(encoding='utf-8')
        for route in ['/assistant', '/scenarios', '/impact', '/meter-photos', '/notifications', '/api/v1/summary']:
            self.assertIn(route, source)
        self.assertIn('status=\'measured\'', source)
        self.assertIn('Обязательно сверьте цифры', source)
        self.assertIn('AssistantModel.from_env', source)
        self.assertIn('OPENROUTER_MODEL', (ROOT / 'assistant_llm.py').read_text(encoding='utf-8'))

    def test_all_post_forms_include_csrf_token(self):
        for path in (ROOT / 'templates').glob('*.html'):
            source = path.read_text(encoding='utf-8')
            forms = re.findall(r'<form\b(?=[^>]*\bmethod=[\"\']post[\"\'])[^>]*>.*?</form>', source, flags=re.I | re.S)
            for form in forms:
                self.assertIn('name=\"csrf_token\"', form, f'{path.name}: POST form has no CSRF token')

    def test_required_runtime_dependencies_are_declared(self):
        requirements = (ROOT / 'requirements.txt').read_text(encoding='utf-8')
        self.assertIn('Flask>=3', requirements)
        self.assertIn('Pillow>=10', requirements)

    def test_required_docs_and_runtime_files_exist(self):
        for relative in ['README.md', 'domain.py', 'Dockerfile', 'docker-compose.yml', 'run_windows.bat',
                         'docs/ARCHITECTURE.md', 'docs/ROLES.md', 'docs/API.md',
                         'docs/APP_LIMITATIONS.md', 'docs/ACCEPTANCE_CHECKLIST.md',
                         'docs/PRODUCT_VALUE.md', 'docs/AI_ASSISTANT.md', 'docs/INNOVATION_DEMO.md', 'docs/RELEASE_STATUS.md', 'advanced_features.py',
                         'static/manifest.webmanifest', 'static/service-worker.js', 'static/icon.svg',
                         'templates/assistant.html', 'templates/scenarios.html', 'templates/impact.html',
                         'templates/meter_photos.html', 'templates/notifications.html']:
            self.assertTrue((ROOT / relative).exists(), relative)


if __name__ == '__main__':
    unittest.main()
