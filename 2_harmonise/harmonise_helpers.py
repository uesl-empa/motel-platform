"""
harmonise_helpers.py
Helper functions for the data harmonisation pipeline.

Covers:
- Entity config and registry I/O
- LLM-based field filling and schema validation (Claude by default, or a local
  Ollama model; see llm_client.py)
- Entity resolution (known alias → exact → LLM → create), or exact-only
  resolution when use_llm=False
- Attribute and scope controlled-vocabulary resolution
- Candidate collection from unmapped entities
- Incremental runs: registries, mapping tables, and IDs from earlier runs are
  kept, so a new source can be added to a populated database
- Linked entity validation and audit report generation
- Reset / clean-up of all derived (non-source) data files
"""

import ast
import csv
import datetime
import importlib.util
import json
import os
import re
import shutil
import time
from pathlib import Path

import yaml

import llm_client

# ---------------------------------------------------------------------------
# Version and paths
# ---------------------------------------------------------------------------
HARMONISATION_VERSION = "1.1.0"

# Paths are anchored to the repository root rather than the working directory,
# so the helpers behave the same from the notebook, the CLI, or a test.
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def database_dir(project_root: Path = PROJECT_ROOT) -> Path:
    """
    Return the motel-db this run reads and writes.

    The public repository carries only the public release of motel-db. The full
    database lives in the private motel-data repository; set MOTEL_DATA to a
    checkout of it to harmonise against the full data.
    """
    data_root = os.environ.get("MOTEL_DATA", "").strip()
    if not data_root:
        return project_root / "motel-db"
    path = Path(data_root).expanduser().resolve() / "motel-db"
    if not path.is_dir():
        raise FileNotFoundError(f"MOTEL_DATA is set, but {path} does not exist.")
    return path


DB_DIR = database_dir()
SCHEMA_DIR = PROJECT_ROOT / "schema"
LOG_DIR = DB_DIR / "log"
BACKUP_DIR = DB_DIR / "_backup"
UNMAPPED_DIR = DB_DIR / "unmapped_entity"
DEFAULT_UNMAPPED_PATH = UNMAPPED_DIR / "unmapped_entities_refuel.yaml"


def find_project_root(start: Path | None = None) -> Path:
    """Find the repository root from any path inside motel-platform."""
    start = (start or Path.cwd()).resolve()
    for candidate in [start, *start.parents]:
        if (candidate / "2_harmonise").is_dir() and (candidate / "schema").is_dir():
            return candidate
    raise FileNotFoundError(
        "Could not locate the repository root. Start the notebook from inside motel-platform."
    )


def get_harmonisation_paths(project_root: Path | None = None) -> dict[str, Path]:
    """Return the main repository paths used by the harmonisation workflow."""
    root = (project_root or find_project_root()).resolve()
    db = database_dir(root)
    return {
        "project_root": root,
        "schema_dir": root / "schema",
        "database_dir": db,
        "unmapped_path": db / "unmapped_entity" / "unmapped_entities_refuel.yaml",
        "linked_entity_path": db / "linked_entity" / "linked_entity.yaml",
        "unmapped_carrier_data_path": db / "unmapped_carrier_data" / "unmapped_carrier_data.yaml",
        "linked_entity_carrier_path": db / "linked_entity_carrier" / "linked_entity_carrier.yaml",
        "mapping_dir": db / "mapping",
        "notebook_path": root / "2_harmonise" / "2_data_harmonisation.ipynb",
    }


def load_all_csv_data(directory=DB_DIR):
    """Recursively load CSV files under motel-db for notebook inspection."""
    import pandas as pd

    all_csv_data = {}
    for path in sorted(Path(directory).rglob("*.csv")):
        try:
            all_csv_data[path.stem] = pd.read_csv(path)
        except Exception as exc:
            print(f"Error reading {path}: {exc}")
    return all_csv_data


def prepare_harmonisation_inputs(
    unmapped_path,
    test_limit=None,
    set_all_unmapped_to_pending=False,
):
    """Load staged unmapped entities, optionally reset status, and apply a test slice."""
    unmapped_path = Path(unmapped_path)
    if set_all_unmapped_to_pending:
        all_unmapped_entities, _, _ = load_pending_unmapped(unmapped_path)
        print("Setting all staged entities to 'to_be_mapped' status...")
        mark_all_unmapped_entities_pending(unmapped_path, all_unmapped_entities)

    all_unmapped_entities, ue, ue_indices = load_pending_unmapped(unmapped_path)
    if test_limit is not None:
        ue = ue[:test_limit]
        ue_indices = ue_indices[:test_limit]

    return {
        "all_unmapped_entities": all_unmapped_entities,
        "ue": ue,
        "ue_indices": ue_indices,
    }


def start_harmonisation_run(
    paths, all_schemas, all_unmapped_entities, ue, test_limit=None, use_llm=True,
):
    """Start timing and logging for one harmonisation notebook run."""
    harmonisation_started = time.perf_counter()
    llm_client.reset_usage()
    harmonisation_log = start_harmonisation_log(settings={
        "unmapped_path": str(Path(paths["unmapped_path"]).resolve()),
        "schema_path": str(Path(paths["schema_dir"]).resolve()),
        "database_path": str(Path(paths["database_dir"]).resolve()),
        "linked_entity_path": str(Path(paths["linked_entity_path"]).resolve()),
        "mapping_path": str(Path(paths["mapping_dir"]).resolve()),
        "loaded_schema_count": len(all_schemas),
        "entity_registry_paths": {
            entity_type: str(Path(config["path"]).resolve())
            for entity_type, config in ENTITY_CONFIG.items()
        },
        "use_llm": use_llm,
        "llm": llm_client.settings() if use_llm else None,
        "harmonisation_version": HARMONISATION_VERSION,
        "test_limit": test_limit,
        "staged_entities": len(all_unmapped_entities),
        "entities_selected": len(ue),
    })
    return harmonisation_started, harmonisation_log


def apply_setup_controls(
    harmonisation_log,
    create_motel_db_backup=False,
    reset_motel_db_outputs=False,
):
    """Apply optional backup/reset controls and log the result."""
    setup_started = time.perf_counter()
    setup_actions = []

    if create_motel_db_backup:
        backup_derived_data()
        setup_actions.append("backup")
    else:
        print("Skipping motel-db backup.")

    if reset_motel_db_outputs:
        reset_derived_data()
        setup_actions.append("reset")
    else:
        print("Skipping motel-db cleanup/reset.")

    log_harmonisation_event(
        harmonisation_log,
        "setup",
        "setup_controls_applied",
        duration_seconds=round(time.perf_counter() - setup_started, 3),
        actions=setup_actions,
        create_motel_db_backup=create_motel_db_backup,
        reset_motel_db_outputs=reset_motel_db_outputs,
    )
    return setup_actions


def start_harmonisation_log(settings=None, log_dir=LOG_DIR):
    """Create a timestamped JSON-lines log for one harmonisation run."""
    started_at = datetime.datetime.now().astimezone()
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"harmonisation_{started_at.strftime('%Y%m%d_%H%M%S')}.log"
    suffix = 1
    while log_path.exists():
        log_path = log_dir / (
            f"harmonisation_{started_at.strftime('%Y%m%d_%H%M%S')}_{suffix:02d}.log"
        )
        suffix += 1

    log_harmonisation_event(
        log_path,
        "run",
        "started",
        harmonisation_version=HARMONISATION_VERSION,
        settings=settings or {},
    )
    return log_path


def log_harmonisation_event(log_path, step, action, **details):
    """Append one timestamped event to a harmonisation JSON-lines log."""
    event = {
        "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "step": step,
        "action": action,
        **details,
    }
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")

# ---------------------------------------------------------------------------
# Entity configuration
# ---------------------------------------------------------------------------
ENTITY_CONFIG = {
    "technology": {
        "path": DB_DIR / "secondary" / "technology.csv",
        "id_field": "tech_id", "prefix": "TECH", "name_field": "technology_name",
        "cols": [
            "tech_id",
            "technology_name",
            "technology_description",
            "technology_variant",
            "main_process",
            "main_operation_unit",
            "ontology_iri",
            "note",
        ],
        "schema_key": "technology.yaml",
    },
    "process": {
        "path": DB_DIR / "secondary" / "process.csv",
        "id_field": "process_id", "prefix": "PROC", "name_field": "process_name",
        "cols": [
            "process_id",
            "process_name",
            "process_description",
            "process_type",
            "process_category",
            "main_sector",
            "feedstocks",
            "products",
        ],
        "schema_key": "process.yaml",
    },
    "source": {
        "path": DB_DIR / "secondary" / "source.csv",
        "id_field": "source_id", "prefix": "SRC", "name_field": "source_name",
        "cols": [
            "source_id",
            "source_name",
            "source_description",
            "source_type",
            "link",
            "access_date",
            "confidence_level",
            "assessment_method",
            "reference_year",
            "source_licence",
            "redistribution_permitted",
            "note",
        ],
        "schema_key": "source.yaml",
    },
    "carrier": {
        "path": DB_DIR / "controlled_vocabulary" / "carrier.csv",
        "id_field": "carrier_id", "prefix": "CAR", "name_field": "carrier_name",
        "cols": [
            "carrier_id",
            "carrier_name",
            "carrier_description",
            "carrier_type",
            "carrier_category",
            "carrier_reference",
            "note",
        ],
        "schema_key": "carrier.yaml",
    },
}

PROCESS_LLM_FIELDS = [
    "process_description",
    "process_type",
    "process_category",
    "main_sector",
    "feedstocks",
    "products",
]

SCOPE_CONFIG = {
    "geographic_scope": DB_DIR / "controlled_vocabulary" / "geographic_scope.csv",
    "temporal_scope":   DB_DIR / "controlled_vocabulary" / "temporal_scope.csv",
    "capacity_scope":   DB_DIR / "controlled_vocabulary" / "capacity_scope.csv",
    "system_boundary":  DB_DIR / "controlled_vocabulary" / "system_boundary.csv",
}

ATTR_PATH = DB_DIR / "controlled_vocabulary" / "attribute.csv"
# All properties from attribute.yaml (required + optional)
ATTR_COLS = [
    "attribute_id",
    "attribute_name",
    "attribute_description",
    "unit",
    "data_format",
    "ontology_iri",
    "applies_to",
    "note",
]

LE_PATH = DB_DIR / "linked_entity" / "linked_entity.yaml"
# linked_entity uses YAML (not CSV) because its schema is deeply nested —
# sources, balancing, and values are arrays/objects that don't flatten cleanly into columns.

# Carrier-bound track: modelling data that belongs to an energy carrier rather than
# to a technology (energy prices, emission intensities, availability). Same shape as
# the technology-bound track, so it reuses the carrier, source, attribute, and scope
# registries. See carrier_data_helpers.py for the pipeline itself.
LEC_PATH = DB_DIR / "linked_entity_carrier" / "linked_entity_carrier.yaml"
DEFAULT_UNMAPPED_CARRIER_DATA_PATH = (
    DB_DIR / "unmapped_carrier_data" / "unmapped_carrier_data.yaml"
)

MAPPING_DIR = DB_DIR / "mapping"
PROVENANCE_PATH = MAPPING_DIR / "unmapped_to_linked.csv"
PROVENANCE_COLS = [
    "staging_file", "unmapped_index", "technology_name",
    "linked_entity_id", "tech_id", "process_id",
    "geographic_scope", "temporal_scope", "capacity_scope", "system_boundary",
    "source_ids", "date_mapped",
]
UNMAPPED_STATUS_PENDING = "to_be_mapped"
UNMAPPED_STATUS_MAPPED = "mapped"

# Resolution statuses. "known" means the original name was already resolved in
# an earlier run and its mapping-table entry was reused without calling the LLM.
ENTITY_STATUSES = ("known", "exact", "llm", "created")
VOCABULARY_STATUSES = ("known", "existing", "created")
BALANCING_PSEUDO_ATTRIBUTES = ("ratios_in", "ratios_out")

# Token prefixes used when a scope value has to be created without the LLM.
SCOPE_TOKEN_PREFIX = {
    "geographic_scope": "GEO",
    "temporal_scope": "TIME",
    "capacity_scope": "CAP",
    "system_boundary": "BOUND",
}

# Deterministic mode reads the unit from a note written as "Unit: EUR/kWh" or
# "Unit EUR/kWh". Only the first token is taken, matching the single-token unit
# convention used throughout the attribute controlled vocabulary.
_UNIT_IN_NOTES = re.compile(r"\bunits?\s*[:=]?\s+(\S+)", re.IGNORECASE)

SUPPLEMENTARY_PATHS = [
    DB_DIR / "supplementary" / "contributor.csv",
    DB_DIR / "supplementary" / "review.csv",
]

# Flat-schema files: path -> schema filename.
# These schemas have only scalar top-level properties so columns can be derived
# directly from schema["properties"].keys(). linked_entity is excluded (nested schema).
FLAT_FILE_SCHEMA_MAP = {
    # Controlled vocabulary
    ATTR_PATH: "attribute.yaml",
    **{p: f"{st}.yaml" for st, p in SCOPE_CONFIG.items()},
    # Entity registries
    **{cfg["path"]: cfg["schema_key"] for cfg in ENTITY_CONFIG.values()},
}

