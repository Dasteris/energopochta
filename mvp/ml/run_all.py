from __future__ import annotations

import json

from src.energy_ml.generator import generate_dataset
from src.energy_ml.eda import run_eda
from src.energy_ml.pipeline import train_all


if __name__ == "__main__":
    generate_dataset(n_branches=500, n_months=24, seed=42)
    eda = run_eda()
    result = train_all()
    print(json.dumps({
        "eda_data_quality": eda["data_quality"],
        "training": result,
    }, ensure_ascii=False, indent=2))
