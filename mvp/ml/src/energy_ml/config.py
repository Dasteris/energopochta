from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA_RAW = ROOT / "data" / "raw"
DATA_PROCESSED = ROOT / "data" / "processed"
ARTIFACTS = ROOT / "artifacts"
REPORTS = ROOT / "reports"

RESOURCES = {
    "electricity": {"unit": "kWh", "name": "Электроэнергия"},
    "heat": {"unit": "Gcal", "name": "Тепло"},
    "water": {"unit": "m3", "name": "Вода"},
    "gas": {"unit": "m3", "name": "Газ"},
}

RANDOM_STATE = 42

for path in (DATA_RAW, DATA_PROCESSED, ARTIFACTS, REPORTS):
    path.mkdir(parents=True, exist_ok=True)