# ---------------------------------------------------------------------------
# Schema loader
# ---------------------------------------------------------------------------
def load_all_schemas(base_dir=SCHEMA_DIR):
    """Recursively load all YAML schema files into a {filename: schema} dict."""
    schemas = {}
    for p in Path(base_dir).rglob("*.yaml"):
        with open(p, encoding="utf-8") as f:
            schemas[p.name] = yaml.safe_load(f)
    return schemas


def load_pending_unmapped(path):
    """
    Load a staging YAML file and select entities that still need harmonisation.

    Records created before mapping_status was introduced are treated as pending
    for backward compatibility.

    Returns:
        tuple[list[dict], list[dict], list[int]]: Full document, pending records,
        and their indices in the full document.
    """
    path = Path(path)
    with open(path, encoding="utf-8") as f:
        all_entities = yaml.safe_load(f) or []

    def get_mapping_status(entity):
        record = entity.get("harmonisation_record") or {}
        return record.get(
            "mapping_status",
            entity.get("mapping_status", UNMAPPED_STATUS_PENDING),
        )

    pending_indices = [
        i for i, entity in enumerate(all_entities)
        if get_mapping_status(entity) != UNMAPPED_STATUS_MAPPED
    ]
    pending_entities = [all_entities[i] for i in pending_indices]
    return all_entities, pending_entities, pending_indices


def mark_unmapped_entities_mapped(
    path, all_entities, source_indices, linked_entities, date_mapped,
    id_field="linked_entity_id",
):
    """
    Mark successfully harmonised staging records as mapped and save atomically.

    The status file is updated only after the caller has successfully written
    the linked entities.

    Args:
        id_field (str): Key holding the new record ID, both in the linked records
            and in the staging harmonisation_record. Carrier-bound staging files
            use "linked_entity_carrier_id".
    """
    if len(source_indices) != len(linked_entities):
        raise ValueError(
            "Cannot update mapping status: source and linked entity counts differ"
        )

    for source_index, linked_entity in zip(source_indices, linked_entities):
        entity = all_entities[source_index]
        record = dict(entity.get("harmonisation_record") or {})
        record["mapping_status"] = UNMAPPED_STATUS_MAPPED
        record[id_field] = linked_entity[id_field]
        record["date_mapped"] = str(date_mapped)
        entity["harmonisation_record"] = record
        entity.pop("mapping_status", None)
        entity.pop(id_field, None)
        entity.pop("date_mapped", None)

    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with open(temporary, "w", encoding="utf-8") as f:
        yaml.safe_dump(
            all_entities,
            f,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
    temporary.replace(path)


def mark_all_unmapped_entities_pending(path, all_entities):
    """
    Reset all staging records to pending and remove prior harmonisation outputs.

    This is useful when re-running the harmonisation pipeline from scratch on
    an existing staging YAML that has already been marked as mapped.
    """
    for entity in all_entities:
        record = dict(entity.get("harmonisation_record") or {})
        record["mapping_status"] = UNMAPPED_STATUS_PENDING
        record.pop("linked_entity_id", None)
        record.pop("linked_entity_carrier_id", None)
        record.pop("date_mapped", None)
        entity["harmonisation_record"] = record
        entity.pop("mapping_status", None)
        entity.pop("linked_entity_id", None)
        entity.pop("linked_entity_carrier_id", None)
        entity.pop("date_mapped", None)

    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with open(temporary, "w", encoding="utf-8") as f:
        yaml.safe_dump(
            all_entities,
            f,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
    temporary.replace(path)

# ---------------------------------------------------------------------------
# Registry I/O
# ---------------------------------------------------------------------------
def load_registry(entity_type):
    """
    Load all rows from the CSV registry for the given entity type.

    Args:
        entity_type (str): Key in ENTITY_CONFIG (e.g. "technology").

    Returns:
        list[dict]: Rows as dicts; empty list if the file does not exist.
    """
    path = ENTITY_CONFIG[entity_type]["path"]
    if not Path(path).exists():
        return []
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def append_row(entity_type, row):
    """
    Append one row to the CSV for the given entity type, creating the file if needed.

    A file written before a column was added is rewritten with all columns, so
    that the new row does not end up under the wrong headers.

    Args:
        entity_type (str): Key in ENTITY_CONFIG.
        row (dict): Values keyed by column name.
    """
    cfg = ENTITY_CONFIG[entity_type]
    Path(cfg["path"]).parent.mkdir(parents=True, exist_ok=True)
    file_exists = Path(cfg["path"]).exists()
    if file_exists:
        with open(cfg["path"], encoding="utf-8-sig", newline="") as f:
            header = next(csv.reader(f), [])
        if header != cfg["cols"]:
            save_registry(entity_type, [*load_registry(entity_type), row])
            return
    with open(cfg["path"], "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=cfg["cols"])
        if not file_exists:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in cfg["cols"]})


def save_registry(entity_type, rows):
    """Rewrite a registry CSV after enriching existing rows with new metadata."""
    cfg = ENTITY_CONFIG[entity_type]
    path = Path(cfg["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=cfg["cols"])
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in cfg["cols"]})


def load_attr_registry():
    """
    Load the attribute registry as a {attribute_name: attribute_id} dict.

    Returns:
        dict[str, str]: Empty dict if the file does not exist.
    """
    if not Path(ATTR_PATH).exists():
        return {}
    with open(ATTR_PATH, encoding="utf-8-sig", newline="") as f:
        return {
            r["attribute_name"]: r["attribute_id"]
            for r in csv.DictReader(f)
            if r.get("attribute_name")
        }


def _has_value(value):
    """Return True when a candidate field carries real content."""
    if value is None:
        return False
    text = str(value).strip()
    return bool(text) and text.lower() != "nan"


def enrich_registry_row(entity_type, row, candidate):
    """Backfill missing registry fields from a richer candidate record."""
    changed = False
    cfg = ENTITY_CONFIG[entity_type]
    protected = {cfg["id_field"], cfg["name_field"]}

    for key in cfg["cols"]:
        if key in protected:
            continue
        candidate_value = candidate.get(key)
        if not _has_value(candidate_value):
            continue
        if _has_value(row.get(key)):
            continue
        row[key] = candidate_value
        changed = True

    return changed


def _norm(value):
    """Normalise a label for case- and whitespace-insensitive comparison."""
    return " ".join(str(value or "").split()).strip().lower()


def _slug(value, max_length=40):
    """
    Build an uppercase token fragment from a free-text scope value.

    Long values are cut back to the last complete word inside ``max_length`` so
    tokens stay readable instead of ending mid-word.
    """
    cleaned = re.sub(r"[^0-9A-Za-z]+", "_", str(value or "").strip()).strip("_").upper()
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length]
        if "_" in cleaned:
            cleaned = cleaned.rsplit("_", 1)[0]
    return cleaned.strip("_") or "UNSPECIFIED"


def _unit_from_notes(notes):
    """Pull a unit out of an attribute note such as 'Unit: EUR/kWh'."""
    match = _UNIT_IN_NOTES.search(str(notes or ""))
    return match.group(1).strip().rstrip(".,;:|") if match else ""


def _next_free_id(prefix, taken, width=5):
    """Build the next unused sequential ID so appends never reuse an existing key."""
    number = len(taken) + 1
    while f"{prefix}_{number:0{width}d}" in taken:
        number += 1
    return f"{prefix}_{number:0{width}d}"


def _infer_value_type(value):
    """
    Classify a staged value so downstream solvers know how to read it.

    time_index is a scalar, so one attribute entry always holds one value; a
    multi-period series arrives as one entry per period.
    """
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "numeric"
    return "text"


# attribute.yaml data_format for each value type, used when no LLM infers it.
_DATA_FORMAT_BY_VALUE_TYPE = {
    "numeric": "float",
    "boolean": "boolean",
    "array": "array",
    "text": "text",
}


def _relative_to_root(path):
    """
    Return a portable POSIX path for provenance columns and messages.

    Paths under the data root (the folder holding motel-db, which is this
    repository unless MOTEL_DATA points elsewhere) come out as
    ``motel-db/...`` either way, so provenance never records a local path.
    """
    path = Path(path).resolve()
    for root in (DB_DIR.parent.resolve(), PROJECT_ROOT):
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            continue
    return path.as_posix()


