"""Smoke-test the carrier-bound harmonisation track without an LLM.

Copies the database into a temporary directory, harmonises the data-free
carrier TEMPLATE there with ``use_llm=False``, and checks the records it wrote
with ``validate_linked_entity_carrier()``. The repository itself is never
modified, so this is safe to run locally as well as in CI.

Fails when the run raises, creates no records, or the created records have a
missing field or a broken reference.

    python tools/smoke_carrier_track.py
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "1_ingest" / "examples" / "carrier_data" / "output" / "unmapped_carrier_data_TEMPLATE.yaml"


def main():
    with tempfile.TemporaryDirectory() as tmp:
        data_root = Path(tmp)
        shutil.copytree(ROOT / "motel-db", data_root / "motel-db")
        staging = data_root / "unmapped_carrier_data_TEMPLATE.yaml"
        shutil.copy(TEMPLATE, staging)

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
        if problems:
            print(log.getvalue())
            for problem in problems:
                print(f"PROBLEM: {problem}")
            return 1
        print(f"Carrier track: {len(created)} record(s) created from the TEMPLATE; "
              "every reference resolves.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
