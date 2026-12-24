"""
Build one table that says, for every reFuel value, where the number comes from.

The database links each value to a source. That says which document somebody
named, not that the number is in it. This script writes a table with one row per
value and keeps the two apart: a value counts as verified only when a findings
file records the place and the words in the document that give it.

It never changes the database. What was found while reading the documents is
entered by hand in the findings file; everything else in the table is rebuilt
from the database, the workbooks, and that file.

Usage
-----
    python tools/refuel_sources.py build      # table and Excel file
    python tools/refuel_sources.py check      # table = database, findings sound
    python tools/refuel_sources.py counts     # values per status

All input is private. MOTEL_DATA must name a checkout of motel-data, or pass
--data. File names, sheet names, and column positions are read from
trace/refuel_sources_settings.yaml there, so that nothing about the workbooks is
written in this public script.

Status of a value
-----------------
- ``verified``: the number was found in the source, at the place given
- ``derived, verified``: a formula gives the number from verified values
- ``derived, conversion assumed``: the document holds the figures, but the number
  follows only with a factor that no document states, such as an exchange rate
- ``source named, not checked``: nobody has looked, or the document is closed
- ``source named, number not found there``: somebody looked, and it is not there
- ``reFuel's own``: a rating, assumption, or model setting reFuel states as its own
- ``placeholder``: stands for "no information"
- ``unknown``: nobody can say where it comes from

A value without a finding gets the status the database supports, which is never
one of the verified ones. A calculated value is as good as its weakest input.

The findings file
-----------------
One row can cover several values: ``years`` and ``parameters`` are lists
separated by ``;``, and ``*`` means all. ``value``, when given, must equal the
value in the database, so a finding cannot outlive a correction. When two rows
match, the one with more fields named wins. ``formula`` is arithmetic on numbers
and parameter names of the same record; ``check`` recomputes it. Without a
``status``, a value with a formula takes the status of its weakest input. ``file`` and
``quote`` name a saved open document and words in it; ``check`` looks them up.

Needs PyYAML, and openpyxl for ``build``.
"""

from __future__ import annotations

import argparse
import ast
import csv
import operator
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - dependency guidance
    sys.exit("PyYAML is required: pip install pyyaml")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_release  # noqa: E402 - the rule for what may be published

SETTINGS = "trace/refuel_sources_settings.yaml"
# The C loader reads the same YAML about ten times faster; not every install has it.
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

VERIFIED = "verified"
DERIVED = "derived, verified"
ASSUMED = "derived, conversion assumed"
NOT_CHECKED = "source named, not checked"
NOT_FOUND = "source named, number not found there"
OWN = "reFuel's own"
PLACEHOLDER = "placeholder"
UNKNOWN = "unknown"
# From best to worst; also the order in every summary.
STATUSES = (VERIFIED, DERIVED, ASSUMED, OWN, PLACEHOLDER, NOT_CHECKED, NOT_FOUND, UNKNOWN)
CODES = {VERIFIED: "V", DERIVED: "D", ASSUMED: "A", OWN: "O", PLACEHOLDER: "P",
         NOT_CHECKED: "N", NOT_FOUND: "X", UNKNOWN: "U"}
COLOURS = {VERIFIED: "A9D18E", DERIVED: "D5E8C6", ASSUMED: "F4F1A6", OWN: "BDD7EE", PLACEHOLDER: "D9D9D9",
           NOT_CHECKED: "FFE699", NOT_FOUND: "F4B183", UNKNOWN: "E67C73"}
HOW = ("stated", "calculated", "interpolated between years", "assumption", "own rating",
       "placeholder", "unknown")
WRAPPED = ("note", "quote", "what is known", "possible source", "workbook comment", "what was read", "title")
RELINK = ("", "fine", "doubtful", "wrong", "not checked")

COLUMNS = [
    "technology", "year", "parameter", "scenario", "value", "unit",
    "status", "how_obtained", "formula",
    "source_id", "source", "source_title", "source_link",
    "found_in", "place", "quote", "conversion", "possible_source",
    "may_be_published", "publication_reason",
    "workbook_cell", "original_cell", "original_value", "original_formula",
    "workbook_comment", "workbook_remark",
    "relinked_in_bulk", "checked_on", "note",
]
FINDING_COLUMNS = [
    "technology", "years", "parameters", "value", "status", "how_obtained", "formula",
    "source", "place", "quote", "file", "conversion", "possible_source",
    "relink", "checked_on", "note",
]


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def text(value) -> str:
    return "" if value is None else re.sub(r"\s+", " ", str(value)).strip()