# ---------------------------------------------------------------------------
# Mapping tables
# ---------------------------------------------------------------------------
# The mapping tables are the database's memory of how every original name was
# resolved. They are merged, never overwritten, so a run that adds a new source
# keeps the provenance of every earlier run, and a name seen before resolves to
# the same ID again without another LLM call.
def load_mapping_rows(path):
    """Read a mapping CSV; returns an empty list when the file does not exist."""
    path = Path(path)
    if not path.exists():
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def merge_mapping_file(path, fieldnames, rows, key):
    """
    Upsert rows into a mapping CSV keyed by ``key`` and save atomically.

    ``key`` is a column name, or a tuple of them when one column is not unique.

    Rows from earlier runs are kept; a row with the same key is replaced.
    Earlier rows that lack a newer column get an empty value for it.

    Returns:
        int: Number of rows in the merged file.
    """
    path = Path(path)
    key_columns = (key,) if isinstance(key, str) else tuple(key)

    def key_of(row):
        return tuple(str(row.get(column) or "") for column in key_columns)

    merged = {key_of(row): row for row in load_mapping_rows(path)}
    for row in rows:
        merged[key_of(row)] = row

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with open(temporary, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in merged.values():
            writer.writerow({field: row.get(field, "") for field in fieldnames})
    temporary.replace(path)
    return len(merged)


# A source uses one process name ("CCGT") for every fuel, so the name alone does
# not identify a process. It is always looked up together with its carriers.
PROCESS_KEY_COLUMNS = ("original_name", "input_carriers", "output_carriers")


def carrier_list(names):
    """Write carrier names as process_map.csv does: sorted, unique, and separated by '; '."""
    return "; ".join(sorted({str(name).strip() for name in names if _has_value(name)}))


def process_key(entity):
    """
    Return the key a staged record's process is looked up by, or None.

    The key is (process name, input carriers, output carriers), as the source
    writes them. Where a technology is used counts too: a source shows it either
    in the output carrier (heat in buildings, process heat) or, for storage
    without carriers, in the process name.
    """
    name = str((entity.get("technology") or {}).get("process_name") or "").strip()
    if not name:
        return None
    balancing = entity.get("balancing") or {}
    return (name, *(
        carrier_list(flow.get("carrier_name") for flow in balancing.get(side) or [])
        for side in ("inputs", "outputs")
    ))


def load_known_aliases(entity_type):
    """
    Return {original_name: resolved_id} from earlier runs for one registry type.

    Covers the entity registries (technology, process, source, carrier), the
    attribute vocabulary ("attribute"), and the scope vocabularies. Processes are
    keyed by ``process_key`` instead of the name; rows of an older
    process_map.csv, which did not record the carriers, are ignored.
    """
    if entity_type == "process":
        return {
            tuple(row[column] or "" for column in PROCESS_KEY_COLUMNS): row["process_id"]
            for row in load_mapping_rows(MAPPING_DIR / "process_map.csv")
            if row.get("original_name") and row.get("process_id")
            and all(column in row for column in PROCESS_KEY_COLUMNS)
        }
    if entity_type == "attribute":
        path, key, value = MAPPING_DIR / "attribute_map.csv", "original_name", "attribute_id"
    elif entity_type in SCOPE_CONFIG:
        path, key, value = MAPPING_DIR / f"{entity_type}_map.csv", "original_value", "scope_token"
    else:
        path = MAPPING_DIR / f"{entity_type}_map.csv"
        key, value = "original_name", ENTITY_CONFIG[entity_type]["id_field"]
    return {
        row[key]: row[value]
        for row in load_mapping_rows(path)
        if row.get(key) and row.get(value)
    }

# ---------------------------------------------------------------------------
# LLM field filling and schema validation
# ---------------------------------------------------------------------------
def _to_json(value):
    """Serialise record context for a prompt; YAML dates and similar become strings."""
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def _reply_schema(fields, properties):
    """
    Build the structured-output schema for a reply that fills ``fields``.

    Every field is required in the reply, and an empty string means "no basis
    in the context". Fields with an enum in the MOTEL schema are constrained to
    that enum, and array fields come back as arrays of strings.
    """
    reply_properties = {}
    for field in fields:
        spec = properties.get(field, {})
        if spec.get("type") == "array":
            reply_properties[field] = {"type": "array", "items": {"type": "string"}}
        elif "enum" in spec:
            reply_properties[field] = {"type": "string", "enum": [*spec["enum"], ""]}
        else:
            reply_properties[field] = {"type": "string"}
    return {
        "type": "object",
        "properties": reply_properties,
        "required": list(fields),
        "additionalProperties": False,
    }


def build_attribute_llm_context(notes):
    """Add explicit currency guidance for attribute-related LLM calls."""
    notes = str(notes or "").strip()
    if not notes:
        return notes

    currency_match = re.search(
        r"(?:source\s+currency|currency)\s*:\s*([A-Za-z]{3})",
        notes,
        flags=re.IGNORECASE,
    )
    if not currency_match:
        return notes

    currency = currency_match.group(1).upper()
    guidance = (
        f"\n\nCurrency guidance:\n"
        f"- The source currency for this attribute is {currency}.\n"
        f"- If the unit format contains generic 'Currency', interpret it as {currency}.\n"
        f"- Preserve {currency} in the canonical unit and description.\n"
        f"- Do not convert to USD or assume USD unless the source explicitly says so."
    )
    return notes + guidance


def build_process_llm_context(candidate):
    """Assemble rich context for process-field inference."""
    parts = []

    original_name = candidate.get("process_original_name")
    if _has_value(original_name):
        parts.append(f"Original process name: {original_name}")

    process_notes = candidate.get("process_notes")
    if _has_value(process_notes):
        parts.append(f"Process notes: {process_notes}")

    technology_description = candidate.get("technology_description")
    if _has_value(technology_description):
        parts.append(f"Related technology description: {technology_description}")

    technology_category = candidate.get("technology_category")
    if _has_value(technology_category):
        parts.append(f"Related technology category: {technology_category}")

    raw_inputs = candidate.get("raw_input_carriers")
    if raw_inputs:
        parts.append(
            "Inputs from unmapped balancing data: "
            + ", ".join(str(x) for x in raw_inputs if _has_value(x))
        )

    raw_outputs = candidate.get("raw_output_carriers")
    if raw_outputs:
        parts.append(
            "Outputs from unmapped balancing data: "
            + ", ".join(str(x) for x in raw_outputs if _has_value(x))
        )

    parts.append(
        "When filling feedstocks and products, use the raw carrier names from the unmapped balancing data."
    )
    parts.append(
        "Do not invent carrier IDs at this stage; preserve human-readable carrier names."
    )
    return "\n".join(parts)


def build_technology_llm_context(candidate):
    """Assemble technology description and note context for field inference."""
    parts = []

    technology_description = candidate.get("technology_description")
    if _has_value(technology_description):
        parts.append(f"Technology description: {technology_description}")

    technology_notes = candidate.get("technology_notes")
    if _has_value(technology_notes):
        parts.append(f"Technology notes: {technology_notes}")

    technology_type = candidate.get("technology_type")
    if _has_value(technology_type):
        parts.append(f"Technology type: {technology_type}")

    technology_category = candidate.get("technology_category")
    if _has_value(technology_category):
        parts.append(f"Technology category: {technology_category}")

    process_name = candidate.get("process_name")
    if _has_value(process_name):
        parts.append(f"Related process name: {process_name}")

    parts.append(
        "Use the technology description as the primary source for technology_description."
    )
    parts.append(
        "Use the notes as supportive context when inferring variant, operation unit, or other missing fields."
    )
    return "\n".join(parts)


def build_carrier_llm_context(candidate):
    """Assemble carrier notes and usage context for carrier-field inference."""
    parts = []

    carrier_notes = candidate.get("note") or candidate.get("carrier_notes")
    if _has_value(carrier_notes):
        parts.append(f"Carrier notes: {carrier_notes}")

    raw_roles = candidate.get("carrier_roles")
    if raw_roles:
        parts.append(
            "Observed carrier roles in balancing data: "
            + ", ".join(str(x) for x in raw_roles if _has_value(x))
        )

    parts.append(
        "Use the carrier notes to infer carrier_description, carrier_type, and carrier_category."
    )
    parts.append(
        "Prefer the source wording when the notes explicitly describe the carrier."
    )
    return "\n".join(parts)


def build_source_llm_context(candidate):
    """Assemble source notes and locator context for source-field inference."""
    parts = []

    source_description = candidate.get("source_description")
    if _has_value(source_description):
        parts.append(f"Source description: {source_description}")

    source_note = candidate.get("note")
    if _has_value(source_note):
        parts.append(f"Source notes: {source_note}")

    source_type = candidate.get("source_type")
    if _has_value(source_type):
        parts.append(f"Source type: {source_type}")

    link = candidate.get("link")
    if _has_value(link):
        parts.append(f"Source link: {link}")

    parts.append(
        "Use the source notes as general supporting context for source_description, source_type, and note."
    )
    return "\n".join(parts)


def llm_fill_fields(row, schema, extra_context="", target_fields=None):
    """
    Fill missing required fields in `row` using the LLM and the schema definition.

    Only fields that are empty in `row` and listed in `schema["required"]` are
    sent to the LLM. Existing non-empty values are never overwritten.

    Args:
        row (dict): Current field values for the entity being created.
        schema (dict): JSON Schema with "required" and "properties".
        extra_context (str): Additional free-text context (e.g. attribute notes)
            to help the LLM infer values.
        target_fields (list[str] | None): Fields to fill; defaults to the
            schema's required fields.

    Returns:
        dict: The row with missing required fields populated where possible.
    """
    if target_fields is None:
        target_fields = schema.get("required", [])
    missing = [f for f in target_fields if not str(row.get(f, "")).strip()]
    if not missing:
        return row

    props = schema.get("properties", {})
    field_hints = {f: props[f].get("description", "") for f in missing if f in props}

    prompt = (
        f"Fill in the missing fields for a new database row.\n\n"
        f"Known values:\n{_to_json({k: v for k, v in row.items() if v})}\n\n"
        + (f"Additional context:\n{extra_context}\n\n" if extra_context else "")
        + f"Missing fields and what each one means:\n{_to_json(field_hints)}\n\n"
        "Base every value on the known values and context. Use an empty string "
        "for a field only when the context gives no basis for a value."
    )
    try:
        filled = llm_client.ask_json(
            system=(
                "You are a data curator for MOTEL, an open database of energy "
                "technology data for energy system models."
            ),
            prompt=prompt,
            schema=_reply_schema(missing, props),
        )
    except llm_client.LLMError as exc:
        print(f"  [WARN] LLM field fill skipped: {exc}")
        return row

    for f in missing:
        if f in filled and filled[f] and not str(row.get(f, "")).strip():
            row[f] = filled[f]
    return row


def validate_row(row, schema, label=""):
    """
    Print a warning for any schema-required field still empty after filling.

    Args:
        row (dict): The entity row to validate.
        schema (dict): JSON Schema with a "required" list.
        label (str): Human-readable identifier shown in the warning.
    """
    required = schema.get("required", [])
    missing = [f for f in required if not str(row.get(f, "")).strip()]
    if missing:
        print(f"  [WARN] {label} — missing required fields after fill: {missing}")


def _name_matches_schema_guideline(entity_type, proposed_name):
    """Apply lightweight checks when the schema uses prose instead of a pattern."""
    proposed_name = str(proposed_name or "").strip()
    if not proposed_name:
        return False, "name is empty"
    if entity_type in {"attribute", "carrier", "technology", "source"}:
        if "_" in proposed_name:
            return False, f"{entity_type} name must not contain underscores"
        if proposed_name[:1] != proposed_name[:1].upper():
            return False, f"{entity_type} name must start with a capital letter"
    return True, ""


def llm_name_from_schema(entity_type, candidate, schema, extra_context="", reference=""):
    """
    Ask the LLM to name an entity using its schema guideline.

    Args:
        reference (str): A listing of the existing vocabulary, so the LLM can
            return an existing name when the candidate means the same thing.
            It is sent as stable context (cached by the Claude API backend).
    """
    if entity_type == "attribute":
        name_field = "attribute_name"
    elif entity_type in SCOPE_CONFIG:
        name_field = entity_type
    else:
        cfg = ENTITY_CONFIG[entity_type]
        name_field = cfg["name_field"]
    original_name = str(candidate.get(name_field, "")).strip()
    if not original_name:
        return original_name

    field_schema = schema.get("properties", {}).get(name_field, {})
    prompt = (
        f"Create the canonical {name_field} for this {entity_type} record.\n\n"
        f"Candidate record:\n{_to_json(candidate)}\n\n"
        f"Schema guideline for {name_field}:\n{_to_json(field_schema)}\n\n"
        "Infer a clear, meaningful name from the candidate information. "
        "Do not merely perform a mechanical character replacement."
    )
    if extra_context:
        prompt += f"\n\nAdditional context:\n{extra_context}"
    reply_schema = {
        "type": "object",
        "properties": {name_field: {"type": "string"}},
        "required": [name_field],
        "additionalProperties": False,
    }
    # Structured outputs do not enforce pattern or length constraints, so the
    # proposal is checked here and sent back once with the reason it failed.
    pattern = field_schema.get("pattern")
    min_length = field_schema.get("minLength")
    max_length = field_schema.get("maxLength")

    feedback = ""
    for attempt in range(2):
        result = llm_client.ask_json(
            system=(
                "You are a naming curator for MOTEL, an open database of energy "
                "technology data. Follow the supplied schema guideline exactly."
            ),
            prompt=prompt + feedback,
            schema=reply_schema,
            context=reference,
        )
        proposed_name = str(result.get(name_field, "")).strip()
        try:
            if not proposed_name:
                raise ValueError(f"LLM omitted {name_field}")
            if min_length is not None and len(proposed_name) < min_length:
                raise ValueError(
                    f"LLM name {proposed_name!r} is shorter than minLength {min_length}"
                )
            if max_length is not None and len(proposed_name) > max_length:
                raise ValueError(
                    f"LLM name {proposed_name!r} exceeds maxLength {max_length}"
                )
            if pattern and re.fullmatch(pattern, proposed_name) is None:
                raise ValueError(
                    f"LLM name {proposed_name!r} does not match schema pattern {pattern!r}"
                )
            if not pattern:
                is_valid, message = _name_matches_schema_guideline(entity_type, proposed_name)
                if not is_valid:
                    raise ValueError(message)
            return proposed_name
        except ValueError as exc:
            if attempt == 1:
                raise ValueError(
                    f"Could not generate a schema-compliant {name_field} "
                    f"for {original_name!r}"
                ) from exc
            feedback = (
                f"\n\nA previous proposal, {proposed_name!r}, was rejected: {exc}. "
                "Propose a name that satisfies the guideline."
            )


# ---------------------------------------------------------------------------
# Entity resolver
# ---------------------------------------------------------------------------
def _carrier_ids(names):
    """Resolve carrier names through carrier_map.csv; unknown ones stay as text."""
    known = load_known_aliases("carrier")
    return {known.get(str(name).strip(), _norm(name)) for name in names if _has_value(name)}


def _as_list(value):
    """Read a list that a registry CSV stores as text, for example "['CH4']"."""
    if isinstance(value, str):
        try:
            value = ast.literal_eval(value)
        except (SyntaxError, ValueError):
            value = []
    return list(value) if isinstance(value, (list, tuple)) else []


def carriers_agree(entity_type, candidate, row):
    """
    Compare the carriers of a candidate process or technology with a registry row.

    Names and models cannot tell a hydrogen plant from a methane plant reliably;
    the carriers can. A technology is compared through its main process.

    Returns:
        bool | None: True for the same inputs and outputs, False for different
            ones, None when either side lists no carriers.
    """
    if entity_type == "technology":
        row = next((process for process in load_registry("process")
                    if process.get("process_id") == row.get("main_process")), {})
    pairs = [
        (_carrier_ids(candidate.get("raw_input_carriers") or []), _carrier_ids(_as_list(row.get("feedstocks")))),
        (_carrier_ids(candidate.get("raw_output_carriers") or []), _carrier_ids(_as_list(row.get("products")))),
    ]
    if not all(ours and theirs for ours, theirs in pairs):
        return None
    return all(ours == theirs for ours, theirs in pairs)


def _name_with_carriers(candidate, name):
    """Tell apart two processes that would get the same name: 'CCGT (H2 to El13)'."""
    return (f"{name} ({', '.join(candidate.get('raw_input_carriers') or ['?'])} to "
            f"{', '.join(candidate.get('raw_output_carriers') or ['?'])})")


def resolve_entity(
    entity_type,
    candidate,
    registry,
    all_schemas,
    skip_llm_match=False,
    use_llm=True,
    aliases=None,
):
    """
    Resolve a candidate entity against the registry.

    Order: known alias -> exact name -> LLM match -> create. With
    ``use_llm=False`` the LLM steps are skipped and the candidate resolves by
    exact name or is created as given.

    A process or technology is only matched to an existing row whose inputs and
    outputs do not contradict it. The LLM may propose a match, but it needs the
    same inputs and outputs on both sides; otherwise a new row is created and the
    proposal is printed, so that a person can decide.

    On creation, missing required fields are filled via the schema and LLM, then
    the row is validated before being written to the CSV.

    Args:
        entity_type (str): Key in ENTITY_CONFIG.
        candidate (dict): Candidate entity fields.
        registry (list[dict]): In-memory registry rows; mutated when a new row is created.
        all_schemas (dict): Loaded schema definitions keyed by filename.
        skip_llm_match (bool): When True, bypass semantic LLM matching and fall
            through to creation if no exact name match exists.
        use_llm (bool): Use the LLM for naming, field filling, and matching.
        aliases (dict | None): {original_name: id} from earlier runs, as
            returned by ``load_known_aliases``; for a process the key is its
            ``process_key``. A listed candidate resolves to that ID without
            calling the LLM.

    Returns:
        tuple[str, str]: (resolved_id, status) where status is "known",
            "exact", "llm", or "created".
    """
    cfg = ENTITY_CONFIG[entity_type]
    id_field, name_field = cfg["id_field"], cfg["name_field"]
    schema = all_schemas.get(cfg.get("schema_key"), {})
    candidate = dict(candidate)

    alias = str(candidate.get(name_field, "")).strip()
    if entity_type == "process":
        alias = (alias, carrier_list(candidate.get("raw_input_carriers") or []),
                 carrier_list(candidate.get("raw_output_carriers") or []))
        # What goes in and out is in the staged record; the LLM has nothing to add.
        for field, raw in (("feedstocks", "raw_input_carriers"), ("products", "raw_output_carriers")):
            if candidate.get(raw):
                candidate[field] = list(candidate[raw])
    known_id = (aliases or {}).get(alias)
    known_row = next(
        (row for row in registry if known_id and row.get(id_field) == known_id), None
    )
    if known_row is not None:
        if enrich_registry_row(entity_type, known_row, candidate):
            save_registry(entity_type, registry)
        return known_id, "known"

    if not use_llm:
        return _resolve_entity_exact(entity_type, candidate, registry)

    candidate[name_field] = llm_name_from_schema(entity_type, candidate, schema)
    entity_context = ""
    if entity_type == "technology":
        entity_context = build_technology_llm_context(candidate)
    elif entity_type == "process":
        entity_context = build_process_llm_context(candidate)
    elif entity_type == "carrier":
        entity_context = build_carrier_llm_context(candidate)
    elif entity_type == "source":
        entity_context = build_source_llm_context(candidate)

    if entity_type == "technology" and schema:
        candidate = llm_fill_fields(
            candidate,
            schema,
            extra_context=entity_context,
            target_fields=[
                "technology_description",
                "technology_variant",
                "main_operation_unit",
            ],
        )
    if entity_type == "process" and schema:
        candidate = llm_fill_fields(
            candidate,
            schema,
            extra_context=entity_context,
            target_fields=PROCESS_LLM_FIELDS,
        )
    if entity_type == "carrier" and schema:
        candidate = llm_fill_fields(
            candidate,
            schema,
            extra_context=entity_context,
            target_fields=["carrier_description", "carrier_type", "carrier_category"],
        )
    if entity_type == "source" and schema:
        # source_licence and redistribution_permitted are deliberately absent from
        # this list. A model guessing "CC BY 4.0" for a paywalled article would
        # manufacture a licensing exposure that looks like a checked fact, so those
        # two fields are only ever carried through from what a person recorded.
        # link and access_date are absent for the same reason: asked for them, the
        # model made up URLs (example.com, DOI 10.1234/...) and dates.
        candidate = llm_fill_fields(
            candidate,
            schema,
            extra_context=entity_context,
            target_fields=[
                "source_description",
                "source_type",
                "confidence_level",
                "assessment_method",
                "reference_year",
                "note",
            ],
        )
    compares_carriers = entity_type in ("process", "technology")
    candidate_name = str(candidate.get(name_field, "")).strip().lower()

    for row in registry:
        if str(row.get(name_field, "")).strip().lower() == candidate_name:
            if compares_carriers and carriers_agree(entity_type, candidate, row) is False:
                candidate[name_field] = _name_with_carriers(candidate, candidate[name_field])
                break
            if enrich_registry_row(entity_type, row, candidate):
                save_registry(entity_type, registry)
            return row[id_field], "exact"

    if registry and not skip_llm_match:
        match_id = llm_match_entity(entity_type, candidate, registry)
        match_row = next((row for row in registry if match_id and row.get(id_field) == match_id), None)
        if match_row and compares_carriers and not carriers_agree(entity_type, candidate, match_row):
            print(f"  [CHECK] not merged: {candidate[name_field]!r} and {match_id} "
                  f"({match_row.get(name_field)!r}), proposed by the LLM, do not have the same "
                  "inputs and outputs, or do not list them. If they are the same, map the name "
                  f"to {match_id} in {entity_type}_map.csv")
            match_id = None
        if match_id:
            if enrich_registry_row(entity_type, match_row, candidate):
                save_registry(entity_type, registry)
            return match_id, "llm"

    new_id = _next_free_id(cfg["prefix"], {str(row.get(id_field, "")) for row in registry})
    new_row = {id_field: new_id}
    for key in cfg["cols"]:
        if key == id_field:
            continue
        if key in candidate:
            new_row[key] = candidate[key]
    if schema:
        new_row = llm_fill_fields(new_row, schema, extra_context=entity_context)
        validate_row(new_row, schema, label=f"{entity_type}:{candidate.get(name_field)}")
    append_row(entity_type, new_row)
    registry.append(new_row)
    return new_id, "created"


def llm_match_entity(entity_type, candidate, registry):
    """
    Ask the LLM whether a candidate is the same entity as an existing registry row.

    The registry listing is sent as cached context, so consecutive matches
    against an unchanged registry reuse the prompt cache.

    Returns:
        str | None: The matched row's ID, or None when nothing matches. An ID
            that is not in the registry is rejected rather than trusted.
    """
    id_field = ENTITY_CONFIG[entity_type]["id_field"]
    try:
        decision = llm_client.ask_json(
            system=(
                "You are an entity resolver for MOTEL, an open database of energy "
                f"technology data. You decide whether a candidate {entity_type} is "
                f"the same {entity_type} as a row already in the registry below. "
                "A match means the same real-world entity, not merely a related one."
            ),
            context=f"Registry of existing {entity_type} rows:\n{_to_json(registry)}",
            prompt=(
                f"Candidate:\n{_to_json(candidate)}\n\n"
                f"Is the candidate the same {entity_type} as one of the registry rows? "
                f"If so, set match to true and id to that row's {id_field}. "
                "Otherwise set match to false and id to an empty string."
            ),
            schema={
                "type": "object",
                "properties": {
                    "match": {"type": "boolean"},
                    "id": {"type": "string"},
                },
                "required": ["match", "id"],
                "additionalProperties": False,
            },
        )
    except llm_client.LLMError as exc:
        print(f"  [WARN] LLM entity match skipped: {exc}")
        return None

    if not decision.get("match"):
        return None
    match_id = str(decision.get("id", "")).strip()
    if not any(row.get(id_field) == match_id for row in registry):
        print(
            f"  [WARN] LLM matched {entity_type} to unknown id {match_id!r}; "
            "creating a new row instead"
        )
        return None
    return match_id


def _resolve_entity_exact(entity_type, candidate, registry):
    """
    Resolve a candidate against a registry by exact name, creating a row if absent.

    This is the ``use_llm=False`` counterpart of ``resolve_entity``.

    Returns:
        tuple[str, str]: (resolved_id, status) with status "exact" or "created".
    """
    cfg = ENTITY_CONFIG[entity_type]
    id_field, name_field = cfg["id_field"], cfg["name_field"]
    compares_carriers = entity_type in ("process", "technology")

    for name in (candidate.get(name_field), _name_with_carriers(candidate, candidate.get(name_field))):
        row = next((row for row in registry if _norm(row.get(name_field)) == _norm(name)), None)
        if row is None:
            candidate[name_field] = name
            break
        if not compares_carriers or carriers_agree(entity_type, candidate, row) is not False:
            return row[id_field], "exact"

    new_id = _next_free_id(cfg["prefix"], {str(row.get(id_field, "")) for row in registry})
    new_row = {id_field: new_id}
    for key in cfg["cols"]:
        if key != id_field and _has_value(candidate.get(key)):
            new_row[key] = candidate[key]
    append_row(entity_type, new_row)
    registry.append(new_row)
    return new_id, "created"

# ---------------------------------------------------------------------------
# Attribute and scope helpers
# ---------------------------------------------------------------------------
def ensure_attr(
    name,
    registry,
    notes="",
    attr_schema=None,
    applies_to="",
    use_llm=True,
    aliases=None,
    data_format="float",
):
    """
    Return the attribute ID for the given name, creating a new registry entry if needed.

    The attribute_name itself is first standardised by the LLM using the schema
    guideline. All other schema-required fields start empty so llm_fill_fields
    can extract them from the notes string (which contains column header,
    unit/format, allowed values, and description from the source YAML).

    Args:
        name (str): Attribute name to look up or create.
        registry (dict[str, str]): In-memory {name: id} mapping; mutated on creation.
        notes (str): Raw notes string from the unmapped entity YAML attribute entry.
        attr_schema (dict | None): JSON Schema for the attribute entity.
        applies_to (str): Subject class the metric describes ("technology",
            "carrier", or "both"). Set on newly created rows only.
        use_llm (bool): Standardise the name and fill fields with the LLM.
        aliases (dict[str, str] | None): {original_name: attribute_id} from
            earlier runs; a listed name resolves without calling the LLM.
        data_format (str): Format recorded on rows created with use_llm=False;
            the LLM infers it otherwise.

    Returns:
        tuple[str, str, str]: (attribute_id, canonical_name, status) where
            status is "known", "existing", or "created".
    """
    known_id = (aliases or {}).get(name)
    known_name = next((n for n, i in registry.items() if known_id and i == known_id), None)
    if known_name is not None:
        return known_id, known_name, "known"

    if not use_llm:
        return _ensure_attr_exact(
            name, registry, notes=notes, applies_to=applies_to, data_format=data_format
        )

    attr_context = build_attribute_llm_context(notes)
    candidate = {"attribute_name": name}
    canonical_name = llm_name_from_schema(
        "attribute",
        candidate,
        attr_schema or {},
        extra_context=attr_context,
        reference=vocabulary_reference("attribute"),
    )
    for existing_name, existing_id in registry.items():
        if _norm(existing_name) == _norm(canonical_name):
            return existing_id, existing_name, "existing"

    new_id = _next_free_id("ATTR", set(registry.values()))
    new_row = {
        "attribute_id":          new_id,
        "attribute_name":        canonical_name,
        "attribute_description": "",
        "unit":                  "",
        "data_format":           "",
        "applies_to":            applies_to,
    }
    if attr_schema:
        new_row = llm_fill_fields(new_row, attr_schema, extra_context=attr_context)
        validate_row(new_row, attr_schema, label=f"attribute:{canonical_name}")

    registry[canonical_name] = new_id
    Path(ATTR_PATH).parent.mkdir(parents=True, exist_ok=True)
    file_exists = Path(ATTR_PATH).exists()
    with open(ATTR_PATH, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=ATTR_COLS)
        if not file_exists:
            writer.writeheader()
        writer.writerow({k: new_row.get(k, "") for k in ATTR_COLS})
    return new_id, canonical_name, "created"


def _ensure_attr_exact(name, registry, notes="", applies_to="carrier", data_format="float"):
    """
    Resolve an attribute by exact name, creating a registry row if absent.

    This is the ``use_llm=False`` counterpart of ``ensure_attr``.
    The canonical name is taken as given, and the unit is read from the staging
    note when it is written as ``Unit: <unit>``.

    Args:
        name (str): Attribute name from the staging record.
        registry (dict[str, str]): In-memory {name: id} mapping; mutated on creation.
        notes (str): Raw attribute_notes string from the staging record.
        applies_to (str): Subject class recorded on newly created rows.
        data_format (str): data_format recorded on newly created rows.

    Returns:
        tuple[str, str, str]: (attribute_id, canonical_name, status).
    """
    canonical_name = " ".join(str(name).split()).strip()
    for existing_name, existing_id in registry.items():
        if _norm(existing_name) == _norm(canonical_name):
            return existing_id, existing_name, "existing"

    new_id = _next_free_id("ATTR", set(registry.values()))
    new_row = {
        "attribute_id": new_id,
        "attribute_name": canonical_name,
        "attribute_description": str(notes or "").strip(),
        "unit": _unit_from_notes(notes),
        "data_format": data_format,
        "applies_to": applies_to,
    }
    registry[canonical_name] = new_id
    Path(ATTR_PATH).parent.mkdir(parents=True, exist_ok=True)
    file_exists = Path(ATTR_PATH).exists()
    with open(ATTR_PATH, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=ATTR_COLS)
        if not file_exists:
            writer.writeheader()
        writer.writerow({key: new_row.get(key, "") for key in ATTR_COLS})
    return new_id, canonical_name, "created"


def vocabulary_reference(vocabulary, max_description=160):
    """
    List an existing controlled vocabulary for a naming prompt.

    Attributes and scope values have no separate matching step, so the naming
    call is where reuse happens: shown the existing entries, the LLM can return
    an existing name, which then resolves as "existing" instead of creating a
    near-duplicate such as GEO_GLOBAL next to GEO_GLO.

    Args:
        vocabulary (str): "attribute" or a key of SCOPE_CONFIG.
    """
    if vocabulary == "attribute":
        path, name_field = ATTR_PATH, "attribute_name"
        detail_fields = ("unit", "attribute_description")
        label = "attribute_name"
    else:
        path, name_field = SCOPE_CONFIG[vocabulary], vocabulary
        detail_fields = (f"{vocabulary}_description",)
        label = f"{vocabulary} token"

    lines = []
    for row in load_mapping_rows(path):
        name = str(row.get(name_field) or "").strip()
        if not name:
            continue
        details = " | ".join(
            str(row.get(field) or "").strip()[:max_description]
            for field in detail_fields
            if str(row.get(field) or "").strip()
        )
        lines.append(f"- {name}" + (f": {details}" if details else ""))
    if not lines:
        return ""
    return (
        f"Existing {vocabulary} vocabulary. If the candidate means the same as one "
        f"of these entries, return that {label} exactly as written; only propose a "
        "new name for something genuinely different.\n" + "\n".join(lines)
    )


def load_scope_tokens(scope_type):
    """Return the set of tokens already in one scope vocabulary CSV."""
    path = Path(SCOPE_CONFIG[scope_type])
    if not path.exists():
        return set()
    with open(path, encoding="utf-8-sig", newline="") as f:
        return {r.get(scope_type, "").strip() for r in csv.DictReader(f)} - {""}


def ensure_scope(
    scope_type,
    value,
    scope_schema=None,
    description_seed="",
    extra_context="",
    use_llm=True,
    aliases=None,
):
    """
    Ensure a schema-guided scope entry exists in the corresponding CSV.

    Args:
        scope_type (str): Key in SCOPE_CONFIG (e.g. "geographic_scope").
        value (str | None): Raw scope description or token from staging data.
        scope_schema (dict | None): JSON Schema for the scope registry entry.
        description_seed (str): Preferred semantic description for this scope value.
        extra_context (str): Additional field-specific context for this scope value.
        use_llm (bool): Generate the canonical token and fields with the LLM.
        aliases (dict[str, str] | None): {original_value: scope_token} from
            earlier runs; a listed value resolves without calling the LLM.

    Returns:
        tuple[str | None, str | None]: (scope_token, status) where status is
            "known", "existing", "created", or None if value was empty.
    """
    if not value:
        return None, None
    raw_value = str(value).strip()
    known_token = (aliases or {}).get(raw_value)
    if known_token and known_token in load_scope_tokens(scope_type):
        return known_token, "known"

    if not use_llm:
        return _ensure_scope_exact(
            scope_type,
            value,
            description_seed=description_seed,
            extra_context=extra_context,
        )

    path  = SCOPE_CONFIG[scope_type]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    desc_field = f"{scope_type}_description"
    seeded_description = description_seed or raw_value
    candidate = {
        scope_type: raw_value,
        desc_field: seeded_description,
    }
    token = llm_name_from_schema(
        scope_type,
        candidate,
        scope_schema or {},
        extra_context="\n".join(part for part in [raw_value, extra_context] if part),
        reference=vocabulary_reference(scope_type),
    )
    if token in load_scope_tokens(scope_type):
        return token, "existing"
    cols       = [scope_type, desc_field, "note"]
    new_row = {
        scope_type: token,
        desc_field: seeded_description,
        "note": extra_context or "",
    }
    if scope_schema:
        fill_context = (
            f"Original scope value: {raw_value}\n"
            f"Generated canonical token: {token}\n"
            f"Pre-filled {desc_field}: {new_row.get(desc_field, '')}\n"
            "If the nomenclature context provides a source or classification "
            "scheme, keep it in the description when it helps define the scope, "
            "and record supporting provenance in the note field."
        )
        if extra_context:
            fill_context += f"\nAdditional context:\n{extra_context}"
        new_row = llm_fill_fields(new_row, scope_schema, extra_context=fill_context)
        validate_row(new_row, scope_schema, label=f"{scope_type}:{token}")
    file_exists = Path(path).exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=cols)
        if not file_exists:
            writer.writeheader()
        writer.writerow({k: new_row.get(k, "") for k in cols})
    return token, "created"


