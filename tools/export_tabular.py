"""
Export MOTEL staging or harmonised data to one flat, copyright-safe CSV table.

Works immediately on Stage 1 staging YAML files (before running Step 2
harmonisation) as well as on a populated ``motel-db/`` directory (both the
technology and carrier tracks).

By default, only values backed exclusively by sources marked
``redistribution_permitted: permitted`` are exported — matching
``tools/build_release.py`` so non-redistributable numbers never leak into a
downstream CSV. Pass ``--include-restricted`` only for private local analysis.

Standalone — standard library plus PyYAML only, no imports from this
repository.

Usage
-----
    python tools/export_tabular.py
    python tools/export_tabular.py motel-db/ -o dist/motel-export.csv
    python tools/export_tabular.py my_staging.yaml -o my_values.csv
    python tools/export_tabular.py my_staging.yaml --db motel-db -o -
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from collections import Counter
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - dependency guidance
    sys.exit("PyYAML is required: pip install pyyaml")


ROOT = Path(__file__).resolve().parents[1]
PERMITTED = "permitted"
ALL = "ALL"
STRICTNESS = {PERMITTED: 0, "unknown": 1, "not_permitted": 2}
UNIT_PATTERN = re.compile(r"\bunits?\s*[:=]?\s+(\S+)", re.IGNORECASE)
_NON_UNIT_TOKENS = {"/", "as", "in", "included", "is", "are", "none", "not", "stated", "unknown"}

COLUMNS = [
    "stage",
    "track",
    "record_id",
    "subject_id",
    "subject_name",
    "category_or_process",
    "attribute_id",
    "attribute_name",
    "value",
    "unit",
    "time_index",
    "scenario",
    "geographic_scope",
    "temporal_scope",
    "capacity_scope",
    "system_boundary",
    "source_ids",
    "source_names",
    "source_licences",
    "redistribution_permitted",
    "mapping_status",
    "note",
]


def clean(value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def status_of(value) -> str:
    return clean(value) or "unknown"


def stricter(a: str, b: str) -> str:
    return max(a, b, key=lambda status: STRICTNESS.get(status, 1))


def verdict(statuses: list[str]) -> str | None:
    if not statuses:
        return "no_source"
    if all(status == PERMITTED for status in statuses):
        return None
    return "not_permitted" if "not_permitted" in statuses else "unknown"


def link_token(link) -> str:
    text = clean(link)
    if text.startswith("[unregistered:") and text.endswith("]"):
        return text[len("[unregistered:"):-1].strip()
    return text.split(" (", 1)[0]


def unit_from_notes(notes) -> str:
    match = UNIT_PATTERN.search(clean(notes))
    if not match:
        return ""
    token = match.group(1).strip().rstrip(".,;:|")
    return "" if token.lower() in _NON_UNIT_TOKENS else token


def is_template_file(path: Path) -> bool:
    return "TEMPLATE" in path.stem.upper()


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def read_yaml_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not data:
        return []
    records = [data] if isinstance(data, dict) else data
    return [r for r in records if isinstance(r, dict)]


class DatabaseContext:
    """Source licences and controlled-vocabulary labels loaded from a motel-db."""

    def __init__(self, db: Path | None):
        self.technologies: dict[str, dict] = {}
        self.processes: dict[str, str] = {}
        self.carriers: dict[str, str] = {}
        self.attributes: dict[str, dict] = {}
        self.sources: dict[str, dict] = {}
        self.source_ids_by_name: dict[str, str] = {}
        if not db or not db.is_dir():
            return

        for row in read_csv(db / "secondary" / "technology.csv"):
            tid = clean(row.get("tech_id"))
            if tid:
                self.technologies[tid] = row
        for row in read_csv(db / "secondary" / "process.csv"):
            pid = clean(row.get("process_id"))
            if pid:
                self.processes[pid] = clean(row.get("process_name"))
        for row in read_csv(db / "controlled_vocabulary" / "carrier.csv"):
            cid = clean(row.get("carrier_id"))
            if cid:
                self.carriers[cid] = clean(row.get("carrier_name"))
        for row in read_csv(db / "controlled_vocabulary" / "attribute.csv"):
            aid = clean(row.get("attribute_id"))
            if aid:
                self.attributes[aid] = row
        for row in read_csv(db / "secondary" / "source.csv"):
            sid = clean(row.get("source_id"))
            if sid:
                self.sources[sid] = row
                sname = clean(row.get("source_name"))
                if sname:
                    self.source_ids_by_name.setdefault(sname, sid)
        for row in read_csv(db / "mapping" / "source_map.csv"):
            orig = clean(row.get("original_name"))
            sid = clean(row.get("source_id"))
            if orig and sid:
                self.source_ids_by_name[orig] = sid

    def source_decision(self, source_id: str) -> str:
        return status_of((self.sources.get(source_id) or {}).get("redistribution_permitted"))


def is_db_dir(path: Path) -> bool:
    return path.is_dir() and any(
        (path / name).is_dir()
        for name in ("unmapped_entity", "unmapped_carrier_data", "linked_entity", "linked_entity_carrier")
    )


def _export_staged_file(
    path: Path,
    ctx: DatabaseContext,
    *,
    skip_mapped: bool,
    include_restricted: bool,
    rows: list[dict],
    withheld: Counter,
) -> None:
    if is_template_file(path):
        return
    try:
        file_label = path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        file_label = path.name

    for idx, record in enumerate(read_yaml_records(path)):
        harm = record.get("harmonisation_record") or {}
        mapping_status = clean(harm.get("mapping_status")) or "to_be_mapped"
        if skip_mapped and mapping_status == "mapped":
            continue

        if record.get("carrier_name") and not record.get("technology_name"):
            track = "carrier"
            subject_name = clean(record.get("carrier_name"))
            category_or_process = clean(record.get("data_category"))
        elif record.get("technology_name"):
            track = "technology"
            subject_name = clean(record.get("technology_name"))
            tech = record.get("technology") or {}
            category_or_process = clean(tech.get("process_name")) or clean(tech.get("technology_category"))
        else:
            continue

        scope = record.get("scope") or {}
        sources_meta = []
        for entry in record.get("sources") or []:
            if not isinstance(entry, dict):
                continue
            sname = clean(entry.get("source_name")) or "?"
            sid = ctx.source_ids_by_name.get(sname, "")
            decision = status_of(entry.get("redistribution_permitted"))
            if sid and sid in ctx.sources:
                decision = stricter(decision, ctx.source_decision(sid))
            licence = clean(entry.get("source_licence")) or clean(ctx.sources.get(sid, {}).get("source_licence"))
            links = {link_token(x) for x in (entry.get("linked_attribute") or []) if clean(x)}
            sources_meta.append({
                "id": sid,
                "name": sname,
                "licence": licence,
                "decision": decision,
                "links": links,
            })

        for attr in record.get("attributes") or []:
            if not isinstance(attr, dict):
                continue
            raw_value = attr.get("value")
            if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
                continue
            attr_name = clean(attr.get("attribute_name"))
            cover = [s for s in sources_meta if ALL in s["links"] or attr_name in s["links"]]
            reason = verdict([s["decision"] for s in cover])
            if not include_restricted and reason is not None:
                withheld[reason] += 1
                continue

            notes = clean(attr.get("attribute_notes"))
            rows.append({
                "stage": "staged",
                "track": track,
                "record_id": f"{file_label}[{idx}]",
                "subject_id": "",
                "subject_name": subject_name,
                "category_or_process": category_or_process,
                "attribute_id": "",
                "attribute_name": attr_name,
                "value": raw_value,
                "unit": unit_from_notes(notes),
                "time_index": clean(attr.get("time_index")),
                "scenario": clean(scope.get("scenario")),
                "geographic_scope": clean(scope.get("geographic_scope")),
                "temporal_scope": clean(scope.get("temporal_scope")),
                "capacity_scope": clean(scope.get("capacity_scope")),
                "system_boundary": clean(scope.get("system_boundary")),
                "source_ids": ";".join(s["id"] for s in cover if s["id"]),
                "source_names": ";".join(s["name"] for s in cover),
                "source_licences": ";".join(s["licence"] for s in cover if s["licence"]),
                "redistribution_permitted": reason if reason else PERMITTED,
                "mapping_status": mapping_status,
                "note": notes,
            })


def _export_linked_file(
    path: Path,
    track: str,
    ctx: DatabaseContext,
    *,
    include_restricted: bool,
    rows: list[dict],
    withheld: Counter,
) -> None:
    id_field = "linked_entity_carrier_id" if track == "carrier" else "linked_entity_id"
    for record in read_yaml_records(path):
        rec_id = clean(record.get(id_field))
        scope = record.get("scope") or {}

        if track == "carrier":
            subject_id = clean(record.get("carrier_id"))
            subject_name = ctx.carriers.get(subject_id, "")
            category_or_process = clean(record.get("data_category"))
        else:
            subject_id = clean(record.get("tech_id"))
            tech = ctx.technologies.get(subject_id, {})
            subject_name = clean(tech.get("technology_name"))
            process_id = clean(record.get("process_id")) or clean(tech.get("main_process"))
            category_or_process = ctx.processes.get(process_id, process_id)

        sources_meta = []
        for entry in record.get("sources") or []:
            if not isinstance(entry, dict):
                continue
            sid = link_token(entry.get("source_id"))
            srow = ctx.sources.get(sid, {})
            sname = clean(srow.get("source_name")) or sid
            licence = clean(srow.get("source_licence"))
            decision = ctx.source_decision(sid)
            links = {
                link_token(x)
                for x in (entry.get("linked_attributes") or entry.get("linked_attribute_ids") or [])
                if clean(x)
            }
            sources_meta.append({
                "id": sid,
                "name": sname,
                "licence": licence,
                "decision": decision,
                "links": links,
            })

        for entry in record.get("values") or []:
            if not isinstance(entry, dict):
                continue
            raw_value = entry.get("value")
            if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
                continue
            aid = link_token(entry.get("attribute_id"))
            arow = ctx.attributes.get(aid, {})
            attr_name = clean(entry.get("attribute_name")) or clean(arow.get("attribute_name"))
            unit = clean(entry.get("unit")) or clean(arow.get("unit"))
            cover = [s for s in sources_meta if ALL in s["links"] or aid in s["links"]]
            reason = verdict([s["decision"] for s in cover])
            if not include_restricted and reason is not None:
                withheld[reason] += 1
                continue

            rows.append({
                "stage": "linked",
                "track": track,
                "record_id": rec_id,
                "subject_id": subject_id,
                "subject_name": subject_name,
                "category_or_process": category_or_process,
                "attribute_id": aid,
                "attribute_name": attr_name,
                "value": raw_value,
                "unit": unit,
                "time_index": clean(entry.get("time_index")),
                "scenario": clean(scope.get("scenario")),
                "geographic_scope": clean(scope.get("geographic_scope")),
                "temporal_scope": clean(scope.get("temporal_scope")),
                "capacity_scope": clean(scope.get("capacity_scope")),
                "system_boundary": clean(scope.get("system_boundary")),
                "source_ids": ";".join(s["id"] for s in cover),
                "source_names": ";".join(s["name"] for s in cover),
                "source_licences": ";".join(s["licence"] for s in cover if s["licence"]),
                "redistribution_permitted": reason if reason else PERMITTED,
                "mapping_status": "mapped",
                "note": clean(entry.get("note")),
            })


def default_db() -> Path:
    data_root = os.environ.get("MOTEL_DATA", "").strip()
    return Path(data_root).expanduser() / "motel-db" if data_root else ROOT / "motel-db"


def export_paths(
    targets: list[Path],
    *,
    db: Path | None = None,
    stage: str = "auto",
    include_restricted: bool = False,
) -> tuple[list[dict], Counter]:
    rows: list[dict] = []
    withheld: Counter = Counter()

    inferred_db = db
    if inferred_db is None:
        for target in targets:
            if is_db_dir(target):
                inferred_db = target
                break
    if inferred_db is None:
        candidate = default_db()
        if candidate.is_dir():
            inferred_db = candidate

    for target in targets:
        if not target.exists():
            raise SystemExit(f"no such file or directory: {target}")
        if is_db_dir(target):
            db_ctx = DatabaseContext(target)
            if stage in ("auto", "linked", "all"):
                for path in sorted((target / "linked_entity").glob("*.y*ml")):
                    _export_linked_file(path, "technology", db_ctx, include_restricted=include_restricted, rows=rows, withheld=withheld)
                for path in sorted((target / "linked_entity_carrier").glob("*.y*ml")):
                    _export_linked_file(path, "carrier", db_ctx, include_restricted=include_restricted, rows=rows, withheld=withheld)
            if stage in ("auto", "staged", "all"):
                skip_mapped = stage == "auto"
                for folder in ("unmapped_entity", "unmapped_carrier_data"):
                    for path in sorted((target / folder).glob("*.y*ml")):
                        _export_staged_file(path, db_ctx, skip_mapped=skip_mapped, include_restricted=include_restricted, rows=rows, withheld=withheld)
        elif target.is_dir():
            if stage == "linked":
                continue
            db_ctx = DatabaseContext(inferred_db)
            for path in sorted((*target.rglob("*.yaml"), *target.rglob("*.yml"))):
                _export_staged_file(path, db_ctx, skip_mapped=False, include_restricted=include_restricted, rows=rows, withheld=withheld)
        else:
            if stage == "linked":
                continue
            db_ctx = DatabaseContext(inferred_db)
            _export_staged_file(target, db_ctx, skip_mapped=False, include_restricted=include_restricted, rows=rows, withheld=withheld)

    return rows, withheld


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Export MOTEL staged or linked records into a flat, copyright-safe CSV table.",
    )
    parser.add_argument(
        "paths", nargs="*",
        help="staging YAML files/directories or a motel-db folder (default: $MOTEL_DATA/motel-db or ./motel-db)",
    )
    parser.add_argument(
        "-o", "--output", default=str(ROOT / "dist" / "motel-values-export.csv"),
        help="output CSV path, or '-' for stdout (default: dist/motel-values-export.csv)",
    )
    parser.add_argument(
        "--db", default=None,
        help="motel-db directory for source-licence and vocabulary lookups",
    )
    parser.add_argument(
        "--stage", choices=("auto", "staged", "linked", "all"), default="auto",
        help="which stage to export from a motel-db directory (default: auto = linked + unmapped staged)",
    )
    parser.add_argument(
        "--include-restricted", action="store_true",
        help="include values whose sources do not permit redistribution (for private local use only)",
    )
    args = parser.parse_args(argv)

    targets = [Path(p) for p in args.paths] if args.paths else [default_db()]
    db_path = Path(args.db).resolve() if args.db else None

    if args.include_restricted:
        print(
            "WARNING: --include-restricted includes non-redistributable values; "
            "for private local use only — do not publish or redistribute.",
            file=sys.stderr,
        )

    rows, withheld = export_paths(
        targets,
        db=db_path,
        stage=args.stage,
        include_restricted=args.include_restricted,
    )

    if args.output == "-":
        writer = csv.DictWriter(sys.stdout, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
        stream = sys.stderr
    else:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        stream = sys.stdout

    total_withheld = sum(withheld.values())
    detail = ", ".join(f"{count} {reason}" for reason, count in sorted(withheld.items()))
    dest = "stdout" if args.output == "-" else str(args.output)
    print(
        f"Exported {len(rows)} row(s) to {dest}"
        + (f" (withheld {total_withheld}: {detail})" if total_withheld else ""),
        file=stream,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
