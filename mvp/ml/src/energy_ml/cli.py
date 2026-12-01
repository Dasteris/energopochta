import argparse
import json

from .generator import generate_dataset
from .pipeline import train_all, load_data
from .eda import run_eda
from .config import REPORTS


def main():
    parser = argparse.ArgumentParser(description="ЭнергоПочта ML pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="Сгенерировать демонстрационные данные")
    gen.add_argument("--branches", type=int, default=500)
    gen.add_argument("--months", type=int, default=24)
    gen.add_argument("--seed", type=int, default=42)

    sub.add_parser("eda", help="Проверить данные и построить EDA-отчёт")
    sub.add_parser("train", help="Обучить и оценить модели")
    sub.add_parser("report", help="Показать итоговые метрики")

    args = parser.parse_args()
    if args.command == "generate":
        b, r, m = generate_dataset(args.branches, args.months, seed=args.seed)
        print(f"Создано отделений: {len(b)}, показаний: {len(r)}, работ: {len(m)}")
    elif args.command == "eda":
        report = run_eda()
        print(json.dumps({
            "data_quality": report["data_quality"],
            "plots_dir": str(REPORTS / "eda"),
            "summary": str(REPORTS / "eda" / "EDA_REPORT.md"),
        }, ensure_ascii=False, indent=2))
    elif args.command == "train":
        print(json.dumps(train_all(), ensure_ascii=False, indent=2))
    elif args.command == "report":
        path = REPORTS / "metrics.json"
        if not path.exists():
            raise SystemExit("Сначала выполните команду train.")
        print(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
