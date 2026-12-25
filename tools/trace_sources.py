"""
Trace reFuel values that cite only the reFuel TechDatabase back to their origin.

Many reFuel staging values are linked to ``refuel_techdatabase_2026`` alone: the
cleaned workbook that was ingested names no other source for them. That says
where MOTEL read the number, not where the number comes from. The workbook the
cleaned one was made from still holds the evidence: the formula a value was
computed with, the comment a reviewer left on the cell, and citations whose
labels the cleaning or the ingestion lost.

This script reads the full staging file, the cleaned workbook, and the raw
workbook, and writes one row per self-cited value with what it found. It does
not change a value, ever; ``apply`` only moves source links, and only for rows
whose ``decision`` is ``accept`` (a person checked the row) or ``auto-accepted``
(accepted in bulk on the evidence in the trace, without a person checking the
row). ``apply`` marks auto-accepted links as such in ``attribute_notes`` and logs
every relinked value in ``trace/refuel_relink_log.csv``.

Usage
-----
    python tools/trace_sources.py worklist
    python tools/trace_sources.py apply --dry-run
    python tools/trace_sources.py normalise     # once, committed on its own
    python tools/trace_sources.py apply
    python tools/trace_sources.py questions     # what is left to ask the project

All paths default to the private data checkout named by MOTEL_DATA:

    $MOTEL_DATA/motel-db/unmapped_entity/unmapped_entities_refuel.yaml
    $MOTEL_DATA/trace/trace_sources_settings.yaml
    $MOTEL_DATA/trace/refuel_findings.csv          (optional, written by hand)
    $MOTEL_DATA/trace/refuel_source_trace.csv      (written by ``worklist``)

``refuel_findings.csv`` records what reading the documents turned up, one row
per (technology, attribute, value): the columns technology (or ``*`` for every
technology), attribute, value, match_type, matched_source, locator, evidence,
confidence. A finding overrides what the script would work out itself, for every
year that carries that value.

The settings file names the two workbooks and says how they are laid out: sheets,
headers, and citation labels. They are internal to reFuel.ch, so nothing about
them is written in this public script.

The trace file holds source values, withheld ones included, so it belongs in
motel-data and never in the public repository.

How a value is classified
-------------------------
- ``placeholder``: ``0`` or ``na``. Nothing to trace.
- ``own rating``: TRL, maturity, uncertainty rating. reFuel's own assessment.
- ``model setting``: the name of the model carrier a storage holds.
- ``candidate``: a real number. These get a ``match_type``:

  - ``lost citation``: the workbook does cite a source for this attribute, but
    the link never reached staging (a label with a stray space, or a label the
    cleaned workbook dropped)
  - ``derived``: computed from other values of the same row, by the raw
    workbook's formula or by a relation that holds numerically; the sources are
    those of the inputs
  - ``interpolated``: lies on the straight line between the same technology's
    neighbouring years
  - ``generic default``: the same value on many unrelated technologies; an
    assumption to confirm with the project, not something to look up
  - ``to search``: nothing above applies; look in the documents cited on the
    same technology, listed in ``candidate_sources``
  - ``pending closed source``: as ``to search``, but every candidate document
    is closed access
  - ``no candidate``: the technology cites no document at all

A later ``worklist`` run keeps what a person entered: ``decision``, and any
``match_type``, ``matched_source``, ``locator``, ``evidence`` on rows marked
``manual``.

Standard library plus PyYAML; ``worklist`` also needs openpyxl.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - dependency guidance
    sys.exit("PyYAML is required: pip install pyyaml")


SELF_SOURCE = "refuel_techdatabase_2026"
OWN_RATINGS = {"trl", "tech_maturity", "uncertainty_rating"}
# Names of the model's own carriers, not data taken from anywhere.
MODEL_SETTINGS = {"storage_carrier"}
# A value shared by at least this many technologies is treated as a default.
DEFAULT_MIN_TECHS = 5
REL_TOL = 0.006
# A staging record is paired with a raw workbook row only on this much agreement
# (2 points per equal value, 1 per equal placeholder or rating, 3 for the
# description), and only if no different row comes this close.
MATCH_MIN_SCORE = 10
MATCH_MIN_MARGIN = 3

FIELDS = [
    "technology", "year", "record_no", "attribute", "value", "class", "match_type",
    "matched_source", "locator", "evidence", "confidence", "release_effect",
    "candidate_sources", "raw_cell", "raw_value", "raw_formula", "raw_comment",
    "raw_references", "raw_review_comment", "decision", "manual",
]
KEY = ("technology", "year", "record_no", "attribute")
HUMAN_FIELDS = ("decision", "manual")
MANUAL_FIELDS = ("match_type", "matched_source", "locator", "evidence", "confidence")

SETTINGS = ("trace", "trace_sources_settings.yaml")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def data_root() -> Path | None:
    root = os.environ.get("MOTEL_DATA", "").strip()
    return Path(root).expanduser() if root else None


def default_path(*parts: str) -> str:
    root = data_root()
    return str(root.joinpath(*parts)) if root else ""


def read_settings(path: Path) -> dict:
    """How the workbooks are laid out; kept in motel-data, see its comments."""
    if not path.exists():
        sys.exit(f"{path} not found; it describes the reFuel workbooks and is part of motel-data")
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def number(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def same(a, b, tol: float = REL_TOL) -> bool:
    """Equal as numbers within a relative tolerance, else equal as text."""
    x, y = number(a), number(b)
    if x is not None and y is not None:
        return abs(x - y) <= tol * max(abs(x), abs(y), 1e-12)
    if a is None or b is None:
        return False
    return re.sub(r"\s+", "", str(a)).lower() == re.sub(r"\s+", "", str(b)).lower()


def text(value) -> str:
    return "" if value is None else re.sub(r"\s+", " ", str(value)).strip()


def is_placeholder(value) -> bool:
    if value is None:
        return True
    if number(value) is not None:
        return number(value) == 0
    return str(value).strip().lower() in {"", "na", "n/a", "none"}


def parse_citations(source_text) -> dict[str, set[str]]:
    """``"a", "b": src1, src2; "c": src3`` -> {label: {source ids}}, labels verbatim.

    Same grammar as get_src_attrs in the reFuel ingestion helper, reimplemented
    so this tool stays free of pandas.
    """
    cited: dict[str, set[str]] = defaultdict(set)
    for segment in str(source_text or "").split(";"):
        if ":" not in segment:
            continue
        labels_part, sources_part = segment.split(":", 1)
        labels = re.findall(r'"([^"]+)"', labels_part) or [labels_part.strip()]
        # A segment that lost its semicolon runs into the next label; stop there.
        sources = [s.strip() for s in sources_part.split('"')[0].split(",")]
        for label in labels:
            cited[label].update(s for s in sources if s and s.lower() != "missing")
    return cited


# --------------------------------------------------------------------------- #
# Staging
# --------------------------------------------------------------------------- #

def load_staging(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def covering(record: dict, attribute: str) -> list[dict]:
    return [
        s for s in record.get("sources") or []
        if attribute in (s.get("linked_attribute") or []) or "ALL" in (s.get("linked_attribute") or [])
    ]


def record_key(record: dict) -> tuple[str, str]:
    return record["technology_name"], str(record["scope"].get("temporal_scope"))


def record_keys(records: list[dict]) -> dict[int, tuple[str, str, str]]:
    """(technology, year, record_no) per record, by id(record).

    Technology and year do not always identify a record: the workbook lists a
    few technologies twice for the same year. record_no counts such copies in
    file order, from 1.
    """
    seen: Counter = Counter()
    keys = {}
    for record in records:
        key = record_key(record)
        seen[key] += 1
        keys[id(record)] = (*key, str(seen[key]))
    return keys


def classify(attribute: dict) -> str:
    if attribute["attribute_name"] in OWN_RATINGS:
        return "own rating"
    if attribute["attribute_name"] in MODEL_SETTINGS:
        return "model setting"
    return "placeholder" if is_placeholder(attribute.get("value")) else "candidate"


def self_cited(records: list[dict]):
    """Yield (record, attribute) for every value covered by the TechDatabase alone."""
    for record in records:
        for attribute in record.get("attributes") or []:
            names = [s["source_name"] for s in covering(record, attribute["attribute_name"])]
            if names == [SELF_SOURCE]:
                yield record, attribute


def permission(source: dict) -> str:
    return source.get("redistribution_permitted") or "unknown"


# --------------------------------------------------------------------------- #
# Workbooks
# --------------------------------------------------------------------------- #

def load_clean_rows(path: Path, layout: dict) -> dict[tuple[str, str], list[dict]]:
    """Rows of the ingested workbook by (technology, year), in sheet order."""
    import openpyxl

    book = openpyxl.load_workbook(path, data_only=True)
    names = {header: name for name, header in layout["headers"].items()}
    rows = defaultdict(list)
    for sheet in layout["sheets"]:
        ws = book[sheet]
        headers = [names.get(text(c.value)) for c in ws[layout["header_row"]]]
        for cells in ws.iter_rows(min_row=layout["first_row"]):
            row = {h: c.value for h, c in zip(headers, cells) if h}
            if row.get("technology") and str(row.get("year", "")).strip().isdigit():
                row["_sheet"] = sheet
                rows[(str(row["technology"]).strip(), str(row["year"]).strip())].append(row)
    return rows


def load_raw_rows(path: Path, layout: dict) -> list[dict]:
    """Rows of the raw workbook with cached values, formulas, and comments per attribute."""
    import openpyxl
    from openpyxl.utils import get_column_letter

    formulas = openpyxl.load_workbook(path, data_only=False)
    values = openpyxl.load_workbook(path, data_only=True)
    comment_prefix = re.compile(layout["comment_prefix"])
    rows = []
    for sheet, part in layout["sheets"].items():
        wsf, wsv = formulas[sheet], values[sheet]
        headers = {c.column: text(c.value).lower() for c in wsf[part["header_row"]] if c.value is not None}

        def column(prefix: str | None) -> int | None:
            if not prefix:
                return None
            exact = [col for col, h in headers.items() if h == prefix]
            return (exact or [col for col, h in headers.items() if h.startswith(prefix)] or [None])[0]

        columns = {attr: column(prefix) for attr, prefix in part["attributes"].items()}
        fixed = {name: column(h) for name, h in {**layout["headers"], **part["headers"]}.items()}
        letters = {col: get_column_letter(col) for col in headers}
        for cells_f, cells_v in zip(wsf.iter_rows(min_row=part["first_row"]), wsv.iter_rows(min_row=part["first_row"])):
            by_col_f = {c.column: c for c in cells_f}
            by_col_v = {c.column: c.value for c in cells_v}
            if not any(v is not None for v in by_col_v.values()):
                continue
            row = {
                "sheet": sheet, "ingested_as": part["ingested_as"], "row": cells_f[0].row,
                "headers": headers, "letters": letters,
                "values": {}, "formulas": {}, "comments": {}, "cells": {},
                "by_letter": {letters[c]: v for c, v in by_col_v.items() if c in letters},
            }
            for name, col in fixed.items():
                row[name] = by_col_v.get(col) if col else None
            for attr, col in columns.items():
                if col is None:
                    continue
                cell = by_col_f[col]
                row["cells"][attr] = f"{sheet}!{cell.coordinate}"
                row["values"][attr] = by_col_v.get(col)
                if isinstance(cell.value, str) and cell.value.startswith("="):
                    row["formulas"][attr] = cell.value
                    if row["values"][attr] is None:
                        row["values"][attr] = evaluate(cell.value)
                if cell.comment:
                    row["comments"][attr] = text(comment_prefix.sub("", cell.comment.text))
            rows.append(row)
    return rows


def evaluate(formula: str):
    """Value of a formula made of numbers and arithmetic only, else None."""
    body = formula.lstrip("=+").replace("%", "/100")
    if not re.fullmatch(r"[\d\s.+\-*/()]+", body):
        return None
    try:
        return eval(body, {"__builtins__": {}}, {})  # noqa: S307 - digits and operators only
    except Exception:  # noqa: BLE001
        return None


def match_raw_row(key: tuple, clean: dict | None, staged: dict, raw_rows: list[dict],
                  layout: dict) -> tuple[dict | None, int]:
    """The raw row a staging record was cleaned from, found by what the two share.

    The technology IDs were renamed during cleaning, so rows are matched on the
    year, the description, and how many attribute values agree.
    """
    sheet = clean["_sheet"] if clean else layout["clean"]["sheets"][0]
    other_years = layout["raw"]["other_years"]
    staged_values = {a["attribute_name"]: a.get("value") for a in staged.get("attributes") or []}
    if clean:
        for name in ("ratios_in", "ratios_out", "carriers_in", "carriers_out"):
            staged_values.setdefault(name, clean.get(name))
    scored = []
    for row in raw_rows:
        if row["ingested_as"] != sheet:
            continue
        year = text(row.get("year"))
        if year and year not in (key[1], other_years.get(key[1])):
            continue
        score = 0
        if clean and row.get("description") and same(row["description"], clean.get("description")):
            score += 3
        for name in ("carriers_in", "carriers_out"):
            if clean and row.get(name) and same(row[name], clean.get(name)):
                score += 1
        for attr, raw_value in row["values"].items():
            if raw_value is not None and attr in staged_values and same(raw_value, staged_values[attr]):
                score += 1 if is_placeholder(raw_value) or attr in OWN_RATINGS else 2
        scored.append((score, row))
    scored.sort(key=lambda item: -item[0])
    if not scored or scored[0][0] < MATCH_MIN_SCORE:
        return None, 0
    if len(scored) > 1 and scored[0][0] - scored[1][0] < MATCH_MIN_MARGIN:
        # Too close to call, unless the runners-up are twins of the best row
        # (the same plant listed twice) that agree on everything read from them.
        best = scored[0][1]
        for score, row in scored[1:]:
            if scored[0][0] - score >= MATCH_MIN_MARGIN:
                break
            if row["formulas"] != best["formulas"] or text(row.get("references")) != text(best.get("references")):
                return None, scored[0][0]
    return scored[0][1], scored[0][0]


def describe_formula(formula: str, row: dict) -> str:
    """The formula with same-row cell references replaced by their column headers."""
    def name(match: re.Match) -> str:
        letter, line = match.group(1), int(match.group(2))
        header = next((h for col, h in row["headers"].items() if row["letters"][col] == letter), letter)
        if line == row["row"]:
            return f"[{header}={text(row['by_letter'].get(letter))}]"
        return f"[{header} in row {line}]"
    return re.sub(r"\$?([A-Z]{1,3})\$?(\d+)", name, formula)


# --------------------------------------------------------------------------- #
# Evidence
# --------------------------------------------------------------------------- #

def sources_of(record: dict, attributes) -> list[dict]:
    found = {}
    for attribute in attributes:
        for source in covering(record, attribute):
            if source["source_name"] != SELF_SOURCE:
                found[source["source_name"]] = source
    return list(found.values())


def effect(sources: list[dict]) -> str:
    """What linking these sources does to the value at the next release."""
    if not sources:
        return ""
    states = {permission(s) for s in sources}
    if states == {"permitted"}:
        return "stays released"
    return "becomes withheld (" + ", ".join(
        f"{s['source_name']}={permission(s)}" for s in sources if permission(s) != "permitted") + ")"


def lost_citation(attr: str, clean: dict | None, raw: dict | None, record: dict, labels: dict):
    """A source the workbook cites for this attribute that staging does not link."""
    known = {s["source_name"] for s in record.get("sources") or []}
    if clean:
        for label, sources in parse_citations(clean.get("references")).items():
            if label != attr and label.strip() == attr and sources:
                where = f'cleaned workbook cites {", ".join(sorted(sources))} under the label "{label}" (stray space), so ingestion did not link it'
                return sorted(sources), where, "high"
    if raw:
        for label, sources in parse_citations(raw.get("references")).items():
            lowered = label.strip().lower()
            targets = labels.get(lowered, (lowered,))
            if attr in targets and sources:
                missing = sorted(s for s in sources if s not in known or not _links(record, s, attr))
                if missing:
                    where = f'raw workbook {raw["sheet"]} row {raw["row"]} cites {", ".join(missing)} under "{label.strip()}"'
                    return missing, where, "medium"
    return None


def _links(record: dict, source_name: str, attr: str) -> bool:
    return any(s["source_name"] == source_name for s in covering(record, attr))


def derivation(attr: str, value, values: dict, raw: dict | None, record: dict):
    """A numeric relation to other values of the same record, with its inputs."""
    x = number(value)
    formula = raw["formulas"].get(attr) if raw else None
    capex = number(values.get("capex_per_capacity"))
    opex = number(values.get("opex_per_capacity_yr"))
    stor_capex = number(values.get("capex_per_stor_capacity"))
    if attr == "opex_fix_pct_of_capex" and x and capex and opex and same(x, opex / capex * 100):
        inputs = ("opex_per_capacity_yr", "capex_per_capacity")
        how = f"{value} % = opex_per_capacity_yr {values['opex_per_capacity_yr']} / capex_per_capacity {values['capex_per_capacity']} x 100"
        if formula:
            how += f"; raw formula {describe_formula(formula, raw)}"
        return inputs, how, "high"
    if attr == "opex_per_stor_capacity_yr" and x and stor_capex and formula:
        return ("capex_per_stor_capacity",), (
            f"raw formula {describe_formula(formula, raw)}: a fixed share of capex_per_stor_capacity "
            f"{values['capex_per_stor_capacity']} (the share itself is an assumption)"), "medium"
    if formula and same(raw["values"].get(attr), value):
        referenced = set(re.findall(r"\$?([A-Z]{1,3})\$?\d+", formula))
        inputs = tuple(
            a for a, cell in raw["cells"].items()
            if a != attr and cell.split("!")[1].rstrip("0123456789") in referenced)
        kind = "raw formula" if referenced else "raw formula of literal numbers"
        return inputs, f"{kind} {describe_formula(formula, raw)}", "medium" if inputs else "low"
    return None


def interpolation(key, attr: str, value, series: dict):
    """Neighbouring years this value lies on a straight line between."""
    points = sorted((int(year), number(v)) for year, v in series.items() if year.isdigit() and number(v) is not None)
    x = number(value)
    if x is None or not key[1].isdigit() or len(points) < 3:
        return None
    year = int(key[1])
    before = [p for p in points if p[0] < year]
    after = [p for p in points if p[0] > year]
    if not before or not after:
        return None
    (y0, v0), (y1, v1) = before[-1], after[0]
    if v0 == v1:
        return None
    if same(x, v0 + (v1 - v0) * (year - y0) / (y1 - y0), tol=0.002):
        return f"lies on the straight line between {y0} ({v0:g}) and {y1} ({v1:g})"
    return None


# --------------------------------------------------------------------------- #
# worklist
# --------------------------------------------------------------------------- #

def build_worklist(records: list[dict], clean_rows: dict, raw_rows: list[dict],
                   settings: dict, findings: dict | None = None) -> tuple[list[dict], dict]:
    findings = findings or {}
    by_technology: dict[str, list[dict]] = defaultdict(list)
    registry: dict[str, dict] = {}
    for record in records:
        by_technology[record["technology_name"]].append(record)
        for source in record.get("sources") or []:
            registry.setdefault(source["source_name"], source)

    # Values of each attribute across the years of a technology, and how many
    # technologies share each self-cited value.
    series: dict[tuple[str, str], dict] = defaultdict(dict)
    for record in records:
        for attribute in record.get("attributes") or []:
            series[(record["technology_name"], attribute["attribute_name"])][record_key(record)[1]] = attribute.get("value")
    shared: dict[tuple[str, str], set] = defaultdict(set)
    for record, attribute in self_cited(records):
        if classify(attribute) == "candidate":
            shared[(attribute["attribute_name"], text(attribute.get("value")))].add(record["technology_name"])

    keys = record_keys(records)

    def clean_row(key: tuple) -> dict | None:
        copies = clean_rows.get(key[:2], [])
        return copies[int(key[2]) - 1] if len(copies) >= int(key[2]) else None

    matches, rows, stats = {}, [], Counter()
    for record in records:
        key = keys[id(record)]
        matches[key] = match_raw_row(key, clean_row(key), record, raw_rows, settings)
    # A raw row belongs to one record: the one that agrees with it best.
    claims: dict[tuple, list] = defaultdict(list)
    for key, (raw, score) in matches.items():
        if raw:
            claims[(raw["sheet"], raw["row"])].append((score, key))
    for claimants in claims.values():
        claimants.sort(reverse=True)
        tie = len(claimants) > 1 and claimants[0][0] == claimants[1][0]
        for _, key in claimants[0 if tie else 1:]:
            matches[key] = (None, 0)
    for key in matches:
        if clean_row(key) is None:
            stats["records not from the technology sheets"] += 1
        else:
            stats["records matched to a raw row" if matches[key][0] else "records without a raw row"] += 1

    for record, attribute in self_cited(records):
        key, attr, value = keys[id(record)], attribute["attribute_name"], attribute.get("value")
        raw = matches[key][0]
        row = {field: "" for field in FIELDS}
        row.update(technology=key[0], year=key[1], record_no=key[2], attribute=attr, value=text(value),
                   **{"class": classify(attribute)})
        if raw and attr in raw["cells"]:
            row["raw_cell"] = raw["cells"][attr]
            row["raw_value"] = text(raw["values"].get(attr))
            row["raw_formula"] = raw["formulas"].get(attr, "")
            row["raw_comment"] = raw["comments"].get(attr, "")
        if raw:
            row["raw_references"] = text(raw.get("references"))
            row["raw_review_comment"] = " | ".join(t for t in (text(raw.get("review")), text(raw.get("note"))) if t)
        if row["class"] != "candidate":
            rows.append(row)
            continue

        values = {a["attribute_name"]: a.get("value") for a in record.get("attributes") or []}
        others = {}
        for sibling in by_technology[key[0]]:
            for source in sibling.get("sources") or []:
                if source["source_name"] != SELF_SOURCE and source.get("source_type") != "database":
                    others[source["source_name"]] = source
        documents = [s for s in others.values() if s.get("link") and "example.com" not in s["link"]]
        row["candidate_sources"] = "; ".join(
            f"{s['source_name']} ({permission(s)}{'' if s.get('link') else ', no link'})" for s in others.values())

        lost = lost_citation(attr, clean_row(key), raw, record, settings["raw"]["citation_labels"])
        derived = derivation(attr, value, values, raw, record)
        line = interpolation(key, attr, value, series[(key[0], attr)])
        finding = findings.get((key[0], attr, text(value))) or findings.get(("*", attr, text(value)))
        if finding:
            names = [n.strip() for n in finding.get("matched_source", "").split(";") if n.strip()]
            linked = [registry[n] for n in names if n in registry]
            row.update({f: finding.get(f, "") for f in MANUAL_FIELDS})
            row["release_effect"] = effect(linked) if len(linked) == len(names) and names else (
                "source not in the staging file yet" if names else "")
        elif derived and derived[0] and sources_of(record, derived[0]):
            inputs, why, confidence = derived
            linked = sources_of(record, inputs)
            row.update(match_type="derived", evidence=why, confidence=confidence,
                       matched_source="; ".join(s["source_name"] for s in linked),
                       release_effect=effect(linked))
        elif lost:
            names, why, confidence = lost
            linked = [others[n] for n in names if n in others]
            row.update(match_type="lost citation", matched_source="; ".join(names), evidence=why,
                       confidence=confidence, release_effect=effect(linked) or "source not on this technology yet")
        elif derived and derived[0]:
            row.update(match_type="derived", evidence=derived[1], confidence="low",
                       release_effect="inputs have no document source either")
        elif line:
            linked = sources_of(record, (attr,)) or [
                s for sibling in by_technology[key[0]] for s in sources_of(sibling, (attr,))]
            linked = list({s["source_name"]: s for s in linked}.values())
            row.update(match_type="interpolated", evidence=line, confidence="medium",
                       matched_source="; ".join(s["source_name"] for s in linked),
                       release_effect=effect(linked) or "end points have no document source either")
        elif derived:
            row.update(match_type="derived", evidence=derived[1], confidence=derived[2],
                       release_effect="inputs are numbers typed into the formula; see candidate sources")
        elif len(shared[(attr, text(value))]) >= DEFAULT_MIN_TECHS:
            row.update(match_type="generic default", confidence="medium",
                       evidence=f"same value on {len(shared[(attr, text(value))])} technologies")
        elif not others:
            row.update(match_type="no candidate", evidence="this technology cites no document")
        elif documents and all(permission(s) != "permitted" for s in documents):
            row.update(match_type="pending closed source")
        elif not documents:
            row.update(match_type="no candidate", evidence="the sources cited on this technology have no link")
        else:
            row.update(match_type="to search")
        if row["raw_comment"] and not row["evidence"]:
            row["evidence"] = "cell comment: " + row["raw_comment"]
        elif row["raw_comment"]:
            row["evidence"] += " | cell comment: " + row["raw_comment"]
        rows.append(row)
    return rows, stats


def read_findings(path: Path) -> dict[tuple[str, str, str], dict]:
    """What a person found in the documents, by (technology or *, attribute, value)."""
    if not path.exists():
        return {}
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return {
            (text(r["technology"]) or "*", text(r["attribute"]), text(r["value"])): r
            for r in csv.DictReader(handle) if text(r.get("attribute"))
        }


def read_trace(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def write_trace(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig so Excel opens the file with the right encoding.
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def keep_human_input(rows: list[dict], previous: list[dict]) -> int:
    """Carry over what a person entered in an earlier trace file."""
    def key(row: dict) -> tuple:
        # Trace files written before record_no existed have no such column.
        return tuple(row.get(k) or ("1" if k == "record_no" else "") for k in KEY)

    old = {key(r): r for r in previous}
    kept = 0
    for row in rows:
        before = old.get(key(row))
        if not before or before.get("value") != row["value"]:
            continue
        for field in HUMAN_FIELDS:
            row[field] = before.get(field, "")
        if text(before.get("manual")):
            for field in MANUAL_FIELDS:
                row[field] = before.get(field, "")
        kept += bool(text(before.get("decision")) or text(before.get("manual")))
    return kept


def summarise(rows: list[dict], stats: Counter | None = None) -> str:
    lines = []
    classes = Counter(r["class"] for r in rows)
    lines.append(f"{len(rows)} values cite only {SELF_SOURCE}: " + ", ".join(
        f"{n} {name}" for name, n in classes.most_common()))
    if stats:
        lines.append(", ".join(f"{n} {name}" for name, n in stats.items()))
    lines.append("")
    lines.append(f"{'match_type':24s} {'values':>6s}  release effect")
    candidates = [r for r in rows if r["class"] == "candidate"]
    for match, n in Counter(r["match_type"] for r in candidates).most_common():
        effects = Counter(
            r["release_effect"].split(" (")[0] for r in candidates if r["match_type"] == match and r["release_effect"])
        lines.append(f"{match:24s} {n:6d}  " + ", ".join(f"{k}: {v}" for k, v in effects.most_common()))
    decisions = Counter(text(r["decision"]).lower() for r in candidates if text(r["decision"]))
    if decisions:
        lines.append("")
        lines.append("decisions: " + ", ".join(f"{k}: {v}" for k, v in decisions.items()))
    return "\n".join(lines)


def cmd_worklist(args) -> int:
    staging, out = Path(args.staging), Path(args.out)
    records = load_staging(staging)
    findings = read_findings(Path(args.findings))
    settings = read_settings(Path(args.settings))
    root = Path(args.settings).resolve().parents[1]
    clean = Path(args.clean or root / settings["files"]["clean"])
    raw = Path(args.raw or root / settings["files"]["raw"])
    rows, stats = build_worklist(
        records, load_clean_rows(clean, settings["clean"]), load_raw_rows(raw, settings["raw"]), settings, findings)
    stats[f"findings read from {Path(args.findings).name}"] = len(findings)
    kept = keep_human_input(rows, read_trace(out)) if out.exists() else 0
    write_trace(out, rows)
    print(summarise(rows, stats))
    print(f"\nwrote {out}" + (f" (kept the entries of {kept} reviewed rows)" if kept else ""))
    return 0


# --------------------------------------------------------------------------- #
# apply
# --------------------------------------------------------------------------- #

AUTO_ACCEPTED = "auto-accepted"
ACCEPTED = ("accept", AUTO_ACCEPTED)
LOG_FIELDS = ["date", "technology", "year", "record_no", "attribute", "value", "from_source", "to_source",
              "match_type", "evidence", "confidence", "release_effect", "decision"]


def public_evidence(row: dict) -> str:
    """The evidence without the workbook's cell comments, which are internal."""
    return text(row.get("evidence")).split(" | cell comment")[0].split("; raw formula")[0]