def _ensure_scope_exact(scope_type, value, description_seed="", extra_context=""):
    """
    Resolve a scope value against its CSV by token or description, creating it if absent.

    This is the ``use_llm=False`` counterpart of ``ensure_scope``.
    Staging records that already carry a canonical token (``GEO_CHE``) match it
    directly; free-text values are matched against existing descriptions and
    otherwise become ``<PREFIX>_<SLUG>``.

    Returns:
        tuple[str | None, str | None]: (scope_token, status) or (None, None) when empty.
    """
    if not _has_value(value):
        return None, None

    raw_value = str(value).strip()
    path = Path(SCOPE_CONFIG[scope_type])
    description_field = f"{scope_type}_description"
    seeded_description = description_seed or raw_value

    existing_rows = []
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as f:
            existing_rows = list(csv.DictReader(f))

    for row in existing_rows:
        token = str(row.get(scope_type, "")).strip()
        if _norm(token) == _norm(raw_value):
            return token, "existing"
        if _norm(row.get(description_field)) == _norm(raw_value):
            return token, "existing"

    prefix = SCOPE_TOKEN_PREFIX[scope_type]
    token = raw_value if raw_value.upper().startswith(f"{prefix}_") else f"{prefix}_{_slug(raw_value)}"
    if any(_norm(row.get(scope_type)) == _norm(token) for row in existing_rows):
        return token, "existing"

    cols = [scope_type, description_field, "note"]
    path.parent.mkdir(parents=True, exist_ok=True)
    file_exists = path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=cols)
        if not file_exists:
            writer.writeheader()
        writer.writerow({
            scope_type: token,
            description_field: seeded_description,
            "note": extra_context or "",
        })
    return token, "created"


