"""
Harmonise staged technology or carrier records into the MOTEL database.

This is the command-line counterpart of ``2_data_harmonisation.ipynb`` and the
way to add a new source to a populated database. It auto-detects whether a
staging file holds technology records (``technology_name``) or carrier records
(``carrier_name``) and dispatches to the matching pipeline. Registries,
controlled vocabularies, and mapping tables are appended to; existing IDs are
never renumbered, and names resolved in earlier runs are reused without an LLM
call.

Usage
-----
    python 2_harmonise/harmonise.py motel-db/unmapped_entity/unmapped_entities_dac.yaml
    python 2_harmonise/harmonise.py motel-db/unmapped_carrier_data/prices.yaml --no-llm
    python 2_harmonise/harmonise.py motel-db/unmapped_entity/unmapped_entities_dac.yaml --limit 1
    python 2_harmonise/harmonise.py motel-db/unmapped_entity/ --no-llm

Paths may be files or directories; directories are searched for ``*.yaml``
(skipping ``*TEMPLATE*`` files). Files whose records are all mapped already are
skipped.

For each run the script:

1. validates the staging records against ``schema/unmapped_entity_*.yaml``
   and stops before touching the database if any record is invalid,
2. backs up the derived database files to ``motel-db/_backup/``,
3. harmonises the pending records (Claude through Claude Code by default, the
   Claude API with ``--llm-provider anthropic``, a local Ollama model with
   ``--llm-provider ollama``, exact match with ``--no-llm``), appends linked
   entities (``linked_entity`` or ``linked_entity_carrier``), and merges the
   mapping tables,
4. checks the foreign keys and scope maps of the linked records.

The default backend runs ``claude -p`` under your Claude Code login, so it uses
your Claude subscription and needs no API key. The Claude API needs
``ANTHROPIC_API_KEY``; the local model needs a running Ollama server. See
``llm_client.py`` for the provider and model settings.

Results go to ``motel-db/`` in this repository, or to ``$MOTEL_DATA/motel-db``
when MOTEL_DATA is set. A staging file that lies in another motel-db than that is
refused.

Exit status is 1 when a staging file is refused, staging validation fails, or a
created record has a broken reference, 0 otherwise.
"""

import argparse
import importlib.util
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harmonise_helpers as hh  # noqa: E402


def collect_staging_files(targets):
    """Expand files and directories into a sorted list of staging YAML files."""
    files = []
    for target in targets:
        path = Path(target)
        if path.is_dir():
            candidates = sorted(path.glob("*.yaml")) + sorted(path.glob("*.yml"))
            files.extend(p for p in candidates if "TEMPLATE" not in p.stem.upper())
        elif path.exists():
            files.append(path)
        else:
            raise SystemExit(f"No such file or directory: {target}")
    return files


def check_target(files):
    """
    Stop when a staging file belongs to another motel-db than the one written to.

    Results always go to ``hh.DB_DIR``, which MOTEL_DATA redirects to the private
    database. Harmonising this repository's motel-db/unmapped_entity with
    MOTEL_DATA set would add its records to the private database instead.
    """
    target = hh.DB_DIR.resolve()
    for path in files:
        home = next((p for p in Path(path).resolve().parents if p.name == "motel-db"), None)
        if home is not None and home != target:
            raise SystemExit(
                f"{path} belongs to {home}, but this run would write to {target}.\n"
                "Nothing was written. Set MOTEL_DATA to the checkout the staging file is in, "
                "or unset it to work on this repository's motel-db."
            )


