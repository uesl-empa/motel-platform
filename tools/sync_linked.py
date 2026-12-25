"""
Bring harmonised technology records back in step with their staging records.

harmonise.py turns a staging record into a linked record once and then skips it.
A later correction in staging (a value, a source link, a record taken out) does
not reach linked_entity/ by itself. This script carries it over: for every
staging record that is already mapped it compares the values and source links
with the linked record, rewrites what differs, and leaves everything else as it
is. It creates no IDs, calls no LLM, and never touches the registries.

Usage
-----
    python tools/sync_linked.py --db ../motel-data/motel-db --dry-run
    python tools/sync_linked.py --db ../motel-data/motel-db
    python tools/sync_linked.py --db ../motel-data/motel-db --remove LE_00060

--db is required on purpose: the script writes to the database it names.

--remove deletes a linked record whose staging record was taken out. It refuses
while a staging record still points at the ID. IDs are never reused or
renumbered.

What is carried over
--------------------
- ``value`` of every attribute
- ``sources[].linked_attribute``, resolved to IDs with mapping/source_map.csv
  and mapping/attribute_map.csv
- the parts of ``attribute_notes`` that start with ``Provenance`` or
  ``Corrected``, into the value's ``note``
- ``unmapped_index`` and ``source_ids`` in mapping/unmapped_to_linked.csv

Regenerate linked_entity_human/ afterwards (see its README).

Standard library plus PyYAML.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - dependency guidance
    sys.exit("PyYAML is required: pip install pyyaml")

RATIOS = ("ratios_in", "ratios_out")
CARRIED_NOTES = ("Provenance", "Corrected")


def read_yaml(path: Path) -> list[dict]:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or []


def read_csv(path: Path) -> tuple[list[str], list[dict]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
    return reader.fieldnames, rows


def token(link) -> str:
    """``[unregistered: ratios_in]`` and ``ratios_in`` mean the same thing."""
    text = str(link or "").strip()
    if text.startswith("[unregistered:") and text.endswith("]"):
        return text[len("[unregistered:"):-1].strip()
    return text


def resolve(name: str, table: dict, kind: str, where: str) -> str:
    if name not in table:
        sys.exit(f"{where}: {kind} {name!r} is not in the mapping tables; harmonise it first")
    return table[name]


def carried_note(notes) -> str:
    parts = [part.strip() for part in str(notes or "").split(" | ")]
    return " | ".join(part for part in parts if part.startswith(CARRIED_NOTES))


def expected_sources(record: dict, sources: dict, attributes: dict, where: str) -> list[tuple[str, list[str]]]:
    result = []
    for source in record.get("sources") or []:
        links = [
            link if link == "ALL" or link in RATIOS else resolve(link, attributes, "attribute", where)
            for link in source.get("linked_attribute") or []
        ]
        result.append((resolve(source["source_name"], sources, "source", where), links))
    return result


def sync_record(record: dict, linked: dict, sources: dict, attributes: dict, where: str) -> list[str]:
    """Rewrite what differs in one linked record; returns a line per change."""
    changes = []

    staged = record.get("attributes") or []
    ids = [resolve(a["attribute_name"], attributes, "attribute", where) for a in staged]
    values = linked.get("values") or []
    if ids != [v.get("attribute_id") for v in values]:
        sys.exit(f"{where}: attributes differ from {linked['linked_entity_id']}; not a correction this script can carry over")
    for attribute, value in zip(staged, values):
        name = attribute["attribute_name"]
        if attribute.get("value") != value.get("value"):
            changes.append(f"{name}: {value.get('value')} -> {attribute.get('value')}")
            value["value"] = attribute.get("value")
        note = carried_note(attribute.get("attribute_notes"))
        if note and note not in str(value.get("note") or ""):
            value["note"] = f"{value['note']} | {note}" if value.get("note") else note
            changes.append(f"{name}: note")

    want = expected_sources(record, sources, attributes, where)
    have = [(s["source_id"], [token(link) for link in s.get("linked_attributes") or []])
            for s in linked.get("sources") or []]
    if want != have:
        # Keep the notation the record already uses, so the diff shows only the change.
        wrapped = any(str(link).startswith("[unregistered:")
                      for s in linked.get("sources") or [] for link in s.get("linked_attributes") or [])
        linked["sources"] = [
            {"source_id": source_id,
             "linked_attributes": [f"[unregistered: {link}]" if wrapped and (link in RATIOS or link == "ALL") else link
                                   for link in links]}
            for source_id, links in want
        ]
        changes.append("source links")
    return changes


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--db", required=True, help="the motel-db to update")
    parser.add_argument("--staging", default="unmapped_entity/unmapped_entities_refuel.yaml",
                        help="staging file, relative to --db (default: %(default)s)")
    parser.add_argument("--remove", nargs="+", default=[], metavar="LE_ID",
                        help="linked records to delete because their staging record was taken out")
    parser.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    args = parser.parse_args(argv)

    db = Path(args.db).resolve()
    linked_path = db / "linked_entity" / "linked_entity.yaml"
    map_path = db / "mapping" / "unmapped_to_linked.csv"
    records, linked = read_yaml(db / args.staging), read_yaml(linked_path)
    sources = {r["original_name"]: r["source_id"] for r in read_csv(db / "mapping" / "source_map.csv")[1]}
    attributes = {r["original_name"]: r["attribute_id"] for r in read_csv(db / "mapping" / "attribute_map.csv")[1]}
    columns, rows = read_csv(map_path)
    by_id = {entry["linked_entity_id"]: entry for entry in linked}

    pointers = {}
    for index, record in enumerate(records):
        state = record.get("harmonisation_record") or {}
        if state.get("mapping_status") == "mapped":
            pointers[state["linked_entity_id"]] = index
    for identifier in args.remove:
        if identifier in pointers:
            sys.exit(f"{identifier} still belongs to staging record {pointers[identifier]}; take that out first")
        if identifier not in by_id:
            sys.exit(f"{identifier} is not in {linked_path}")

    changed = 0
    for identifier, index in pointers.items():
        where = f"{args.staging}[{index}] {records[index]['technology_name']}"
        if identifier not in by_id:
            sys.exit(f"{where}: {identifier} is not in {linked_path}")
        changes = sync_record(records[index], by_id[identifier], sources, attributes, where)
        if changes:
            changed += 1
            print(f"  {identifier} {records[index]['technology_name']}: {'; '.join(changes)}")

    kept = []
    for row in rows:
        identifier = row["linked_entity_id"]
        if identifier in args.remove:
            continue
        if identifier in pointers:
            row["unmapped_index"] = pointers[identifier]
            ids = list(dict.fromkeys(s["source_id"] for s in by_id[identifier]["sources"]))
            if json.loads(row["source_ids"]) != ids:
                row["source_ids"] = json.dumps(ids)
        kept.append(row)
    linked = [entry for entry in linked if entry["linked_entity_id"] not in args.remove]

    print(f"{changed} linked record(s) updated, {len(args.remove)} removed, {len(linked)} in total")
    if args.dry_run:
        print("dry run: nothing written")
        return 0
    linked_path.write_text(yaml.safe_dump(linked, allow_unicode=True, sort_keys=False), encoding="utf-8")
    with map_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(kept)
    return 0


if __name__ == "__main__":
    sys.exit(main())
