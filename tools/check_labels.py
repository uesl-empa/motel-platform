"""
Check that the technology and process labels of motel-db fit the records behind them.

Harmonisation gives every technology name of a source an entry in
secondary/technology.csv and one in secondary/process.csv. A wrong lookup gives
a hydrogen plant the process "Methane-Fueled ...", or files a home battery and
a grid battery as one technology. Every ID still resolves then, so the checks on
references do not see it. This script does.

It is standalone (standard library plus PyYAML), like tools/validate_unmapped.py.

Usage
-----
    python tools/check_labels.py                  # $MOTEL_DATA/motel-db, else motel-db/
    python tools/check_labels.py path/to/motel-db

Exit status 1 when a label does not fit, 0 otherwise.

The checks
----------
For each technology name of a source, the labels (technology name and variant,
process name) are compared with the carriers its linked records list:

- ``input``: a substance named in a label is a carrier of the record, and the
  fuel in "X-fueled" or "X-fired" is one of its inputs
- ``output``: what the label promises is an output: electricity, heat, cooling,
  the product in "... to X" or "X production", CO2 for a plant with capture
- ``use``: a label for buildings has an output used in buildings, a label for
  industry has none
- ``carriers``: the feedstocks and products of the process are the inputs and
  outputs of the record
- ``process``: the main process of the technology is the process of its records
- ``shared``: two source names do not share one technology or process
- ``name``: two entries do not carry the same name
- ``lookup``: mapping/process_map.csv records the inputs and outputs of each
  process, so that the next run cannot look a process up by its name alone

Exceptions
----------
Sometimes sharing is right, or the source contradicts itself. Such cases are
listed in mapping/label_exceptions.csv with the columns ``check``, ``entry_id``
(the technology or process), ``original_names`` (separated by "; "), and
``reason``. An exception without a reason, or one that no longer matches
anything, is a problem too, so the list stays short and true.

Limits
------
A label is only judged by the words in SUBSTANCES and PROMISES; a word that is
not listed there is not checked. Records without carriers (storage, in today's
data) are only covered by ``shared``, ``process``, and ``name``.
"""

from __future__ import annotations

import argparse
import ast
import csv
import os
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

try:
    import yaml
except ImportError:  # pragma: no cover - dependency guidance
    sys.exit("PyYAML is required: pip install pyyaml")


ROOT = Path(__file__).resolve().parents[1]
EXCEPTIONS = Path("mapping") / "label_exceptions.csv"

# Substances a label can name. The same words find them in carrier names.
SUBSTANCES = {
    "ammonia": r"ammonia|nh3",
    "methane": r"methane|ch4|natural gas|gas fired",
    "hydrogen": r"hydrogen|h2",
    "syngas": r"syngas",
    "wood": r"wood|woody",
    "wet biomass": r"wet biomass",
    "biomass": r"(?<!wet )biomass",
    "waste": r"municipal(?: solid)?(?: waste)?|msw",
    "oil": r"(?<!cooking )oil|hydrocarbon c12",
    "cooking oil": r"cooking oil",
    "methanol": r"methanol|meoh",
    "carbon monoxide": r"co|carbon monoxide",
    "carbon dioxide": r"co2|carbon dioxide",
    "biochar": r"biochar",
    "uranium": r"uranium|u235|nuclear",
    "geothermal heat": r"geothermal",
    "sunlight": r"solar|photovoltaic|pv",
    "wind": r"wind",
}
# Named together, or in place of each other: (all of these) or (any of these).
ALL_OF = {"syngas": ("hydrogen", "carbon monoxide")}
ANY_OF = {"biomass": ("wood", "wet biomass")}

# Outputs a label can promise: words in the label, words in the carrier name.
PROMISES = {
    "electricity": (r"electricity(?! storage)|power plant|power generation|chp|heat and power",
                    r"electricity"),
    "heat": (r"boiler|heater|heating|and heat|chp|heat and power", r"heat|thermal energy"),
    "cooling": (r"cooling|air conditioning", r"cooling"),
    "captured CO2": (r"ccs|carbon capture|co2 capture", r"co2|carbon dioxide"),
}
IN_BUILDINGS = r"buildings?|residential|home|domestic"
IN_INDUSTRY = r"industry|industrial|process heat"
USED_IN_BUILDINGS = r"buildings?|space cooling|space heating"


class Problem(NamedTuple):
    check: str
    entry_id: str
    names: tuple
    message: str

    def __str__(self):
        subject = " ".join(part for part in (self.entry_id, ", ".join(self.names)) if part)
        return f"[{self.check}] {subject or 'motel-db'}: {self.message}"


def words(text) -> str:
    """Lower-case words of a label: 'GasFiredBoiler' and 'Gas-Fired Boiler' read the same."""
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def found(pattern: str, text: str) -> bool:
    return re.search(rf"\b(?:{pattern})\b", text) is not None