def write_log(path: Path, rows: list[dict]) -> None:
    """Append one row per relinked value."""
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=LOG_FIELDS, extrasaction="ignore")
        if new:
            writer.writeheader()
        today = datetime.date.today().isoformat()
        for row in rows:
            writer.writerow({**row, "date": today, "from_source": SELF_SOURCE, "to_source": row["matched_source"]})


def source_template(records: list[dict], name: str) -> dict | None:
    for record in records:
        for source in record.get("sources") or []:
            if source["source_name"] == name:
                copy = {k: v for k, v in source.items() if k not in ("linked_attribute", "source_locator")}
                copy["linked_attribute"] = []
                return copy
    return None


def apply_row(record: dict, row: dict, records: list[dict]) -> str | None:
    """Move one attribute from the TechDatabase to the matched sources. Returns an error or None."""
    attr = row["attribute"]
    names = [n.strip() for n in row["matched_source"].split(";") if n.strip()]
    if not names:
        return "no matched_source"
    sources = record.setdefault("sources", [])
    own = next((s for s in sources if s["source_name"] == SELF_SOURCE), None)
    if not own or attr not in (own.get("linked_attribute") or []):
        return "not linked to the TechDatabase any more"
    for name in names:
        source = next((s for s in sources if s["source_name"] == name), None)
        if source is None:
            source = source_template(records, name)
            if source is None:
                return f"source {name} is not used anywhere in the staging file"
            sources.insert(sources.index(own), source)
        linked = source.setdefault("linked_attribute", [])
        if attr not in linked and "ALL" not in linked:
            linked.append(attr)
        if text(row.get("locator")):
            entry = f"{attr}: {text(row['locator'])}"
            current = text(source.get("source_locator"))
            if entry not in current:
                source["source_locator"] = f"{current}; {entry}" if current else entry
    own["linked_attribute"].remove(attr)
    if not own["linked_attribute"]:
        sources.remove(own)
    auto = text(row.get("decision")).lower() == AUTO_ACCEPTED
    if (auto or row["match_type"] in ("derived", "interpolated")) and text(row.get("evidence")):
        for attribute in record.get("attributes") or []:
            if attribute["attribute_name"] == attr:
                mark = " (auto-accepted, not checked by a person)" if auto else ""
                note = f"Provenance{mark}: {row['match_type']}; {public_evidence(row)}"
                current = attribute.get("attribute_notes") or ""
                if "Provenance" not in current:
                    attribute["attribute_notes"] = f"{current} | {note}" if current else note
    return None


