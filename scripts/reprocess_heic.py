#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shuttersync.repair import reprocess_heic_files


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Re-read HEIC metadata and move files into YYYY-MM/day/camera folders."
    )
    parser.add_argument(
        "destination", type=Path,
    )
    parser.add_argument("--apply", action="store_true", help="Apply changes; otherwise only print the plan.")
    parser.add_argument("--allow-unknown", action="store_true", help="Keep files whose camera EXIF is unavailable.")
    arguments = parser.parse_args()
    result = reprocess_heic_files(
        arguments.destination, dry_run=not arguments.apply, allow_unknown=arguments.allow_unknown,
    )
    action = "Would reprocess" if not arguments.apply else "Reprocessed"
    print(f"{action} {result.assets} HEIC file(s).")
    for source, target in result.moved:
        print(f"{source} -> {target}")
    if result.backup:
        print(f"Catalog backup: {result.backup}")
    if arguments.apply and result.assets:
        print("Open the gallery and run Generate thumbnails to rebuild JPEG previews.")


if __name__ == "__main__":
    main()
