#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shuttersync.repair import repair_single_day_events


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Move legacy single-day event folders into their YYYY-MM month folders."
    )
    parser.add_argument("destination", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    arguments = parser.parse_args()
    result = repair_single_day_events(arguments.destination, dry_run=arguments.dry_run)
    action = "Would move" if arguments.dry_run else "Moved"
    print(f"{action} {result.assets} assets from {result.event_folders} isolated day folders.")
    for source, target in result.moved[:10]:
        print(f"{source} -> {target}")
    if len(result.moved) > 10:
        print(f"…and {len(result.moved) - 10} more")


if __name__ == "__main__":
    main()