def substances(text: str) -> set:
    return {name for name, pattern in SUBSTANCES.items() if found(pattern, text)}


def present(substance: str, carriers: set) -> bool:
    """True when the substances of the carriers include the named one."""
    if substance in carriers:
        return True
    if substance in ALL_OF:
        return all(part in carriers for part in ALL_OF[substance])
    return any(part in carriers for part in ANY_OF.get(substance, ()))


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def read_list(value) -> list[str]:
    """A list as process.csv writes it: "['CH4', 'O2']"."""
    try:
        items = ast.literal_eval(str(value or "[]"))
    except (SyntaxError, ValueError):
        return []
    return [str(item) for item in items] if isinstance(items, (list, tuple)) else []


class Database:
    """The labels of motel-db and, per source name, the entries and carriers of its records."""

    def __init__(self, db: Path):
        self.technologies = {row["tech_id"]: row for row in read_csv(db / "secondary" / "technology.csv")}
        self.processes = {row["process_id"]: row for row in read_csv(db / "secondary" / "process.csv")}
        self.carriers = {row["carrier_id"]: words(row["carrier_name"])
                         for row in read_csv(db / "controlled_vocabulary" / "carrier.csv")}
        self.carrier_ids = {row["original_name"]: row["carrier_id"]
                            for row in read_csv(db / "mapping" / "carrier_map.csv")}
        self.process_map = read_csv(db / "mapping" / "process_map.csv")
        self.exceptions = read_csv(db / EXCEPTIONS)

        source_name = {row["linked_entity_id"]: row["technology_name"]
                       for row in read_csv(db / "mapping" / "unmapped_to_linked.csv")}
        path = db / "linked_entity" / "linked_entity.yaml"
        loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
        records = yaml.load(path.read_text(encoding="utf-8"), loader) if path.exists() else []

        self.names_of_record = {}
        self.entries = defaultdict(lambda: {"tech_id": set(), "process_id": set(),
                                            "inputs": set(), "outputs": set()})
        for record in records or []:
            record_id = record.get("linked_entity_id")
            name = source_name.get(record_id, record_id)
            self.names_of_record[record_id] = name
            entry = self.entries[name]
            for field in ("tech_id", "process_id"):
                if record.get(field):
                    entry[field].add(record[field])
            for side in ("inputs", "outputs"):
                entry[side].update(flow["carrier_id"] for flow in
                                   (record.get("balancing") or {}).get(side) or []
                                   if flow.get("carrier_id"))

    def carrier_words(self, carrier_ids: set) -> str:
        return " | ".join(sorted(self.carriers.get(carrier_id, "") for carrier_id in carrier_ids))


def check_label(name: str, entry_id: str, label: str, inputs: str, outputs: str) -> list[Problem]:
    """Compare one label with the carriers of the records of one source name."""
    problems = []
    text = words(label)
    supplied, produced = substances(inputs), substances(outputs)

    def report(check, message):
        problems.append(Problem(check, entry_id, (name,), f"{label!r} {message}"))

    for substance in sorted(substances(text)):
        pattern = SUBSTANCES[substance]
        if found(rf"(?:{pattern}) (?:fueled|fuelled|fired)|gas fired", text) and \
                not present(substance, supplied):
            report("input", f"says {substance} is the fuel, but the inputs are: {inputs}")
        elif found(rf"to (?:{pattern})|(?:{pattern}) (?:production|synthesis)", text) and \
                not present(substance, produced):
            report("output", f"says {substance} is the product, but the outputs are: {outputs}")
        elif not present(substance, supplied | produced):
            report("input", f"names {substance}, but the carriers are: {inputs} -> {outputs}")

    for promise, (pattern, carrier_pattern) in PROMISES.items():
        if found(pattern, text) and not found(carrier_pattern, outputs):
            report("output", f"promises {promise}, but the outputs are: {outputs}")

    in_buildings = found(USED_IN_BUILDINGS, outputs)
    if found(IN_BUILDINGS, text) and not in_buildings:
        report("use", f"is for buildings, but the outputs are: {outputs}")
    if found(IN_INDUSTRY, text) and in_buildings:
        report("use", f"is for industry, but the outputs are: {outputs}")
    return problems


def check_entry(name: str, entry: dict, data: Database) -> list[Problem]:
    """All checks that need only the records of one source name."""
    problems = []
    has_carriers = bool(entry["inputs"] and entry["outputs"])
    inputs, outputs = data.carrier_words(entry["inputs"]), data.carrier_words(entry["outputs"])

    for tech_id in sorted(entry["tech_id"]):
        technology = data.technologies.get(tech_id, {})
        if has_carriers:
            for field in ("technology_name", "technology_variant"):
                problems += check_label(name, tech_id, technology.get(field) or "", inputs, outputs)
        main_process = technology.get("main_process")
        if main_process and entry["process_id"] - {main_process}:
            problems.append(Problem("process", tech_id, (name,),
                                    f"the main process is {main_process}, but its records use "
                                    f"{', '.join(sorted(entry['process_id']))}"))

    for process_id in sorted(entry["process_id"]) if has_carriers else ():
        process = data.processes.get(process_id, {})
        problems += check_label(name, process_id, process.get("process_name") or "", inputs, outputs)
        for field, side in (("feedstocks", "inputs"), ("products", "outputs")):
            listed = read_list(process.get(field))
            # A process of a storage lists plain words ("water"), which are not checked.
            known = {data.carrier_ids.get(code) for code in listed}
            if known and None not in known and known != entry[side]:
                problems.append(Problem(
                    "carriers", process_id, (name,),
                    f"the {field} of the process are {data.carrier_words(known)}, but the "
                    f"{side} of the record are {data.carrier_words(entry[side])}"))
    return problems