def get_scope_value(scope: dict, scope_type: str):
    """Return the canonical token if present, otherwise fall back to the raw description."""
    return scope.get(scope_type) or scope.get(f"{scope_type}_description")


def get_scope_note_context(scope: dict, scope_type: str) -> str:
    """Extract field-specific metadata note fragments for one scope property."""
    scope_notes = scope.get("scope_notes")
    if not scope_notes:
        return ""

    property_name = scope_type
    parts = []
    for segment in str(scope_notes).split(" | "):
        segment = segment.strip()
        if segment.startswith(f"{property_name} metadata:"):
            parts.append(segment)
    return " | ".join(parts)

def get_scope_description_context(scope: dict, scope_type: str) -> str:
    """Return the semantic description stored for one scope field."""
    return str(scope.get(f"{scope_type}_description") or "").strip()

# ---------------------------------------------------------------------------
# Candidate collection
# ---------------------------------------------------------------------------
def collect_candidates(unmapped_entities):
    """
    Extract unique entity candidates per type from a list of unmapped entities.

    Deduplication is by name so each unique name is resolved only once. A process
    is one candidate per ``process_key``: the same name with another fuel or
    another product is another process.

    Args:
        unmapped_entities (list[dict]): Unmapped entity dicts from the source YAML.

    Returns:
        dict[str, dict]: {entity_type: {name or process key: candidate_dict}}
    """
    def upsert_candidate(bucket, key, candidate):
        existing = bucket.setdefault(key, {})
        for field, value in candidate.items():
            if isinstance(value, list):
                merged = []
                for item in existing.get(field, []):
                    if item not in merged:
                        merged.append(item)
                for item in value:
                    if item not in merged:
                        merged.append(item)
                if merged:
                    existing[field] = merged
                continue
            if _has_value(value) and not _has_value(existing.get(field)):
                existing[field] = value

    candidates = {et: {} for et in ENTITY_CONFIG}
    for e in unmapped_entities:
        t     = e.get("technology", {})
        tname = e.get("technology_name")
        balancing = e.get("balancing") or {}
        raw_inputs, raw_outputs = (
            [
                item.get("carrier_name")
                for item in balancing.get(side) or []
                if _has_value(item.get("carrier_name"))
            ]
            for side in ("inputs", "outputs")
        )
        if tname:
            upsert_candidate(candidates["technology"], tname, {
                "technology_name":        tname,
                "technology_type":        t.get("technology_type"),
                "technology_category":    t.get("technology_category"),
                "technology_description": t.get("technology_description"),
                "technology_notes":       t.get("technology_notes"),
                "process_name":           t.get("process_name"),
                "raw_input_carriers":     raw_inputs,
                "raw_output_carriers":    raw_outputs,
            })
        pname = t.get("process_name")
        if pname:
            upsert_candidate(candidates["process"], process_key(e), {
                "process_name":         pname,
                "technology_names":     [tname] if tname else [],
                "process_original_name": t.get("process_name"),
                "process_type":         t.get("process_type"),
                "process_category":     t.get("process_category"),
                "process_notes":        t.get("process_notes"),
                "technology_description": t.get("technology_description"),
                "technology_category":  t.get("technology_category"),
                "raw_input_carriers":   raw_inputs,
                "raw_output_carriers":  raw_outputs,
            })
        for src in e.get("sources", []):
            sname = src.get("source_name")
            if sname:
                upsert_candidate(candidates["source"], sname, {
                    "source_name":        sname,
                    "source_description": src.get("source_description"),
                    "source_type":        src.get("source_type"),
                    "link":               src.get("link"),
                    "access_date":        src.get("access_date"),
                    "confidence_level":   src.get("confidence_level"),
                    "assessment_method":  src.get("assessment_method"),
                    "reference_year":     src.get("reference_year"),
                    "source_licence":     src.get("source_licence"),
                    "redistribution_permitted": src.get("redistribution_permitted"),
                    "note":               " | ".join(
                        str(value).strip()
                        for value in [
                            src.get("note"),
                            src.get("source_notes"),
                            src.get("source_locator"),
                        ]
                        if _has_value(value)
                    ),
                })
        for role, items in (
            ("input", e.get("balancing", {}).get("inputs", [])),
            ("output", e.get("balancing", {}).get("outputs", [])),
        ):
            for item in items:
                cname = item.get("carrier_name")
                if cname:
                    upsert_candidate(candidates["carrier"], cname, {
                        "carrier_name": cname,
                        "note": item.get("carrier_notes"),
                        "carrier_roles": [role],
                    })
    return candidates


def resolve_entities_step(candidates, all_schemas, harmonisation_log=None, use_llm=True):
    """
    Resolve technology, process, source, and carrier candidates and merge lookup maps.

    Original names already present in the mapping tables resolve to their
    recorded ID ("known") without an LLM call, so re-running a staging file or
    adding a source that reuses names keeps IDs stable.

    Carriers come first, because processes and technologies are compared by them.
    """
    step_started = time.perf_counter()
    registries = {et: load_registry(et) for et in ENTITY_CONFIG}
    aliases = {et: load_known_aliases(et) for et in ENTITY_CONFIG}
    resolved_ids = {et: {} for et in ENTITY_CONFIG}
    resolved_ids["technology_process"] = {}
    resolved_names = {et: {} for et in ENTITY_CONFIG}
    resolution_status = {et: {} for et in ENTITY_CONFIG}
    counts_by_type = {}
    MAPPING_DIR.mkdir(parents=True, exist_ok=True)

    for entity_type in sorted(candidates, key=lambda entity_type: entity_type != "carrier"):
        entity_candidates = candidates[entity_type]
        print(f"\nResolving {entity_type}...")
        registry = registries[entity_type]
        name_field = ENTITY_CONFIG[entity_type]["name_field"]
        counts = {status: 0 for status in ENTITY_STATUSES}
        total_candidates = len(entity_candidates)
        if entity_type == "process":
            for status in resolution_status["process"].values():
                counts[status] += 1

        for index, (name, candidate) in enumerate(entity_candidates.items(), start=1):
            if entity_type == "process" and name in resolved_ids["process"]:
                continue

            skip_llm_match = False
            print(f"  [{index}/{total_candidates}] resolving {entity_type}: {name!r}")
            rid, status = resolve_entity(
                entity_type,
                candidate,
                registry,
                all_schemas,
                skip_llm_match=skip_llm_match,
                use_llm=use_llm,
                aliases=aliases[entity_type],
            )
            resolved_row = next(
                row for row in registry
                if row.get(ENTITY_CONFIG[entity_type]["id_field"]) == rid
            )
            resolved_ids[entity_type][name] = rid
            resolved_names[entity_type][name] = resolved_row.get(name_field, "")
            resolution_status[entity_type][name] = status
            counts[status] += 1
            if entity_type == "technology":
                process_candidates = candidates.get("process", {})
                own_processes = [
                    key for key, process in process_candidates.items()
                    if name in process.get("technology_names", [])
                ]
                same_wording = {}
                for key in own_processes:
                    process_name = key[0]
                    if key in resolved_ids["process"]:
                        same_wording.setdefault(process_name, resolved_ids["process"][key])
                        continue
                    process_candidate = process_candidates[key]
                    if process_name in same_wording and key not in aliases["process"]:
                        # The carriers of one technology can differ between years.
                        process_rid, process_status = same_wording[process_name], "exact"
                    else:
                        process_index = list(process_candidates).index(key) + 1
                        print(
                            f"    -> [{process_index}/{len(process_candidates)}] resolving linked process for "
                            f"technology {name!r}: {process_name!r}"
                        )
                        process_rid, process_status = resolve_entity(
                            "process",
                            process_candidate,
                            registries["process"],
                            all_schemas,
                            skip_llm_match=(status == "created"),
                            use_llm=use_llm,
                            aliases=aliases["process"],
                        )
                    same_wording.setdefault(process_name, process_rid)
                    process_row = next(
                        row for row in registries["process"]
                        if row.get(ENTITY_CONFIG["process"]["id_field"]) == process_rid
                    )
                    resolved_ids["process"][key] = process_rid
                    resolved_names["process"][key] = process_row.get(
                        ENTITY_CONFIG["process"]["name_field"],
                        "",
                    )
                    resolution_status["process"][key] = process_status
                    if harmonisation_log:
                        log_harmonisation_event(
                            harmonisation_log,
                            "step_2",
                            "entity_resolved",
                            entity_type="process",
                            original_name=process_name,
                            input_carriers=key[1],
                            output_carriers=key[2],
                            resolved_name=resolved_names["process"][key],
                            resolved_id=process_rid,
                            status=process_status,
                            skip_llm_match=(status == "created"),
                            resolved_via="technology",
                            technology_name=name,
                        )
                if own_processes:
                    resolved_ids["technology_process"][name] = resolved_ids["process"][own_processes[0]]
                    technology_row = next(
                        row for row in registries["technology"]
                        if row.get(ENTITY_CONFIG["technology"]["id_field"]) == rid
                    )
                    main_process_id = resolved_ids["technology_process"][name]
                    # Only fill a missing main_process: a technology matched from
                    # a new source must not lose the process its own rows set.
                    if main_process_id and not _has_value(technology_row.get("main_process")):
                        technology_row["main_process"] = main_process_id
                        save_registry("technology", registries["technology"])
            resolved_name = resolved_names[entity_type][name]
            if status == "created":
                print(f"  + created: {name!r} -> {resolved_name!r}  [{rid}]")
            if harmonisation_log:
                log_harmonisation_event(
                    harmonisation_log,
                    "step_2",
                    "entity_resolved",
                    entity_type=entity_type,
                    original_name=name,
                    resolved_name=resolved_name,
                    resolved_id=rid,
                    status=status,
                    skip_llm_match=skip_llm_match,
                )

        mapping_path = MAPPING_DIR / f"{entity_type}_map.csv"
        id_field = ENTITY_CONFIG[entity_type]["id_field"]
        key_columns = PROCESS_KEY_COLUMNS if entity_type == "process" else ("original_name",)
        merge_mapping_file(
            mapping_path,
            [*key_columns, name_field, id_field, "status"],
            [
                {
                    **dict(zip(key_columns, original_name if entity_type == "process" else (original_name,))),
                    name_field: resolved_names[entity_type][original_name],
                    id_field: rid,
                    "status": resolution_status[entity_type][original_name],
                }
                for original_name, rid in resolved_ids[entity_type].items()
                # A known name already has its row from the run that resolved it.
                if resolution_status[entity_type][original_name] != "known"
            ],
            key=key_columns,
        )

        counts_by_type[entity_type] = counts
        total = sum(counts.values())
        print(
            f"  total: {total}  |  known: {counts['known']}  |  exact match: {counts['exact']}  |  "
            f"LLM match: {counts['llm']}  |  newly created: {counts['created']}"
        )
        print(f"  mapping: {mapping_path}")
        if harmonisation_log:
            log_harmonisation_event(
                harmonisation_log,
                "step_2",
                "entity_type_completed",
                entity_type=entity_type,
                counts=counts,
                mapping_path=str(mapping_path.resolve()),
            )

    print("\nEntity resolution complete.")
    if harmonisation_log:
        log_harmonisation_event(
            harmonisation_log,
            "step_2",
            "completed",
            duration_seconds=round(time.perf_counter() - step_started, 3),
        )
    return {
        "registries": registries,
        "resolved_ids": resolved_ids,
        "resolved_names": resolved_names,
        "resolution_status": resolution_status,
        "counts_by_type": counts_by_type,
    }


