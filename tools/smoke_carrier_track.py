"""Smoke-test both harmonisation tracks and the unified CLI without an LLM.

Copies the database into a temporary directory, runs:

1. ``carrier_data_helpers.run_carrier_data_harmonisation`` + ``validate_linked_entity_carrier()``
   on the data-free carrier TEMPLATE (verifying ``source_map.csv`` and ``carrier_map.csv``
   receive the template entries), and
2. ``2_harmonise/harmonise.py --no-llm --no-backup`` against copies of both the
   technology and carrier templates.

The repository itself is never modified, so this is safe to run locally as
well as in CI.

    python tools/smoke_carrier_track.py
"""

from __future__ import annotations

import contextlib
import csv
import io
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CARRIER_TEMPLATE = ROOT / "1_ingest" / "examples" / "carrier_data" / "output" / "unmapped_carrier_data_TEMPLATE.yaml"
TECH_TEMPLATE = ROOT / "1_ingest" / "examples" / "technology_data" / "output" / "unmapped_entity_technology_TEMPLATE.yaml"


def _read_csv_keys(path: Path, key_col: str) -> set[str]:
    if not path.exists():
        return set()
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {row[key_col].strip() for row in csv.DictReader(handle) if row.get(key_col)}


def main():
    with tempfile.TemporaryDirectory() as tmp:
        data_root = Path(tmp) / "direct"
        shutil.copytree(ROOT / "motel-db", data_root / "motel-db")
        staging = data_root / "unmapped_carrier_data_TEMPLATE.yaml"
        shutil.copy(CARRIER_TEMPLATE, staging)

        # harmonise_helpers resolves its database paths at import time.
        os.environ["MOTEL_DATA"] = str(data_root)
        sys.path.insert(0, str(ROOT / "2_harmonise"))
        import carrier_data_helpers as cdh

        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            result = cdh.run_carrier_data_harmonisation(staging, use_llm=False)
        created = result["linked_entity_carrier"]
        problems = cdh.validate_linked_entity_carrier()

        if not created:
            problems.append("the carrier TEMPLATE produced no linked carrier records")
        source_keys = _read_csv_keys(data_root / "motel-db" / "mapping" / "source_map.csv", "original_name")
        carrier_keys = _read_csv_keys(data_root / "motel-db" / "mapping" / "carrier_map.csv", "original_name")
        if "REPLACE WITH YOUR SOURCE" not in source_keys:
            problems.append("carrier harmonisation did not merge template source into mapping/source_map.csv")
        if "Grid Electricity" not in carrier_keys:
            problems.append("carrier harmonisation did not merge template carrier into mapping/carrier_map.csv")
        if problems:
            print(log.getvalue())
            for problem in problems:
                print(f"PROBLEM: {problem}")
            return 1
        print(f"Carrier track: {len(created)} record(s) created from the TEMPLATE; "
              "every reference resolves.")

        # Verify unified harmonise.py CLI on both technology and carrier files.
        cli_root = Path(tmp) / "cli"
        shutil.copytree(ROOT / "motel-db", cli_root / "motel-db")
        tech_copy = cli_root / "tech_TEMPLATE.yaml"
        carrier_copy = cli_root / "carrier_TEMPLATE.yaml"
        shutil.copy(TECH_TEMPLATE, tech_copy)
        shutil.copy(CARRIER_TEMPLATE, carrier_copy)

        env = {**os.environ, "MOTEL_DATA": str(cli_root)}
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "2_harmonise" / "harmonise.py"),
                str(tech_copy),
                str(carrier_copy),
                "--no-llm",
                "--no-backup",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        if proc.returncode != 0:
            print(proc.stdout)
            print(proc.stderr)
            return proc.returncode
        print("Unified CLI: harmonise.py --no-llm succeeded on both technology and carrier templates.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