def dump(records: list[dict]) -> str:
    return yaml.safe_dump(records, sort_keys=False, allow_unicode=True)


def is_canonical(path: Path, records: list[dict]) -> bool:
    """Whether the file is exactly what this script would write for its content."""
    with open(path, encoding="utf-8", newline="") as handle:
        return handle.read().replace("\r\n", "\n") == dump(records)


def write_staging(path: Path, records: list[dict]) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(dump(records))


def cmd_normalise(args) -> int:
    staging = Path(args.staging)
    records = load_staging(staging)
    if is_canonical(staging, records):
        print(f"{staging} is already in the form this script writes; nothing to do")
        return 0
    if yaml.safe_load(dump(records)) != records:  # pragma: no cover - guards the rewrite
        sys.exit("internal error: rewriting would change the content; nothing written")
    write_staging(staging, records)
    print(f"rewrote {staging}: quoting and line wrapping only, content unchanged")
    return 0


def cmd_apply(args) -> int:
    staging, trace = Path(args.staging), Path(args.trace)
    records = load_staging(staging)
    if not args.dry_run and not is_canonical(staging, records):
        sys.exit(
            f"{staging} was not written by a YAML dumper (hand-edited quoting or wrapping), so\n"
            "rewriting it would bury the relinking under formatting changes. Run\n"
            "    python tools/trace_sources.py normalise\n"
            "commit that on its own, then run apply again.")
    before = [(record_key(r), a["attribute_name"], a.get("value")) for r in records for a in r.get("attributes") or []]
    keys = record_keys(records)
    index = {keys[id(r)]: r for r in records}
    accepted = [r for r in read_trace(trace) if text(r.get("decision")).lower() in ACCEPTED]
    done, problems, effects = [], [], Counter()
    for row in accepted:
        record = index.get((row["technology"], row["year"], row.get("record_no") or "1"))
        error = "record not found" if record is None else apply_row(record, row, records)
        if error:
            problems.append(f"  {row['technology']} {row['year']} {row['attribute']}: {error}")
        else:
            done.append(row)
            effects[row.get("release_effect", "").split(" (")[0] or "unknown"] += 1
    after = [(record_key(r), a["attribute_name"], a.get("value")) for r in records for a in r.get("attributes") or []]
    if before != after:  # pragma: no cover - guards the promise that no value changes
        sys.exit("internal error: a value changed; nothing written")
    print(f"{len(accepted)} accepted rows: {len(done)} relinked, {len(problems)} skipped")
    for name, n in effects.most_common():
        print(f"  {name}: {n}")
    if problems:
        print("\n".join(problems))
    if args.dry_run:
        print("dry run: staging file not written")
        return 0
    write_staging(staging, records)
    write_log(Path(args.log), done)
    print(f"wrote {staging}\nlogged {len(done)} relinked values in {args.log}")
    print("now carry the links over to the linked records: python tools/sync_linked.py --db <motel-db>")
    return 0