def detect_track(path):
    """Return 'technology', 'carrier', or None for an empty staging YAML file."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not data:
        return None
    records = [data] if isinstance(data, dict) else data
    if not isinstance(records, list):
        return None
    tracks = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        has_tech = bool(record.get("technology_name"))
        has_carrier = bool(record.get("carrier_name"))
        if has_tech and not has_carrier:
            tracks.add("technology")
        elif has_carrier and not has_tech:
            tracks.add("carrier")
    if len(tracks) > 1:
        raise SystemExit(
            f"{path}: mixes technology and carrier records in one file; "
            "split them into separate files before harmonising."
        )
    return next(iter(tracks), None)


def validate_staging(files):
    """Run tools/validate_unmapped.py on the staging files; returns its exit status."""
    validator_path = hh.PROJECT_ROOT / "tools" / "validate_unmapped.py"
    spec = importlib.util.spec_from_file_location("validate_unmapped", validator_path)
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    return validator.main([
        *(str(path) for path in files),
        "--schema-dir", str(hh.SCHEMA_DIR),
    ])


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Harmonise staged technology or carrier records into motel-db.",
    )
    parser.add_argument("paths", nargs="+", help="staging YAML files or directories")
    parser.add_argument(
        "--limit", type=int, default=None,
        help="harmonise only the first N pending records of each file (for a trial run)",
    )
    parser.add_argument(
        "--llm-provider", choices=hh.llm_client.PROVIDERS, default=None,
        help="LLM backend: claude_code (Claude via your subscription, the default), "
             "anthropic (Claude API, needs ANTHROPIC_API_KEY), or ollama (local model); "
             "overrides MOTEL_LLM_PROVIDER",
    )
    parser.add_argument(
        "--model", default=None,
        help="model name, e.g. claude-opus-5 or qwen3:14b; overrides MOTEL_LLM_MODEL",
    )
    parser.add_argument(
        "--no-llm", action="store_true",
        help="resolve by exact name match instead of an LLM; needs no API key or server",
    )
    parser.add_argument(
        "--no-backup", action="store_true",
        help="skip the backup of derived files before writing",
    )
    parser.add_argument(
        "--skip-staging-validation", action="store_true",
        help="harmonise even if the staging records fail validation",
    )
    args = parser.parse_args(argv)

    if not args.no_llm:
        settings = hh.llm_client.configure(provider=args.llm_provider, model=args.model)
        print(f"LLM: {settings['provider']} ({settings['model']})")

    files = collect_staging_files(args.paths)
    if not files:
        print("No staging files found.")
        return 0
    check_target(files)
    print(f"Database: {hh.DB_DIR}")

    if not args.skip_staging_validation and validate_staging(files) != 0:
        print("\nStaging validation failed; nothing was written to motel-db.")
        return 1

    file_tracks = [(path, detect_track(path)) for path in files]

    if not args.no_backup:
        hh.backup_derived_data()

    created_tech_ids = []
    created_carrier_ids = []
    cdh = None
    for path, track in file_tracks:
        if track is None:
            print(f"\n=== {hh._relative_to_root(path)} (empty, skipped) ===")
            continue
        print(f"\n=== {hh._relative_to_root(path)} [{track}] ===")
        if track == "carrier":
            if cdh is None:
                import carrier_data_helpers as cdh  # noqa: E402
            result = cdh.run_carrier_data_harmonisation(
                path,
                use_llm=not args.no_llm,
                test_limit=args.limit,
            )
            created_carrier_ids.extend(
                rec[cdh.CARRIER_DATA_ID_FIELD] for rec in result["linked_entity_carrier"]
            )
        else:
            result = hh.run_harmonisation(
                path,
                use_llm=not args.no_llm,
                test_limit=args.limit,
                create_backup=False,
            )
            created_tech_ids.extend(le["linked_entity_id"] for le in result["linked_entities"])

    if not created_tech_ids and not created_carrier_ids:
        print("\nNo new linked records were created.")
        return 0

    problems = []
    if created_tech_ids:
        print(f"\nCreated {len(created_tech_ids)} linked entities: {created_tech_ids[0]} .. {created_tech_ids[-1]}")
        problems.extend(hh.validate_linked_entities(linked_entity_ids=created_tech_ids))
    if created_carrier_ids:
        print(f"\nCreated {len(created_carrier_ids)} linked carrier entities: {created_carrier_ids[0]} .. {created_carrier_ids[-1]}")
        problems.extend(cdh.validate_linked_entity_carrier())

    if problems:
        print(f"Validation found {len(problems)} problem(s) in the new records:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("Validation: every reference in the new records resolves.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