def resolve_controlled_vocabulary_step(
    all_schemas,
    ue,
    full_unmapped_path=DEFAULT_UNMAPPED_PATH,
    rebuild_attribute_registry=False,
    harmonisation_log=None,
    use_llm=True,
):
    """
    Resolve attributes and scope tokens against the existing controlled vocabularies.

    By default the attribute registry is loaded and appended to, so a run that
    adds a new source keeps every existing ATTR_ ID stable.

    Args:
        all_schemas (dict): Loaded schema definitions keyed by filename.
        ue (list[dict]): Staged entities selected for this run.
        full_unmapped_path (str | Path): Staging file read when rebuilding.
        rebuild_attribute_registry (bool): Delete attribute.csv and rebuild it
            from every entity in ``full_unmapped_path``. This renumbers the
            attributes, so it only makes sense for a full rebuild together with
            ``reset_motel_db_outputs`` and ``set_all_unmapped_to_pending``;
            on a populated database it breaks the attribute IDs that existing
            linked entities point to.
        harmonisation_log (Path | None): Run log to append events to.
        use_llm (bool): Resolve names with the LLM (True) or by exact match (False).
    """
    step_started = time.perf_counter()
    attr_schema = all_schemas.get("attribute.yaml", {})

    if rebuild_attribute_registry:
        print("Rebuilding attribute.csv from scratch...")
        Path(ATTR_PATH).unlink(missing_ok=True)
        attr_registry = {}
        attr_aliases = {}
        with open(full_unmapped_path, "r", encoding="utf-8") as f:
            attribute_entities = yaml.safe_load(f) or []
    else:
        attr_registry = load_attr_registry()
        attr_aliases = load_known_aliases("attribute")
        attribute_entities = ue

    attr_ids = {}
    attr_names = {}
    attr_status = {}
    scope_ids = {}
    scope_status = {}
    attr_counts = {status: 0 for status in VOCABULARY_STATUSES}
    scope_counts = {status: 0 for status in VOCABULARY_STATUSES}

    unique_attributes = []
    seen_attribute_names = set()
    for entity in attribute_entities:
        for attr in entity.get("attributes", []):
            name = attr.get("attribute_name")
            if name and name not in seen_attribute_names:
                unique_attributes.append((name, attr))
                seen_attribute_names.add(name)

    print(f"Resolving attributes ({len(unique_attributes)} unique values)...")
    for index, (name, attr) in enumerate(unique_attributes, start=1):
        print(f"  [{index}/{len(unique_attributes)}] resolving attribute: {name!r}")
        aid, canonical_name, status = ensure_attr(
            name,
            registry=attr_registry,
            notes=attr.get("attribute_notes") or attr.get("notes", ""),
            attr_schema=attr_schema,
            applies_to="technology",
            use_llm=use_llm,
            aliases=attr_aliases,
            data_format=_DATA_FORMAT_BY_VALUE_TYPE[_infer_value_type(attr.get("value"))],
        )
        attr_ids[name] = aid
        attr_names[name] = canonical_name
        attr_status[name] = status
        attr_counts[status] += 1
        if status == "created":
            print(f"  + attribute: {name!r} -> {canonical_name!r}  [{aid}]")

    unique_scopes = []
    seen_scope_keys = set()
    for entity in ue:
        scope = entity.get("scope", {})
        for scope_type in SCOPE_CONFIG:
            value = get_scope_value(scope, scope_type)
            description = get_scope_description_context(scope, scope_type)
            context = get_scope_note_context(scope, scope_type)
            key = (scope_type, value, description, context)
            if value and key not in seen_scope_keys:
                unique_scopes.append(key)
                seen_scope_keys.add(key)

    scope_aliases = {scope_type: load_known_aliases(scope_type) for scope_type in SCOPE_CONFIG}
    print(f"Resolving scope tokens ({len(unique_scopes)} unique values)...")
    for index, (scope_type, value, description, context) in enumerate(unique_scopes, start=1):
        print(f"  [{index}/{len(unique_scopes)}] resolving {scope_type}: {value!r}")
        token, status = ensure_scope(
            scope_type,
            value,
            scope_schema=all_schemas.get(f"{scope_type}.yaml", {}),
            description_seed=description,
            extra_context=context,
            use_llm=use_llm,
            aliases=scope_aliases[scope_type],
        )
        scope_ids[(scope_type, value)] = token
        scope_status[(scope_type, value)] = status
        if status:
            scope_counts[status] += 1
            if status == "created":
                print(f"  + {scope_type}: {value!r} -> {token!r}")

    print(
        f"Attributes   — total: {sum(attr_counts.values())}  |  known: {attr_counts['known']}  |  "
        f"existing: {attr_counts['existing']}  |  created: {attr_counts['created']}"
    )
    print(
        f"Scope tokens — total: {sum(scope_counts.values())}  |  known: {scope_counts['known']}  |  "
        f"existing: {scope_counts['existing']}  |  created: {scope_counts['created']}"
    )
    if harmonisation_log:
        log_harmonisation_event(
            harmonisation_log,
            "step_3",
            "controlled_vocabulary_resolved",
            duration_seconds=round(time.perf_counter() - step_started, 3),
            attribute_counts=attr_counts,
            scope_counts=scope_counts,
            attribute_path=str(Path(ATTR_PATH).resolve()),
        )
    return {
        "attr_ids": attr_ids,
        "attr_names": attr_names,
        "attr_status": attr_status,
        "scope_ids": scope_ids,
        "scope_status": scope_status,
        "attr_counts": attr_counts,
        "scope_counts": scope_counts,
    }