def check_sharing(data: Database) -> list[Problem]:
    """Entries used by more than one source name, and names used by more than one entry."""
    problems = []
    for field, registry, label in (("tech_id", data.technologies, "technology_name"),
                                   ("process_id", data.processes, "process_name")):
        users = defaultdict(set)
        for name, entry in data.entries.items():
            for entry_id in entry[field]:
                users[entry_id].add(name)
        for entry_id, names in sorted(users.items()):
            if len(names) > 1:
                problems.append(Problem("shared", entry_id, tuple(sorted(names)),
                                        f"share {registry.get(entry_id, {}).get(label)!r}"))
        same = defaultdict(list)
        for entry_id, row in registry.items():
            same[words(row.get(label))].append(entry_id)
        for text, entry_ids in sorted(same.items()):
            if len(entry_ids) > 1:
                names = sorted({name for entry_id in entry_ids for name in users[entry_id]})
                problems.append(Problem("name", entry_ids[0], tuple(names),
                                        f"{', '.join(entry_ids)} all have the name {text!r}"))
    return problems


def apply_exceptions(problems: list[Problem], exceptions: list[dict]) -> list[Problem]:
    """Drop the problems the exception list explains; report exceptions that explain nothing."""
    listed = {}
    for row in exceptions:
        names = tuple(sorted(name.strip() for name in (row.get("original_names") or "").split(";")
                             if name.strip()))
        key = ((row.get("check") or "").strip(), (row.get("entry_id") or "").strip(), names)
        listed[key] = (row.get("reason") or "").strip()

    used, kept = set(), []
    for problem in problems:
        key = (problem.check, problem.entry_id, tuple(sorted(problem.names)))
        # The feedstocks and products of a shared process cover every name that shares it.
        shared = problem.check == "carriers" and any(
            reason and check == "shared" and entry_id == problem.entry_id and set(problem.names) <= set(names)
            for (check, entry_id, names), reason in listed.items()
        )
        if listed.get(key):
            used.add(key)
        elif not shared:
            kept.append(problem)
    for key, reason in listed.items():
        check, entry_id, names = key
        if not reason:
            kept.append(Problem("exception", entry_id, names, f"'{check}' is listed without a reason"))
        elif key not in used:
            kept.append(Problem("exception", entry_id, names,
                                f"'{check}' is listed, but no longer needed; remove it"))
    return kept


def check_labels(db: Path, record_ids=None) -> list[Problem]:
    """
    Check the labels of a motel-db; an empty list means that every label fits.

    With ``record_ids``, only problems that concern the source names of these
    linked records are returned, for example the ones a run has just created.
    """
    data = Database(Path(db))
    problems = [problem for name, entry in data.entries.items()
                for problem in check_entry(name, entry, data)]
    problems += check_sharing(data)
    if data.process_map and "input_carriers" not in data.process_map[0]:
        problems.append(Problem("lookup", "", (),
                                "process_map.csv does not record inputs and outputs, so the next "
                                "run would look a process up by its name alone"))
    problems = apply_exceptions(problems, data.exceptions)
    if record_ids is not None:
        selected = {data.names_of_record.get(record_id) for record_id in record_ids}
        problems = [problem for problem in problems if selected & set(problem.names)]
    return problems


def default_db() -> Path:
    data_root = os.environ.get("MOTEL_DATA", "").strip()
    return Path(data_root).expanduser() / "motel-db" if data_root else ROOT / "motel-db"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check that the labels of motel-db fit its records.")
    parser.add_argument("db", nargs="?", default=str(default_db()),
                        help="database to check (default: $MOTEL_DATA/motel-db, else <repo>/motel-db)")
    args = parser.parse_args(argv)
    db = Path(args.db).resolve()
    if not (db / "secondary" / "technology.csv").exists():
        raise SystemExit(f"{db} is not a motel-db")

    problems = check_labels(db)
    for problem in problems:
        print(f"  {problem}")
    exceptions = len(read_csv(db / EXCEPTIONS))
    names = {name for problem in problems for name in problem.names}
    print(f"\n{db}: {len(problems)} problem(s) in {len(names)} source name(s), "
          f"{exceptions} listed exception(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