OPEN = ("to search", "generic default", "no candidate", "pending closed source")


def cmd_questions(args) -> int:
    """What the trace could not settle, one row per technology, attribute, and value."""
    grouped: dict[tuple, dict] = {}
    for row in read_trace(Path(args.trace)):
        unsettled = row["match_type"] in OPEN or (
            row["match_type"] in ("derived", "interpolated") and not text(row["matched_source"]))
        if row["class"] != "candidate" or not unsettled:
            continue
        entry = grouped.setdefault((row["technology"], row["attribute"], row["value"]), {
            "technology": row["technology"], "attribute": row["attribute"], "value": row["value"],
            "years": [], "status": row["match_type"], "what_is_known": row["evidence"],
            "documents_cited_on_the_technology": row["candidate_sources"]})
        if row["year"] not in entry["years"]:
            entry["years"].append(row["year"])
    out = Path(args.out)
    with open(out, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=[
            "technology", "years", "attribute", "value", "status", "what_is_known",
            "documents_cited_on_the_technology"])
        writer.writeheader()
        for entry in grouped.values():
            writer.writerow({**entry, "years": ", ".join(entry["years"])})
    print(f"{len(grouped)} open questions ({sum(len(e['years']) for e in grouped.values())} values) written to {out}")
    return 0