def build_and_save_linked_entities(
    ue,
    ue_indices,
    all_unmapped_entities,
    unmapped_path,
    resolved_ids,
    attr_ids,
    attr_names,
    scope_ids,
    harmonisation_log=None,
):
    """Build linked entities, save them, and mark the staged source entities as mapped."""
    step_started = time.perf_counter()
    today = str(datetime.date.today())
    le_path = Path(LE_PATH)

    if le_path.exists():
        with open(le_path, "r", encoding="utf-8") as f:
            existing_linked_entities = yaml.safe_load(f) or []
    else:
        existing_linked_entities = []

    existing_numbers = [
        int(le["linked_entity_id"].split("_")[-1])
        for le in existing_linked_entities
        if str(le.get("linked_entity_id", "")).startswith("LE_")
    ]
    next_linked_number = max(existing_numbers, default=0) + 1
    linked_entities = []

    for i, entity in enumerate(ue):
        technology = entity.get("technology", {})
        scope = entity.get("scope", {})
        technology_name = entity.get("technology_name")
        balancing_inputs = [
            {
                "carrier_id": resolved_ids["carrier"].get(x["carrier_name"], ""),
                "share": x.get("share"),
                "unit": x.get("unit"),
            }
            for x in entity.get("balancing", {}).get("inputs", [])
            if x.get("carrier_name")
        ]
        balancing_outputs = [
            {
                "carrier_id": resolved_ids["carrier"].get(x["carrier_name"], ""),
                "share": x.get("share"),
                "unit": x.get("unit"),
            }
            for x in entity.get("balancing", {}).get("outputs", [])
            if x.get("carrier_name")
        ]
        record_values = [
            {
                "attribute_id": attr_ids.get(attr["attribute_name"], ""),
                "attribute_name": attr_names.get(attr["attribute_name"], attr["attribute_name"]),
                "value": attr.get("value"),
                "time_index": attr.get("time_index"),
            }
            for attr in entity.get("attributes", [])
            if attr.get("attribute_name")
        ]
        value_attribute_ids = [
            entry["attribute_id"] for entry in record_values if entry.get("attribute_id")
        ]
        has_input_shares = any(x.get("share") is not None for x in balancing_inputs)
        has_output_shares = any(x.get("share") is not None for x in balancing_outputs)
        linked_entities.append({
            "linked_entity_id": f"LE_{next_linked_number + i:05d}",
            "tech_id": resolved_ids["technology"].get(technology_name, ""),
            "process_id": (
                resolved_ids["process"].get(process_key(entity), "")
                or resolved_ids.get("technology_process", {}).get(technology_name, "")
            ),
            "scope": {
                "geographic_scope": scope_ids.get(("geographic_scope", get_scope_value(scope, "geographic_scope"))) or scope.get("geographic_scope") or "",
                "temporal_scope": scope_ids.get(("temporal_scope", get_scope_value(scope, "temporal_scope"))) or scope.get("temporal_scope") or "",
                "capacity_scope": scope_ids.get(("capacity_scope", get_scope_value(scope, "capacity_scope"))) or scope.get("capacity_scope") or "",
                "system_boundary": scope_ids.get(("system_boundary", get_scope_value(scope, "system_boundary"))) or scope.get("system_boundary") or "",
                # Free text, not a vocabulary token: kept as staged, as the
                # carrier track does.
                "scenario": scope.get("scenario", ""),
            },
            "balancing": {
                "inputs": balancing_inputs,
                "outputs": balancing_outputs,
            },
            "sources": [
                {
                    "source_id": resolved_ids["source"].get(source["source_name"], ""),
                    "linked_attributes": _expand_source_linked_attributes(
                        source.get("linked_attribute", []),
                        attr_ids,
                        value_attribute_ids,
                        has_input_shares=has_input_shares,
                        has_output_shares=has_output_shares,
                    ),
                }
                for source in entity.get("sources", [])
                if source.get("source_name")
            ],
            "values": record_values,
            "date_created": today,
        })

    all_linked_entities = existing_linked_entities + linked_entities
    le_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_le_path = le_path.with_suffix(le_path.suffix + ".tmp")
    with open(temporary_le_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(all_linked_entities, f, allow_unicode=True, sort_keys=False)
    temporary_le_path.replace(le_path)

    mark_unmapped_entities_mapped(
        unmapped_path,
        all_unmapped_entities,
        ue_indices,
        linked_entities,
        today,
    )

    print(f"Saved {len(linked_entities)} new linked entities -> {_relative_to_root(LE_PATH)}")
    print(f"Updated mapping status to mapped for {len(linked_entities)} staged entities")
    for linked_entity in linked_entities:
        print(
            f"  {linked_entity['linked_entity_id']}  "
            f"tech={linked_entity['tech_id']}  "
            f"process={linked_entity['process_id']}  "
            f"scope={linked_entity['scope']}"
        )

    if harmonisation_log:
        log_harmonisation_event(
            harmonisation_log,
            "step_4",
            "linked_entities_saved",
            duration_seconds=round(time.perf_counter() - step_started, 3),
            created_count=len(linked_entities),
            preserved_count=len(existing_linked_entities),
            output_path=str(le_path.resolve()),
            linked_entity_ids=[le["linked_entity_id"] for le in linked_entities],
        )
    return {
        "linked_entities": linked_entities,
        "existing_linked_entities": existing_linked_entities,
        "today": today,
    }


def save_mapping_files_step(
    ue,
    ue_indices,
    linked_entities,
    today,
    attr_ids,
    attr_names,
    attr_status,
    scope_ids,
    harmonisation_log=None,
    scope_status=None,
    unmapped_path=None,
):
    """
    Merge this run's provenance, attribute, and scope mappings into the mapping files.

    Rows from earlier runs are kept. The provenance map is keyed by
    linked_entity_id and records which staging file each record came from.
    """
    step_started = time.perf_counter()
    MAPPING_DIR.mkdir(parents=True, exist_ok=True)
    scope_status = scope_status or {}
    staging_file = _relative_to_root(unmapped_path) if unmapped_path else ""

    map_a_path = PROVENANCE_PATH
    provenance_rows = []
    for source_index, entity, linked_entity in zip(ue_indices, ue, linked_entities):
        source_ids = [source["source_id"] for source in linked_entity.get("sources", [])]
        provenance_rows.append({
            "staging_file": staging_file,
            "unmapped_index": source_index,
            "technology_name": entity.get("technology_name", ""),
            "linked_entity_id": linked_entity["linked_entity_id"],
            "tech_id": linked_entity["tech_id"],
            "process_id": linked_entity["process_id"],
            "geographic_scope": linked_entity["scope"].get("geographic_scope", ""),
            "temporal_scope": linked_entity["scope"].get("temporal_scope", ""),
            "capacity_scope": linked_entity["scope"].get("capacity_scope", ""),
            "system_boundary": linked_entity["scope"].get("system_boundary", ""),
            "source_ids": json.dumps(source_ids),
            "date_mapped": today,
        })
    total = merge_mapping_file(map_a_path, PROVENANCE_COLS, provenance_rows, key="linked_entity_id")
    print(f"Provenance map: added {len(provenance_rows)} rows ({total} total) -> {map_a_path.name}")

    attr_path = MAPPING_DIR / "attribute_map.csv"
    total = merge_mapping_file(
        attr_path,
        ["original_name", "attribute_name", "attribute_id", "status"],
        [
            {
                "original_name": name,
                "attribute_name": attr_names.get(name, name),
                "attribute_id": aid,
                "status": attr_status.get(name, "created"),
            }
            for name, aid in attr_ids.items()
            if attr_status.get(name) != "known"
        ],
        key="original_name",
    )
    print(f"Entity lookup map: attribute_map.csv  ({total} rows)")

    for scope_type in SCOPE_CONFIG:
        path = MAPPING_DIR / f"{scope_type}_map.csv"
        scope_rows = [
            {
                "original_value": value,
                "scope_token": token,
                "status": scope_status.get((st, value)) or "created",
            }
            for (st, value), token in scope_ids.items()
            if st == scope_type and token and scope_status.get((st, value)) != "known"
        ]
        total = merge_mapping_file(
            path, ["original_value", "scope_token", "status"], scope_rows, key="original_value"
        )
        print(f"Entity lookup map: {scope_type}_map.csv  ({total} rows)")

    if harmonisation_log:
        log_harmonisation_event(
            harmonisation_log,
            "step_5",
            "mapping_files_saved",
            duration_seconds=round(time.perf_counter() - step_started, 3),
            provenance_rows=len(linked_entities),
            provenance_path=str(map_a_path.resolve()),
            attribute_map_path=str(attr_path.resolve()),
            entity_mapping_paths={
                entity_type: str((MAPPING_DIR / f"{entity_type}_map.csv").resolve())
                for entity_type in ENTITY_CONFIG
            },
            scope_mapping_paths={
                scope_type: str((MAPPING_DIR / f"{scope_type}_map.csv").resolve())
                for scope_type in SCOPE_CONFIG
            },
        )
    return {
        "provenance_path": map_a_path,
        "attribute_map_path": attr_path,
    }


def finish_harmonisation_run(
    harmonisation_log,
    harmonisation_started,
    ue,
    linked_entities,
    attr_ids,
    ue_indices,
    audit_indices=None,
):
    """Generate a short audit report and close out the run log."""
    audit_indices = [
        index for index in (audit_indices or [0, 1, 2]) if 0 <= index < len(ue)
    ]
    audit_results = generate_audit(
        ue,
        attr_ids,
        indices=audit_indices,
        source_indices=ue_indices,
        linked_entities=linked_entities,
    )

    print("=== Per-Entity Audit Report ===")
    print(f"Auditing {len(audit_results)} of {len(ue)} entities.")
    print("Each entry shows the linked entity ID and how every sub-entity")
    print("(technology, process, sources, carriers, scope) was resolved.\n")
    for entry in audit_results:
        print(json.dumps(entry, indent=2, ensure_ascii=False))

    log_harmonisation_event(
        harmonisation_log,
        "audit",
        "completed",
        audited_indices=audit_indices,
        audited_count=len(audit_results),
    )
    log_harmonisation_event(
        harmonisation_log,
        "run",
        "completed",
        total_duration_seconds=round(time.perf_counter() - harmonisation_started, 3),
        mapped_entities=len(linked_entities),
        llm_usage=dict(llm_client.usage),
    )
    if llm_client.usage["requests"]:
        print(
            f"\nLLM usage ({llm_client.PROVIDER}, {llm_client.MODEL}): "
            f"{llm_client.usage['requests']} requests, "
            f"{llm_client.usage['input_tokens']:,} input tokens "
            f"(+{llm_client.usage['cache_read_input_tokens']:,} cache reads), "
            f"{llm_client.usage['output_tokens']:,} output tokens"
        )
    print(f"\nHarmonisation complete. Log saved to: {harmonisation_log}")
    return audit_results

# ---------------------------------------------------------------------------
# Audit report
# ---------------------------------------------------------------------------
def generate_audit(ue, attr_ids, indices=None, source_indices=None, linked_entities=None):
    """
    Build a per-entity audit report by joining the entity lookup maps and the
    original unmapped entity YAML data.

    Args:
        ue (list[dict]): The working slice of unmapped entities.
        attr_ids (dict[str, str]): {attribute_name: attribute_id} resolved in Step 3.
        indices (list[int] | None): Indices to audit; None audits all.
        source_indices (list[int] | None): Original indices in the staging YAML.
            When omitted, working-list indices are used.
        linked_entities (list[dict] | None): Linked entities built from ``ue``,
            aligned with it, used to report each entity's linked_entity_id.

    Returns:
        list[dict]: One report dict per audited entity.
    """
    c_maps = {}
    for et, cfg in ENTITY_CONFIG.items():
        c_maps[et] = {
            r.get("original_name", r.get(cfg["name_field"], "")): r
            for r in load_mapping_rows(MAPPING_DIR / f"{et}_map.csv")
        }
    c_maps["process"] = {
        tuple(r.get(column) or "" for column in PROCESS_KEY_COLUMNS): r
        for r in load_mapping_rows(MAPPING_DIR / "process_map.csv")
    }

    scope_c = {
        scope_type: {
            r["original_value"]: r["scope_token"]
            for r in load_mapping_rows(MAPPING_DIR / f"{scope_type}_map.csv")
        }
        for scope_type in SCOPE_CONFIG
    }

    if source_indices is None:
        source_indices = list(range(len(ue)))
    if len(source_indices) != len(ue):
        raise ValueError("source_indices must align with the working entity list")
    linked_entities = linked_entities or []

    targets = indices if indices is not None else range(len(ue))
    report  = []
    for working_index in targets:
        entity = ue[working_index]
        source_index = source_indices[working_index]
        linked = linked_entities[working_index] if working_index < len(linked_entities) else {}
        t      = entity.get("technology", {})
        scope  = entity.get("scope", {})
        report.append({
            "unmapped_index":   source_index,
            "technology_name":  entity.get("technology_name"),
            "linked_entity_id": linked.get("linked_entity_id"),
            "resolution": {
                "technology": c_maps.get("technology", {}).get(entity.get("technology_name"), {}),
                "process":    c_maps["process"].get(process_key(entity), {}),
                "sources":    [c_maps.get("source", {}).get(s["source_name"], {}) for s in entity.get("sources", [])],
                "carriers": {
                    "inputs":  [c_maps.get("carrier", {}).get(x["carrier_name"], {}) for x in entity.get("balancing", {}).get("inputs", [])],
                    "outputs": [c_maps.get("carrier", {}).get(x["carrier_name"], {}) for x in entity.get("balancing", {}).get("outputs", [])],
                },
                "scope": {st: scope_c.get(st, {}).get(get_scope_value(scope, st)) for st in SCOPE_CONFIG},
            },
            "unresolved_attributes": [
                a["attribute_name"] for a in entity.get("attributes", [])
                if not attr_ids.get(a["attribute_name"])
            ],
        })
    return report

# ---------------------------------------------------------------------------
# Validation & provenance helpers
# ---------------------------------------------------------------------------
def _expand_source_linked_attributes(
    raw_links,
    attr_ids,
    value_attribute_ids,
    has_input_shares=False,
    has_output_shares=False,
):
    """
    Resolve staged ``sources[].linked_attribute`` entries to canonical IDs.

    Expands ``"ALL"`` to the record's resolved value ``attribute_id``s (plus
    ``ratios_in`` / ``ratios_out`` when non-null balancing shares are present)
    and keeps balancing pseudo-attributes as plain tokens rather than tagging
    them ``[unregistered: ...]``.
    """
    expanded = []
    seen = set()

    def add(token):
        if token and token not in seen:
            expanded.append(token)
            seen.add(token)

    for raw_name in raw_links or []:
        name = str(raw_name or "").strip()
        if not name:
            continue
        if name == "ALL":
            any_added = False
            for aid in value_attribute_ids:
                add(aid)
                any_added = True
            if has_input_shares:
                add("ratios_in")
                any_added = True
            if has_output_shares:
                add("ratios_out")
                any_added = True
            if not any_added:
                add("ALL")
        elif name in BALANCING_PSEUDO_ATTRIBUTES:
            add(name)
        else:
            add(attr_ids.get(name) or f"[unregistered: {name}]")

    return expanded


def _scope_quantity_signature(raw_value):
    """
    Extract a canonical (number, unit) signature from a raw scope string, or None.

    Used by ``validate_scope_maps`` to flag tokens that silently collapse
    distinct installation sizes, periods, or consumption bands.
    """
    text = str(raw_value or "").strip()
    if not text:
        return None
    text = re.sub(r"^(?:GEO|TIME|CAP|BOUND)_", "", text, flags=re.IGNORECASE)
    text = text.replace("_", " ").replace(",", "")
    matches = re.findall(r"(\d+(?:\.\d+)?)\s*([a-zA-Z%/][a-zA-Z0-9_%/.-]*)?", text)
    if not matches:
        return None
    return tuple((float(num), (unit or "").strip().lower()) for num, unit in matches)


def validate_scope_maps(mapping_dir=MAPPING_DIR):
    """
    Flag scope tokens reached from raw values with conflicting numbers or units.

    Catches mapping collisions such as sending both ``5 kW`` and ``1000 kW``
    to ``CAP_MIN_INSTALL_SIZE``.
    """
    mapping_dir = Path(mapping_dir)
    problems = []
    for scope_type in SCOPE_CONFIG:
        map_path = mapping_dir / f"{scope_type}_map.csv"
        by_token = {}
        for row in load_mapping_rows(map_path):
            raw = (row.get("original_value") or "").strip()
            token = (row.get("scope_token") or "").strip()
            if raw and token:
                by_token.setdefault(token, []).append(raw)
        for token, raw_values in sorted(by_token.items()):
            if len(raw_values) < 2:
                continue
            by_sig = {}
            for raw in raw_values:
                sig = _scope_quantity_signature(raw)
                if sig is not None:
                    by_sig.setdefault(sig, raw)
            if len(by_sig) > 1:
                problems.append(
                    f"{map_path.name}: token {token!r} collapses raw values with "
                    f"distinct quantities: {list(by_sig.values())}"
                )
    return problems


def validate_labels(db_dir=DB_DIR, linked_entity_ids=None):
    """Run tools/check_labels.py: do the technology and process labels fit the records?"""
    spec = importlib.util.spec_from_file_location(
        "check_labels", PROJECT_ROOT / "tools" / "check_labels.py"
    )
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    return [str(problem) for problem in checker.check_labels(db_dir, linked_entity_ids)]


def validate_linked_entities(linked_entity_path=LE_PATH, linked_entity_ids=None):
    """
    Check saved linked entities for missing required fields, broken foreign keys,
    and labels that do not fit.

    The technology-track counterpart of
    ``carrier_data_helpers.validate_linked_entity_carrier``: every ID a linked
    entity carries must resolve in the registry it points at, and the label it
    finds there must fit the entity (``validate_labels``).

    Args:
        linked_entity_path (str | Path): Linked entity YAML to check.
        linked_entity_ids (Iterable[str] | None): Check only these records, for
            example the ones a run just created. None checks every record.

    Returns:
        list[str]: Human-readable problems; empty when the records are consistent.
    """
    le_path = Path(linked_entity_path)
    if not le_path.exists():
        return [f"{le_path} does not exist"]
    with open(le_path, encoding="utf-8") as f:
        records = yaml.safe_load(f) or []

    def load_ids(path, column):
        return {row[column].strip() for row in load_mapping_rows(path) if row.get(column)}

    registry_ids = {
        entity_type: load_ids(cfg["path"], cfg["id_field"])
        for entity_type, cfg in ENTITY_CONFIG.items()
    }
    attribute_ids = load_ids(ATTR_PATH, "attribute_id")
    scope_tokens = {scope_type: load_scope_tokens(scope_type) for scope_type in SCOPE_CONFIG}
    selected = set(linked_entity_ids) if linked_entity_ids is not None else None

    problems = []
    seen_ids = set()
    for record in records:
        record_id = record.get("linked_entity_id") or "<missing id>"
        if record_id in seen_ids:
            problems.append(f"{record_id}: duplicate linked_entity_id")
        seen_ids.add(record_id)
        if selected is not None and record_id not in selected:
            continue
        if not record.get("linked_entity_id"):
            problems.append("record without linked_entity_id")

        tech_id = record.get("tech_id", "")
        if not tech_id:
            problems.append(f"{record_id}: missing tech_id")
        elif tech_id not in registry_ids["technology"]:
            problems.append(f"{record_id}: unknown tech_id {tech_id!r}")

        process_id = record.get("process_id", "")
        if process_id and process_id not in registry_ids["process"]:
            problems.append(f"{record_id}: unknown process_id {process_id!r}")

        if not record.get("sources"):
            problems.append(f"{record_id}: no sources recorded")
        for source in record.get("sources", []) or []:
            source_id = source.get("source_id", "")
            if source_id not in registry_ids["source"]:
                problems.append(f"{record_id}: unknown source_id {source_id!r}")
            for attribute_id in source.get("linked_attributes", []) or []:
                if (
                    attribute_id != "ALL"
                    and attribute_id not in attribute_ids
                    and attribute_id not in BALANCING_PSEUDO_ATTRIBUTES
                ):
                    problems.append(
                        f"{record_id}: source {source_id} links unknown attribute {attribute_id!r}"
                    )

        for scope_type, tokens in scope_tokens.items():
            token = (record.get("scope", {}) or {}).get(scope_type) or ""
            if token and token not in tokens:
                problems.append(f"{record_id}: {scope_type} {token!r} is not in the vocabulary")

        for entry in record.get("values", []) or []:
            attribute_id = entry.get("attribute_id", "")
            if not attribute_id:
                problems.append(f"{record_id}: value {entry.get('attribute_name')!r} without attribute_id")
            elif attribute_id not in attribute_ids:
                problems.append(f"{record_id}: unknown attribute_id {attribute_id!r}")

        for role in ("inputs", "outputs"):
            for flow in (record.get("balancing", {}) or {}).get(role, []) or []:
                carrier_id = flow.get("carrier_id", "")
                if carrier_id not in registry_ids["carrier"]:
                    problems.append(f"{record_id}: {role} carrier_id {carrier_id!r} is unknown")

    inferred_mapping_dir = le_path.parent.parent / "mapping"
    problems.extend(validate_scope_maps(inferred_mapping_dir if inferred_mapping_dir.is_dir() else MAPPING_DIR))
    problems.extend(validate_labels(
        inferred_mapping_dir.parent if inferred_mapping_dir.is_dir() else DB_DIR, linked_entity_ids
    ))

    return problems

# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def run_harmonisation(
    unmapped_path,
    use_llm=True,
    test_limit=None,
    set_all_unmapped_to_pending=False,
    create_backup=True,
    audit_indices=None,
):
    """
    Harmonise the pending records of one technology staging file into motel-db.

    The script counterpart of Steps 1-5 in 2_data_harmonisation.ipynb, used by
    harmonise.py. Registries, vocabularies, and mapping tables are appended to
    and existing IDs are never renumbered, so this is how a new source is
    added to a populated database.

    Args:
        unmapped_path (str | Path): Staging YAML following unmapped_entity_technology.
        use_llm (bool): Resolve with the configured LLM (True) or by exact match (False).
        test_limit (int | None): Process only the first N pending records.
        set_all_unmapped_to_pending (bool): Re-harmonise records already mapped.
        create_backup (bool): Back up the derived files before writing.
        audit_indices (list[int] | None): Working-list indices to audit.

    Returns:
        dict: {"linked_entities": [...], "log": Path | None, "llm_usage": {...}}
    """
    paths = get_harmonisation_paths(PROJECT_ROOT)
    paths["unmapped_path"] = Path(unmapped_path).resolve()
    all_schemas = load_all_schemas(paths["schema_dir"])
    inputs = prepare_harmonisation_inputs(
        paths["unmapped_path"],
        test_limit=test_limit,
        set_all_unmapped_to_pending=set_all_unmapped_to_pending,
    )
    all_unmapped_entities, ue, ue_indices = (
        inputs["all_unmapped_entities"], inputs["ue"], inputs["ue_indices"]
    )
    print(
        f"{_relative_to_root(paths['unmapped_path'])}: {len(all_unmapped_entities)} staged, "
        f"{len(ue)} selected for this run"
    )
    if not ue:
        print("Nothing to harmonise; every staged record is already mapped.")
        return {"linked_entities": [], "log": None, "llm_usage": dict(llm_client.usage)}

    harmonisation_started, harmonisation_log = start_harmonisation_run(
        paths, all_schemas, all_unmapped_entities, ue, test_limit=test_limit, use_llm=use_llm,
    )
    apply_setup_controls(harmonisation_log, create_motel_db_backup=create_backup)

    candidates = collect_candidates(ue)
    resolution = resolve_entities_step(
        candidates, all_schemas, harmonisation_log=harmonisation_log, use_llm=use_llm,
    )
    vocabulary = resolve_controlled_vocabulary_step(
        all_schemas,
        ue,
        full_unmapped_path=paths["unmapped_path"],
        harmonisation_log=harmonisation_log,
        use_llm=use_llm,
    )
    linked_output = build_and_save_linked_entities(
        ue,
        ue_indices,
        all_unmapped_entities,
        paths["unmapped_path"],
        resolution["resolved_ids"],
        vocabulary["attr_ids"],
        vocabulary["attr_names"],
        vocabulary["scope_ids"],
        harmonisation_log=harmonisation_log,
    )
    save_mapping_files_step(
        ue,
        ue_indices,
        linked_output["linked_entities"],
        linked_output["today"],
        vocabulary["attr_ids"],
        vocabulary["attr_names"],
        vocabulary["attr_status"],
        vocabulary["scope_ids"],
        harmonisation_log=harmonisation_log,
        scope_status=vocabulary["scope_status"],
        unmapped_path=paths["unmapped_path"],
    )
    finish_harmonisation_run(
        harmonisation_log,
        harmonisation_started,
        ue,
        linked_output["linked_entities"],
        vocabulary["attr_ids"],
        ue_indices,
        audit_indices=audit_indices,
    )
    return {
        "linked_entities": linked_output["linked_entities"],
        "log": harmonisation_log,
        "llm_usage": dict(llm_client.usage),
    }