def number(value) -> float | None:
    """The number a value starts with; ``12 EUR/x`` gives 12, a range gives None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = re.fullmatch(r"\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*([A-Za-z].*)?", str(value))
    return float(match.group(1)) if match else None


def same(a, b) -> bool:
    x, y = number(a), number(b)
    if x is not None and y is not None:
        return abs(x - y) <= 1e-9 * max(abs(x), abs(y), 1e-12)
    return text(a) == text(b)


def split(value) -> list[str]:
    return [part.strip() for part in str(value or "").split(";") if part.strip()]


def read_yaml(path: Path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=LOADER)


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
             ast.Div: operator.truediv, ast.Pow: operator.pow, ast.USub: operator.neg}


def compute(formula: str, values: dict) -> float:
    """Arithmetic on numbers and parameter names, and round(x, digits); nothing else is accepted."""
    def walk(node):
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name):
            found = number(values.get(node.id))
            if found is None:
                raise ValueError(f"no number for {node.id}")
            return found
        if isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
            return OPERATORS[type(node.op)](walk(node.left), walk(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in OPERATORS:
            return OPERATORS[type(node.op)](walk(node.operand))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "round":
            value, digits = (*(walk(a) for a in node.args), 0.0)[:2]
            return round(value, int(digits))
        raise ValueError("only numbers, parameter names, round, and + - * / ** are allowed")
    return walk(ast.parse(formula, mode="eval"))


def names_in(formula: str) -> list[str]:
    return sorted({n.id for n in ast.walk(ast.parse(formula, mode="eval"))
                   if isinstance(n, ast.Name) and n.id != "round"})


def gives(formula: str, values: dict, value) -> bool:
    """Whether the formula gives the value, allowing for the digits it is written with."""
    target = number(value)
    if target is None:
        return False
    digits = re.match(r"\s*[-+]?\d+(?:\.(\d+))?", str(value))
    step = 10.0 ** -len(digits.group(1) or "") if digits else 1.0
    try:
        result = compute(formula, values)
    except (ValueError, SyntaxError, ZeroDivisionError):
        return False
    return abs(result - target) <= max(0.501 * step, 1e-6 * abs(target))


# --------------------------------------------------------------------------- #
# Input
# --------------------------------------------------------------------------- #

class Data:
    """The private data checkout, opened through its settings file."""

    def __init__(self, root: Path):
        self.root = root
        path = root / SETTINGS
        if not path.exists():
            sys.exit(f"{path} not found; --data or MOTEL_DATA must name a checkout of motel-data")
        self.settings = read_yaml(path)
        self.registry = build_release.Registry(root / "motel-db")

    def path(self, name: str) -> Path:
        return self.root / self.settings["files"][name]

    def records(self) -> list[dict]:
        return read_yaml(self.path("staging"))

    def sources(self) -> dict[str, dict]:
        """Registry row of each source, by the name staging uses."""
        rows = {row["source_id"]: row for row in read_csv(self.path("source_registry"))}
        return {row["original_name"]: rows[row["source_id"]]
                for row in read_csv(self.path("source_names")) if row["source_id"] in rows}


def scenario_of(attribute: dict) -> str:
    match = re.search(r"climate scenario:\s*(\S+)", attribute.get("uncertainty_notes") or "")
    return match.group(1) if match else ""


def key_of(record: dict, attribute: dict) -> tuple[str, str, str, str]:
    year = attribute.get("time_index") or record["scope"].get("temporal_scope")
    return (record["technology_name"], text(year), attribute["attribute_name"], scenario_of(attribute))


class Workbooks:
    """The cell behind each value, in the ingested workbook and in the original one."""

    def __init__(self, data: Data):
        try:
            import openpyxl
        except ImportError:  # pragma: no cover - dependency guidance
            sys.exit("openpyxl is required for build: pip install openpyxl")
        clean, original = data.settings["clean"], data.settings["original"]
        self.settings = data.settings
        self.clean = openpyxl.load_workbook(data.root / clean["file"], data_only=True)
        self.values = openpyxl.load_workbook(data.root / original["file"], data_only=True)
        self.formulas = openpyxl.load_workbook(data.root / original["file"])
        self.prefix = re.compile(original["comment_prefix"])
        self.headers = {
            sheet: {text(cell.value): cell.column_letter for cell in self.clean[sheet][row] if cell.value}
            for sheet, row in clean["header_rows"].items()}
        self.rows = {(r["technology"], r["year"]): r for r in read_csv(data.path("rows"))}

    def cells(self, key: tuple, record_year: str) -> dict:
        technology, year, parameter, scenario = key
        row = self.rows.get((technology, record_year))
        found = {"workbook_cell": "", "original_cell": "", "original_value": "", "original_formula": "",
                 "workbook_comment": "", "workbook_remark": "", "clean_value": None}
        if not row:
            return found
        header = (self.settings["clean"]["scenario_header"].format(scenario=scenario, year=year)
                  if scenario else parameter)
        letter = self.headers[row["sheet"]].get(header)
        if letter:
            found["workbook_cell"] = f"{row['sheet']}!{letter}{row['row']}"
            found["clean_value"] = self.clean[row["sheet"]][f"{letter}{row['row']}"].value
        if not row["original_sheet"]:
            return found
        sheet, line = row["original_sheet"], row["original_row"]
        letter = self.settings["original"]["columns"][sheet].get(header)
        if letter:
            cell = self.formulas[sheet][f"{letter}{line}"]
            found["original_cell"] = f"{sheet}!{letter}{line}"
            found["original_value"] = text(self.values[sheet][f"{letter}{line}"].value)
            if isinstance(cell.value, str) and cell.value.startswith("="):
                found["original_formula"] = cell.value[1:]
            if cell.comment:
                found["workbook_comment"] = text(self.prefix.sub("", cell.comment.text))
        remarks = [text(self.values[sheet][f"{column}{line}"].value)
                   for column in self.settings["original"]["remarks"].get(sheet, [])]
        found["workbook_remark"] = " | ".join(r for r in remarks if r)
        return found


class Findings:
    """What was found in the documents, matched to the values it covers."""

    def __init__(self, path: Path):
        self.rows = read_csv(path)
        self.used: Counter = Counter()

    def match(self, key: tuple, value) -> dict | None:
        technology, year, parameter, _ = key
        best, score = None, -1
        for index, row in enumerate(self.rows):
            if row["technology"] not in ("*", technology):
                continue
            years, parameters = split(row["years"]) or ["*"], split(row["parameters"]) or ["*"]
            if years != ["*"] and year not in years:
                continue
            if parameters != ["*"] and parameter not in parameters:
                continue
            if text(row["value"]) and not same(row["value"], value):
                continue
            points = (4 * (row["technology"] != "*") + 2 * (parameters != ["*"])
                      + 1 * (years != ["*"]) + 1 * bool(text(row["value"])))
            if points > score:
                best, score = index, points
        if best is None:
            return None
        self.used[best] += 1
        return self.rows[best]


# --------------------------------------------------------------------------- #
# The table
# --------------------------------------------------------------------------- #

def unit_of(settings: dict, technology: str, attribute: dict) -> str:
    match = re.search(r"lca_unit:\s*([^|]+)", attribute.get("attribute_notes") or "")
    if match and attribute["attribute_name"] == "embedded_carbon":
        return match.group(1).strip()
    mass = settings["mass_flow"]
    if technology in mass["technologies"] and attribute["attribute_name"] in mass["units"]:
        return mass["units"][attribute["attribute_name"]]
    return settings["units"].get(attribute["attribute_name"], "")


def supported(settings: dict, parameter: str, value, names: list[str]) -> tuple[str, str]:
    """Status and origin that the database alone supports, before any finding."""
    documents = [n for n in names if n != settings["self_source"]
                 and n not in settings["own_sources"] and n not in settings["method_sources"]]
    if parameter in settings["placeholder_zero"] and number(value) == 0:
        return PLACEHOLDER, "placeholder"
    if text(value).lower() in settings["placeholder_text"]:
        return PLACEHOLDER, "placeholder"
    if documents:
        if any(n in settings["method_sources"] for n in names):
            return NOT_CHECKED, "interpolated between years"
        if all(n in settings["calculated_sources"] for n in documents):
            return NOT_CHECKED, "calculated"
        return NOT_CHECKED, "stated"
    if any(n in settings["own_sources"] for n in names):
        return OWN, "assumption"
    if parameter in settings["own_parameters"]:
        return OWN, "own rating" if parameter != "storage_carrier" else "assumption"
    return UNKNOWN, "unknown"


def derive(settings: dict, rows: dict[str, dict]) -> None:
    """
    Mark values that follow from others of the same record.

    A finding that names a status stands. Otherwise the value takes the status of
    its weakest input, and counts as derived and verified when all are verified.
    """
    values = {name: row["value"] for name, row in rows.items()}
    for rule in settings["derivations"]:
        row = rows.get(rule["parameter"])
        if not row or row["_fixed"] or row["formula"] or not number(row["value"]):
            continue
        if rule["needs_formula"] and not row["original_formula"]:
            continue
        inputs = names_in(rule["formula"])
        if any(name not in rows or rows[name]["formula"] == rule["formula"] for name in inputs):
            continue
        # The value an input was itself calculated from cannot confirm that input.
        if any(rule["parameter"] in names_in(rows[name]["formula"]) for name in inputs if rows[name]["formula"]):
            continue
        if gives(rule["formula"], values, row["value"]):
            row["formula"], row["how_obtained"] = rule["formula"], "calculated"
            row["_inherits"] = True


def inherit(rows: dict[str, dict]) -> None:
    """Give calculated values the status of their weakest input."""
    for _ in range(3):
        for row in rows.values():
            if not row["_inherits"]:
                continue
            states = [rows[name]["status"] for name in names_in(row["formula"])] or [row["status"]]
            worst = max(states, key=STATUSES.index)
            row["status"] = DERIVED if worst in (VERIFIED, DERIVED) else worst
            if row["status"] in (DERIVED, ASSUMED):
                found = [split(row["found_in"])] + [split(rows[name]["found_in"]) for name in names_in(row["formula"])]
                row["found_in"] = "; ".join(dict.fromkeys(name for part in found for name in part))
            elif not row["note"] and names_in(row["formula"]):
                weak = [name for name in names_in(row["formula"]) if rows[name]["status"] == worst]
                row["note"] = f"calculated from {' and '.join(weak)}, whose status it takes over"


def build_rows(data: Data, workbooks) -> tuple[list[dict], Findings, list[str]]:
    settings, registry = data.settings, data.sources()
    findings = Findings(data.path("findings"))
    relinked = {(r["technology"], r["year"], r["attribute"]) for r in read_csv(data.path("relinked"))}
    table, differences = [], []
    for record in data.records():
        cover = data.registry.staging_sources(record)
        titles = {s["source_name"]: s for s in record.get("sources") or []}
        rows: dict[str, dict] = {}
        for attribute in record.get("attributes") or []:
            key, value = key_of(record, attribute), attribute.get("value")
            technology, year, parameter, scenario = key
            linked = [(name, decision) for name, decision, links in cover
                      if parameter in links or build_release.ALL in links]
            names = [name for name, _ in linked]
            row = dict.fromkeys(COLUMNS, "")
            row.update(technology=technology, year=year, parameter=parameter, scenario=scenario,
                       value=text(value), unit=unit_of(settings, technology, attribute),
                       _fixed=False, _inherits=False)
            row["status"], row["how_obtained"] = supported(settings, parameter, value, names)

            reason = build_release.verdict([decision for _, decision in linked])
            if reason is None and parameter in build_release.PLACEHOLDER_ATTRIBUTES and number(value) == 0:
                reason = "placeholder"
            row["may_be_published"] = "yes" if reason is None else "no"
            row["publication_reason"] = {
                None: "", "no_source": "no source linked", "placeholder": "placeholder, withheld from the release",
                "not_permitted": "the source does not permit it",
                "unknown": "permission not decided yet"}[reason]

            cells = workbooks.cells(key, text(record["scope"].get("temporal_scope")))
            clean_value = cells.pop("clean_value")
            row.update(cells)
            if not cells["workbook_cell"]:
                differences.append(f"{technology} {year} {parameter}: no cell in the ingested workbook")
            elif not same(clean_value, value) and text(clean_value) != text(value):
                differences.append(
                    f"{technology} {year} {parameter}: database {text(value)}, ingested workbook {text(clean_value)}")

            if (technology, year, parameter) in relinked:
                row["relinked_in_bulk"] = "not checked"
            finding = findings.match(key, value)
            if finding:
                for field in ("how_obtained", "formula", "place", "quote", "conversion",
                              "possible_source", "checked_on", "note"):
                    if text(finding[field]):
                        row[field] = text(finding[field])
                if text(finding["status"]):
                    row["status"], row["_fixed"] = text(finding["status"]), True
                elif text(finding["formula"]):
                    row["_inherits"] = True
                if text(finding["relink"]) and row["relinked_in_bulk"]:
                    row["relinked_in_bulk"] = text(finding["relink"])
                if text(finding["source"]):
                    names = split(finding["source"]) + [
                        n for n in names if n not in split(finding["source"]) and n != settings["self_source"]]
                document = settings["document_sources"].get(text(finding["file"]), "")
                if document and text(finding["status"]) not in (NOT_FOUND, NOT_CHECKED):
                    row["found_in"] = document
            row["source"] = "; ".join(names)
            known = [registry.get(name, {}) for name in names]
            row["source_id"] = "; ".join(k.get("source_id", "") or "not in the database" for k in known)
            row["source_title"] = " | ".join(
                text(titles.get(name, {}).get("source_description") or k.get("source_description"))
                for name, k in zip(names, known))
            row["source_link"] = " ; ".join(k.get("link", "") for k in known if k.get("link"))
            rows[parameter if not scenario else f"{parameter}|{scenario}|{year}"] = row
        derive(settings, rows)
        inherit(rows)
        table.extend(rows.values())
    return table, findings, differences


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #

def write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def group_of(settings: dict, parameter: str) -> str:
    for name, members in settings["parameter_groups"].items():
        if parameter in members:
            return name
    return "other"


def source_rows(data: Data, table: list[dict]) -> list[dict]:
    """
    One row per source: how many values name it, and what came of checking them.

    A value can name several sources. It counts as verified only for the one that
    holds the number, and as not found only for those that could be read.
    """
    registry, access = data.sources(), data.settings.get("source_access") or {}
    counts: dict[str, Counter] = defaultdict(Counter)
    for row in table:
        for name in split(row["source"]):
            status = row["status"]
            if status in (VERIFIED, DERIVED, ASSUMED) and name not in split(row["found_in"]):
                status = "other"
            elif status == NOT_FOUND and (access.get(name) or {}).get("access") != "open":
                status = NOT_CHECKED
            counts[name][status] += 1
            counts[name]["values"] += 1
    result = []
    for name, count in sorted(counts.items(), key=lambda item: -item[1]["values"]):
        entry, reach = registry.get(name, {}), access.get(name) or {}
        result.append({
            "source_id": entry.get("source_id", "not in the database"), "source": name,
            "title": entry.get("source_description", ""), "link": entry.get("link", ""),
            "values": count["values"], "verified": count[VERIFIED], "derived, verified": count[DERIVED],
            "derived, conversion assumed": count[ASSUMED],
            "number not found": count[NOT_FOUND], "not checked": count[NOT_CHECKED],
            "own, placeholder, unknown, or found in another source": count["values"] - sum(count[s] for s in (VERIFIED, DERIVED, ASSUMED, NOT_FOUND, NOT_CHECKED)),
            "open or closed": reach.get("access", "not looked at yet"),
            "what was read": reach.get("read", ""),
            "licence": entry.get("source_licence", ""),
            "may be redistributed": entry.get("redistribution_permitted", "")})
    return result


def gap_rows(data: Data, table: list[dict]) -> list[dict]:
    """Values nobody can stand behind, grouped, the ones that matter most first."""
    settings = data.settings
    order = {name: index for index, name in enumerate(settings["parameter_order"])}
    grouped: dict[tuple, dict] = {}
    for row in table:
        if row["status"] not in (UNKNOWN, NOT_FOUND, NOT_CHECKED, ASSUMED):
            continue
        key = (row["technology"], row["parameter"], row["status"], row["source"], row["note"],
               row["possible_source"])
        entry = grouped.setdefault(key, {
            "importance": group_of(settings, row["parameter"]), "technology": row["technology"],
            "parameter": row["parameter"], "years": [], "values": [], "count": 0,
            "unit": row["unit"], "status": row["status"], "source named": row["source"],
            "what is known": row["note"], "workbook comment": row["workbook_comment"],
            "possible source": row["possible_source"]})
        entry["count"] += 1
        if row["year"] not in entry["years"]:
            entry["years"].append(row["year"])
        if row["value"] not in entry["values"]:
            entry["values"].append(row["value"])
    groups = [*settings["parameter_groups"], "other"]
    severity = {UNKNOWN: 0, NOT_FOUND: 0, NOT_CHECKED: 1, ASSUMED: 2}
    ranked = sorted(grouped.values(), key=lambda e: (
        severity[e["status"]], groups.index(e["importance"]), order.get(e["parameter"], 99), e["technology"]))
    for entry in ranked:
        entry["years"] = ", ".join(entry["years"])
        shown = entry["values"][:8]
        entry["values"] = ", ".join(shown) + (" ..." if len(entry["values"]) > 8 else "")
    return ranked


def write_workbook(data: Data, table: list[dict], path: Path) -> None:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = openpyxl.Workbook()
    fills = {status: PatternFill("solid", fgColor=colour) for status, colour in COLOURS.items()}
    head = PatternFill("solid", fgColor="1F3864")

    def sheet(title: str, columns: list[str], rows: list[dict], widths: dict, start: int = 1):
        ws = book.create_sheet(title)
        for index, name in enumerate(columns, 1):
            cell = ws.cell(start, index, name.replace("_", " "))
            cell.font, cell.fill = Font(bold=True, color="FFFFFF"), head
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            ws.column_dimensions[get_column_letter(index)].width = widths.get(name, 14)
        for line, row in enumerate(rows, start + 1):
            for index, name in enumerate(columns, 1):
                value = row.get(name, "")
                shown = number(value) if name == "value" and re.fullmatch(r"[-+\d.eE]+", str(value)) else value
                cell = ws.cell(line, index, shown if shown != "" else None)
                if isinstance(shown, str) and shown.startswith("="):
                    cell.data_type = "s"
                cell.alignment = Alignment(vertical="top", wrap_text=name in WRAPPED)
                if name == "status":
                    cell.fill = fills[value]
        ws.freeze_panes = ws.cell(start + 1, 4 if title == "All values" else 2)
        ws.auto_filter.ref = f"A{start}:{get_column_letter(len(columns))}{max(start + len(rows), start + 1)}"
        return ws

    # Overview: technologies down, parameters across.
    present = {row["parameter"] for row in table}
    parameters = [p for p in data.settings["parameter_order"] if p in present]
    parameters += sorted(present - set(parameters))
    cells: dict[tuple, Counter] = defaultdict(Counter)
    for row in table:
        cells[row["technology"], row["parameter"]][row["status"]] += 1
    technologies = list(dict.fromkeys(row["technology"] for row in table))
    ws = book.active
    ws.title = "Overview"
    ws["A1"] = "Where every reFuel value comes from"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = ("One letter per status; a number behind it counts the values (years or scenarios) of the cell. "
                "The colour is that of the weakest status in the cell.")
    total = Counter(row["status"] for row in table)
    for line, status in enumerate(STATUSES, 3):
        ws.cell(line, 1, f"{CODES[status]} = {status}").fill = fills[status]
        ws.cell(line, 2, total[status])
    start = 4 + len(STATUSES)
    for index, name in enumerate(["technology", *parameters], 1):
        cell = ws.cell(start, index, name.replace("_", " "))
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), head
        cell.alignment = Alignment(wrap_text=True, vertical="bottom", text_rotation=0 if index == 1 else 90)
        ws.column_dimensions[get_column_letter(index)].width = 38 if index == 1 else 8
    ws.row_dimensions[start].height = 150
    for line, technology in enumerate(technologies, start + 1):
        ws.cell(line, 1, technology)
        for index, parameter in enumerate(parameters, 2):
            count = cells.get((technology, parameter))
            if not count:
                continue
            ordered = [s for s in STATUSES if count[s]]
            single = len(ordered) == 1 and count[ordered[0]] == 1
            cell = ws.cell(line, index, " ".join(CODES[s] + ("" if single else str(count[s])) for s in ordered))
            cell.fill = fills[ordered[-1]]
            cell.alignment = Alignment(horizontal="center")
    ws.freeze_panes = ws.cell(start + 1, 2)

    sheet("All values", COLUMNS, table, {
        "technology": 28, "parameter": 26, "status": 30, "source": 30, "source_title": 40, "source_link": 40,
        "place": 40, "quote": 60, "found_in": 26, "conversion": 40, "possible_source": 40, "note": 60, "how_obtained": 20,
        "formula": 34, "workbook_comment": 40, "workbook_remark": 40, "original_formula": 24})
    gaps = gap_rows(data, table)
    sheet("Gaps", ["importance", "technology", "parameter", "years", "values", "unit", "count", "status",
                   "source named", "what is known", "workbook comment", "possible source"], gaps, {
        "technology": 28, "parameter": 26, "status": 36, "source named": 30, "what is known": 70, "values": 24,
        "workbook comment": 40, "possible source": 50, "years": 18, "importance": 16})
    sources = source_rows(data, table)
    sheet("Sources", list(sources[0]), sources, {
        "source": 34, "title": 60, "link": 50, "licence": 40, "what was read": 60, "source_id": 12, "open or closed": 18})
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)


def summary(data: Data, table: list[dict]) -> str:
    groups = ["all", "without embedded_carbon", *data.settings["parameter_groups"]]
    counts: dict[str, Counter] = {name: Counter() for name in groups}
    for row in table:
        counts["all"][row["status"]] += 1
        if row["parameter"] != "embedded_carbon":
            counts["without embedded_carbon"][row["status"]] += 1
        group = group_of(data.settings, row["parameter"])
        if group in counts:
            counts[group][row["status"]] += 1
    lines = ["| Status | " + " | ".join(groups) + " |", "|---|" + "---:|" * len(groups)]
    for status in STATUSES:
        lines.append(f"| {status} | " + " | ".join(str(counts[g][status]) for g in groups) + " |")
    lines.append("| **total** | " + " | ".join(str(sum(counts[g].values())) for g in groups) + " |")
    relinked = Counter(row["relinked_in_bulk"] for row in table if row["relinked_in_bulk"])
    if relinked:
        lines.append("\nlinks accepted in bulk: " + ", ".join(f"{n} {name}" for name, n in relinked.most_common()))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_build(data: Data) -> int:
    table, findings, differences = build_rows(data, Workbooks(data))
    write_csv(data.path("table"), COLUMNS, table)
    write_workbook(data, table, data.path("workbook"))
    print(summary(data, table))
    if differences:
        print(f"\n{len(differences)} values differ from the ingested workbook:")
        print("\n".join("  " + line for line in differences))
    idle = [i for i in range(len(findings.rows)) if not findings.used[i]]
    if idle:
        print(f"\n{len(idle)} findings match no value: rows " + ", ".join(str(i + 2) for i in idle))
    print(f"\nwrote {data.path('table')}\nwrote {data.path('workbook')}")
    return 0


def squeeze(value: str) -> str:
    """Text without spacing and with plain dashes and quotes, for comparing quotes."""
    value = re.sub("[\u2010-\u2015\u2212]", "-", value)
    value = re.sub("[\u2018\u2019\u201c\u201d\"']", "", value).replace("\ufb01", "fi").replace("\ufb02", "fl")
    return re.sub(r"\s+", "", value).lower()


def cmd_check(data: Data) -> int:
    """Compare the table with the database, and every finding with its evidence."""
    problems, table = [], read_csv(data.path("table"))
    keys = Counter((r["technology"], r["year"], r["parameter"], r["scenario"]) for r in table)
    problems += [f"{key}: {n} rows" for key, n in keys.items() if n > 1]
    shown = {(r["technology"], r["year"], r["parameter"], r["scenario"]): r for r in table}

    records, count, by_record = data.records(), 0, {}
    for index, record in enumerate(records):
        for attribute in record.get("attributes") or []:
            count += 1
            key = key_of(record, attribute)
            by_record.setdefault(key[:2] if not key[3] else key[:2] + (key[3],), {})[key[2]] = attribute.get("value")
            if key not in shown:
                problems.append(f"{key}: in the database, not in the table")
            elif shown[key]["value"] != text(attribute.get("value")):
                problems.append(f"{key}: table {shown[key]['value']}, database {text(attribute.get('value'))}")
    if count != len(table):
        problems.append(f"{len(table)} rows in the table, {count} values in the database")
    expected = data.settings.get("expected_values")
    if expected and count != expected:
        problems.append(f"{count} values in the database, {expected} expected; see the settings file")

    # The linked records must carry the same values as staging.
    linked = {r["linked_entity_id"]: r for r in read_yaml(data.path("linked"))}
    steps = {int(r["unmapped_index"]): r["linked_entity_id"] for r in read_csv(data.path("staging_to_linked"))
             if r["technology_name"] == records[min(int(r["unmapped_index"]), len(records) - 1)]["technology_name"]}
    for index, record in enumerate(records):
        other = linked.get(steps.get(index, ""), {})
        ours = Counter(text(a.get("value")) for a in record.get("attributes") or [])
        theirs = Counter(text(a.get("value")) for a in other.get("values") or [])
        if ours != theirs:
            problems.append(f"{record['technology_name']} (record {index}): staging and linked values differ")

    for row in table:
        name = f"{row['technology']} {row['year']} {row['parameter']}"
        values = by_record.get((row["technology"], row["year"]), {})
        if row["status"] not in STATUSES:
            problems.append(f"{name}: status {row['status']!r}")
        if row["how_obtained"] not in HOW:
            problems.append(f"{name}: how_obtained {row['how_obtained']!r}")
        if row["status"] == VERIFIED and not (row["place"] and row["quote"] and row["found_in"]):
            problems.append(f"{name}: verified without a document, place, and quote")
        if row["status"] == VERIFIED and row["found_in"] not in split(row["source"]):
            problems.append(f"{name}: found in {row['found_in']}, which the value does not name")
        if row["formula"] and row["status"] in (VERIFIED, DERIVED, ASSUMED) and not gives(row["formula"], values, row["value"]):
            problems.append(f"{name}: {row['formula']} does not give {row['value']}")
        if row["status"] in (DERIVED, ASSUMED) and not row["formula"]:
            problems.append(f"{name}: derived without a formula")
        if row["status"] == ASSUMED and not row["note"]:
            problems.append(f"{name}: assumed conversion without a note that says what is assumed")
        if row["status"] == DERIVED and row["formula"]:
            for used in names_in(row["formula"]):
                source = shown.get((row["technology"], row["year"], used, ""))
                if source and source["status"] not in (VERIFIED, DERIVED):
                    problems.append(f"{name}: derived from {used}, which is {source['status']}")
        if row["relinked_in_bulk"] not in RELINK:
            problems.append(f"{name}: relink {row['relinked_in_bulk']!r}")

    # Findings: each must cover a value, and its quote must be in the saved document.
    findings, documents, looked_up, absent = Findings(data.path("findings")), {}, 0, set()
    for record in records:
        for attribute in record.get("attributes") or []:
            findings.match(key_of(record, attribute), attribute.get("value"))
    folder = data.path("documents")
    for index, row in enumerate(findings.rows):
        if not findings.used[index]:
            problems.append(f"finding in row {index + 2} ({row['technology']}, {row['parameters']}) matches no value")
        if text(row["status"]) and text(row["status"]) not in STATUSES:
            problems.append(f"finding in row {index + 2}: status {row['status']!r}")
        if text(row["status"]) == VERIFIED and not text(row["file"]):
            problems.append(f"finding in row {index + 2}: verified without a saved document")
        if not text(row["file"]) or not text(row["quote"]):
            continue
        path = folder / text(row["file"])
        if not path.exists():
            absent.add(path.name)
            continue
        if path not in documents:
            documents[path] = squeeze(path.read_text(encoding="utf-8", errors="replace"))
        for part in row["quote"].split(" [...] "):
            looked_up += 1
            if squeeze(part) not in documents[path]:
                problems.append(f"finding in row {index + 2}: quote not in {path.name}: {part[:80]}")

    print(summary(data, table))
    print(f"\n{count} values in the database, {len(table)} rows in the table; "
          f"{len(findings.rows)} findings, {looked_up} quotes looked up in {len(documents)} saved documents")
    if absent:
        print("documents not on this computer, quotes not looked up: " + ", ".join(sorted(absent)))
    if problems:
        print(f"\n{len(problems)} problems:\n" + "\n".join("  " + p for p in problems[:60]))
        return 1
    print("check passed")
    return 0


def cmd_counts(data: Data) -> int:
    print(summary(data, read_csv(data.path("table"))))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Say for every reFuel value where the number comes from.")
    parser.add_argument("command", choices=("build", "check", "counts"))
    parser.add_argument("--data", default=os.environ.get("MOTEL_DATA", ""),
                        help="checkout of motel-data (default: MOTEL_DATA)")
    args = parser.parse_args(argv)
    if not args.data:
        parser.error("set MOTEL_DATA to a checkout of motel-data, or pass --data")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    return {"build": cmd_build, "check": cmd_check, "counts": cmd_counts}[args.command](
        Data(Path(args.data).expanduser()))


if __name__ == "__main__":
    sys.exit(main())
