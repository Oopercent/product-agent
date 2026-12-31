"""One-time migration on a stopped vault. Default is read-only."""
import argparse
from pathlib import Path
from wikicore.areas.web.split import migrate

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print("Запись" if args.apply else "Предпросмотр", " [командные, личные]")
    print(migrate(args.root, args.apply))