# ---------------------------------------------------------------------------
# Reset / clean-up
# ---------------------------------------------------------------------------
def backup_derived_data(backup_dir=BACKUP_DIR, confirm=True):
    """
    Copy all current derived data files into a timestamped backup folder.

    A subfolder named after the current date-time (YYYYMMDD_HHMMSS) is created
    inside `backup_dir`, and every derived file that exists is copied there,
    preserving its relative path under `motel-db/`. Safe to call before reset.

    Files backed up (if they exist):
    - controlled_vocabulary/attribute.csv
    - controlled_vocabulary/carrier.csv
    - controlled_vocabulary/geographic_scope.csv
    - controlled_vocabulary/temporal_scope.csv
    - controlled_vocabulary/capacity_scope.csv
    - controlled_vocabulary/system_boundary.csv
    - secondary/technology.csv
    - secondary/process.csv
    - secondary/source.csv
    - supplementary/contributor.csv
    - supplementary/review.csv
    - mapping/ (directory, all files)

    Entity folders (linked_entity/, linked_entity_carrier/, unmapped_entity/,
    unmapped_carrier_data/) are intentionally excluded.

    Args:
        backup_dir (str): Root directory for all backups.
        confirm (bool): If True (default), prints a summary of what was copied.
    """
    import datetime
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_root = Path(backup_dir)
    dest_root = backup_root / timestamp
    suffix = 1
    while dest_root.exists():
        dest_root = backup_root / f"{timestamp}_{suffix:02d}"
        suffix += 1

    data_root = MAPPING_DIR.parent.resolve()

    def backup_destination(src):
        """Return src's destination while preserving its path below motel-db."""
        try:
            relative_path = src.resolve().relative_to(data_root)
        except ValueError as exc:
            raise ValueError(
                f"Cannot back up {src}: it is outside the data root {data_root}"
            ) from exc
        return dest_root / relative_path

    flat_paths = [Path(p) for p in FLAT_FILE_SCHEMA_MAP] + SUPPLEMENTARY_PATHS
    backed_up, skipped = [], []

    for src in flat_paths:
        if src.exists():
            dest = backup_destination(src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            backed_up.append(str(src))
        else:
            skipped.append(str(src))

    if MAPPING_DIR.exists():
        dest_map = backup_destination(MAPPING_DIR)
        shutil.copytree(MAPPING_DIR, dest_map)
        backed_up.append(str(MAPPING_DIR) + "/ (directory)")

    if confirm:
        print(f"=== Backup saved to {dest_root} ===")
        if backed_up:
            print("Copied:")
            for f in backed_up:
                print(f"  - {f}")
        if skipped:
            print("Skipped (not found):")
            for f in skipped:
                print(f"  - {f}")


def reset_derived_data(confirm=True, schema_dir=SCHEMA_DIR):
    """
    Reset all derived (non-source) data files produced by the harmonisation pipeline.

    Each file is deleted and immediately recreated as an empty CSV whose column
    headers are derived from ALL properties defined in the corresponding schema
    (not just the required subset). For flat schemas (attribute, scope files) every
    top-level property becomes a column. For linked_entity, the schema is deeply
    nested so LE_COLS (the flat denormalized representation) is used instead.

    Files reset with schema-derived headers (all properties, not just required):
    - secondary/technology.csv              → all properties in technology.yaml
    - secondary/process.csv                 → all properties in process.yaml
    - secondary/source.csv                  → all properties in source.yaml
    - controlled_vocabulary/carrier.csv     → all properties in carrier.yaml
    - controlled_vocabulary/attribute.csv   → all properties in attribute.yaml
    - controlled_vocabulary/geographic_scope.csv → all properties in geographic_scope.yaml
    - controlled_vocabulary/temporal_scope.csv   → all properties in temporal_scope.yaml
    - controlled_vocabulary/capacity_scope.csv   → all properties in capacity_scope.yaml
    - controlled_vocabulary/system_boundary.csv  → all properties in system_boundary.yaml
    - linked_entity/linked_entity.yaml            → empty YAML list (schema is nested)
    - linked_entity_carrier/linked_entity_carrier.yaml → empty YAML list (schema is nested)

    The mapping/ directory is wiped (no header stubs — rebuilt by Step 5).

    Args:
        confirm (bool): If True (default), prints a summary of what was reset.
        schema_dir (str): Path to the schema directory used to derive column headers.
    """
    all_schemas = load_all_schemas(schema_dir)

    def schema_cols(schema_key):
        """Return all top-level property names from a flat schema, in definition order."""
        schema = all_schemas.get(schema_key, {})
        return list(schema.get("properties", {}).keys())

    # Flat CSV files: derive columns from every property in the schema
    reset_log = []
    for path_str, schema_key in FLAT_FILE_SCHEMA_MAP.items():
        path = Path(path_str)
        cols = schema_cols(schema_key)
        existed = path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=cols).writeheader()
        status = "reset" if existed else "created"
        reset_log.append((path, cols, status))

    # linked_entity and linked_entity_carrier: YAML files — reset to empty lists
    for yaml_path in (Path(LE_PATH), Path(LEC_PATH)):
        existed = yaml_path.exists()
        yaml_path.parent.mkdir(parents=True, exist_ok=True)
        with open(yaml_path, "w", encoding="utf-8") as f:
            yaml.dump([], f)
        reset_log.append((yaml_path, ["(yaml — no columns)"], "reset" if existed else "created"))

    mapping_note = None
    if MAPPING_DIR.exists():
        shutil.rmtree(MAPPING_DIR)
        mapping_note = f"{MAPPING_DIR}/ removed (rebuilt by Step 5)"

    if confirm:
        print("=== Reset complete ===")
        for path, cols, status in reset_log:
            print(f"  [{status}] {path}")
            print(f"           columns: {', '.join(cols)}")
        if mapping_note:
            print(f"  [removed] {mapping_note}")
