"""Check that the technology and carrier schemas stay in step.

The two tracks are hand-kept copies of one design: the blocks they share must
stay identical so that the harmoniser, the release builder, and the explorer
can treat them alike. This script compares each technology/carrier schema pair
and fails when

- a shared block differs outside the allow-list below,
- a top-level property is neither shared nor declared track-specific, so a new
  block has to be classified when it is added, or
- an allow-listed difference has disappeared, so the list never goes stale.

Run it from the repository root:

    python tools/check_schema_parity.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "schema"

PAIRS = [
    {
        "technology": "unmapped_entity_technology.yaml",
        "carrier": "unmapped_entity_carrier.yaml",
        "shared": [
            "schema_version",
            "scope",
            "sources",
            "attributes",
            "metadata",
            "harmonisation_record",
        ],
        "technology_only": ["technology_name", "technology", "balancing"],
        "carrier_only": ["carrier_name", "carrier", "data_category"],
        # Path -> why the two tracks may differ there.
        "allowed": {
            "attributes.description": "names the metric domain of each track",
            "harmonisation_record.properties.linked_entity_id": "technology record ID field",
            "harmonisation_record.properties.linked_carrier_data_id": "carrier record ID field",
        },
    },
    {
        "technology": "linked_entity_technology.yaml",
        "carrier": "linked_entity_carrier.yaml",
        "shared": ["version", "sources", "assumptions", "scope", "values"],
        "technology_only": ["linked_entity_id", "tech_id", "balancing"],
        "carrier_only": [
            "linked_carrier_data_id",
            "carrier_id",
            "data_category",
            "date_created",
        ],
        "allowed": {
            "scope.properties.scenario": "written for carrier records only (see TODO.md)",
        },
    },
]


def differences(left, right, path=""):
    """Yields the dotted paths at which two parsed YAML values differ."""
    if isinstance(left, dict) and isinstance(right, dict):
        for key in list(left) + [key for key in right if key not in left]:
            child = f"{path}.{key}" if path else str(key)
            if key not in left or key not in right:
                yield child
            else:
                yield from differences(left[key], right[key], child)
    elif left != right:
        yield path


def covered(path, allowed):
    return any(path == entry or path.startswith(entry + ".") for entry in allowed)


def check_pair(pair):
    technology = yaml.safe_load((SCHEMA_DIR / pair["technology"]).read_text(encoding="utf-8"))
    carrier = yaml.safe_load((SCHEMA_DIR / pair["carrier"]).read_text(encoding="utf-8"))
    label = f"{pair['technology']} vs {pair['carrier']}"
    problems = []

    tech_props = technology.get("properties", {})
    carrier_props = carrier.get("properties", {})
    declared_tech = set(pair["shared"]) | set(pair["technology_only"])
    declared_carrier = set(pair["shared"]) | set(pair["carrier_only"])
    for name in tech_props:
        if name not in declared_tech:
            problems.append(f"{label}: technology property '{name}' is neither shared nor technology-only")
    for name in carrier_props:
        if name not in declared_carrier:
            problems.append(f"{label}: carrier property '{name}' is neither shared nor carrier-only")
    for name in pair["shared"]:
        for side, props in (("technology", tech_props), ("carrier", carrier_props)):
            if name not in props:
                problems.append(f"{label}: shared block '{name}' is missing from the {side} schema")

    seen = set()
    for name in pair["shared"]:
        if name not in tech_props or name not in carrier_props:
            continue
        for path in differences(tech_props[name], carrier_props[name], name):
            if covered(path, pair["allowed"]):
                seen.update(entry for entry in pair["allowed"]
                            if path == entry or path.startswith(entry + "."))
            else:
                problems.append(f"{label}: shared block differs at '{path}'")

    for entry in pair["allowed"]:
        if entry not in seen:
            problems.append(
                f"{label}: allow-listed difference '{entry}' no longer exists; "
                "remove it from tools/check_schema_parity.py"
            )
    return problems


def main():
    problems = [problem for pair in PAIRS for problem in check_pair(pair)]
    for problem in problems:
        print(problem)
    if problems:
        print(f"\n{len(problems)} schema parity problem(s).")
        return 1
    print(f"{len(PAIRS)} schema pair(s) in step.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
