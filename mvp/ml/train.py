from src.energy_ml.generator import generate_dataset
from src.energy_ml.pipeline import train_all
generate_dataset(n_branches=500, n_months=24, seed=42)
print(train_all())