def cmd_summary(args) -> int:
    print(summarise(read_trace(Path(args.trace))))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Trace reFuel values that cite only the reFuel TechDatabase back to their origin.")
    commands = parser.add_subparsers(dest="command", required=True)
    staging = default_path("motel-db", "unmapped_entity", "unmapped_entities_refuel.yaml")
    trace = default_path("trace", "refuel_source_trace.csv")

    worklist = commands.add_parser("worklist", help="write the trace file from staging and the workbooks")
    worklist.add_argument("--staging", default=staging)
    worklist.add_argument("--settings", default=default_path(*SETTINGS),
                          help="layout of the workbooks (default: $MOTEL_DATA/trace/trace_sources_settings.yaml)")
    worklist.add_argument("--clean", help="the ingested workbook (default: the one the settings name)")
    worklist.add_argument("--raw", help="the workbook it was cleaned from (default: the one the settings name)")
    worklist.add_argument("--findings", default=default_path("trace", "refuel_findings.csv"),
                          help="what was found in the documents (optional file)")
    worklist.add_argument("--out", default=trace)
    worklist.set_defaults(run=cmd_worklist)

    apply = commands.add_parser("apply", help="relink the rows marked accept or auto-accepted in the trace file")
    apply.add_argument("--staging", default=staging)
    apply.add_argument("--trace", default=trace)
    apply.add_argument("--log", default=default_path("trace", "refuel_relink_log.csv"),
                       help="log to append the relinked values to")
    apply.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    apply.set_defaults(run=cmd_apply)

    normalise = commands.add_parser(
        "normalise", help="rewrite the staging file in the dumper's formatting, content unchanged")
    normalise.add_argument("--staging", default=staging)
    normalise.set_defaults(run=cmd_normalise)

    questions = commands.add_parser("questions", help="export what the trace could not settle")
    questions.add_argument("--trace", default=trace)
    questions.add_argument("--out", default=default_path("trace", "refuel_open_questions.csv"))
    questions.set_defaults(run=cmd_questions)

    summary = commands.add_parser("summary", help="print the counts of an existing trace file")
    summary.add_argument("--trace", default=trace)
    summary.set_defaults(run=cmd_summary)

    args = parser.parse_args(argv)
    missing = [name for name in ("staging", "settings", "findings", "trace", "log", "out")
               if getattr(args, name, None) == ""]
    if missing:
        parser.error("set MOTEL_DATA to a motel-data checkout, or pass --" + " --".join(missing))
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
