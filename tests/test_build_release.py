"""
Tests for the text that tools/build_release.py lets into a public release.

All sources, values, and workbooks are made up.

    python -m unittest discover -s tests
"""

import csv
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import build_release  # noqa: E402

OPEN, CLOSED = "open_report", "team_guess"
IDS = {OPEN: "SRC_00001", CLOSED: "SRC_00002"}
STATUS = {OPEN: "permitted", CLOSED: "unknown"}
PLACE = 'lost citation; raw workbook Pumps row 7 cites open_report under "cost_of_pump"'


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def write_yaml(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(records), encoding="utf-8")  # JSON is valid YAML


def write_db(folder, descriptions=None, note="", locator="page 4"):
    """
    A database with one pump: its lifetime (30) comes from the open report, its
    cost (77) from the source that is not cleared.
    """
    db = Path(folder) / "motel-db"
    text = {OPEN: "Report on pumps", CLOSED: "Guess of the team", **(descriptions or {})}
    write_csv(db / "secondary" / "source.csv", [
        {"source_id": IDS[name], "source_name": name, "source_description": text[name],
         "redistribution_permitted": STATUS[name], "note": ""} for name in IDS])
    write_csv(db / "mapping" / "source_map.csv",
              [{"original_name": name, "source_id": IDS[name]} for name in IDS])
    write_csv(db / "mapping" / "attribute_map.csv",
              [{"original_name": "lifetime_yr", "attribute_id": "ATTR_00001"},
               {"original_name": "cost", "attribute_id": "ATTR_00002"}])
    write_yaml(db / "unmapped_entity" / "pumps.yaml", [{
        "technology_name": "Pump",
        "attributes": [{"attribute_name": "lifetime_yr", "value": 30, "attribute_notes": note},
                       {"attribute_name": "cost", "value": 77}],
        "sources": [
            {"source_name": OPEN, "source_description": text[OPEN], "source_locator": locator,
             "redistribution_permitted": STATUS[OPEN], "linked_attribute": ["lifetime_yr"]},
            {"source_name": CLOSED, "source_description": text[CLOSED],
             "redistribution_permitted": STATUS[CLOSED], "linked_attribute": ["cost"]}]}])
    write_yaml(db / "linked_entity" / "linked_entity.yaml", [{
        "linked_entity_id": "LE_00001", "tech_id": "TECH_00001",
        "values": [{"attribute_id": "ATTR_00001", "value": 30, "note": note},
                   {"attribute_id": "ATTR_00002", "value": 77}],
        "sources": [{"source_id": IDS[OPEN], "linked_attributes": ["ATTR_00001"]},
                    {"source_id": IDS[CLOSED], "linked_attributes": ["ATTR_00002"]}]}])
    return db


class ReleaseText(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.out = self.folder / "release"

    def run_quietly(self, function, *args):
        with redirect_stdout(StringIO()) as output:
            status = function(*args)
        self.output = output.getvalue()
        return status

    def build(self, **options):
        return self.run_quietly(build_release.build, write_db(self.folder, **options), self.out)

    def released(self):
        """The staging record, the linked record, and the source descriptions of the release."""
        staged = build_release.read_records(self.out / "unmapped_entity" / "pumps.yaml")[0]
        linked = build_release.read_records(self.out / "linked_entity" / "linked_entity.yaml")[0]
        registry = {row["source_name"]: row["source_description"]
                    for row in build_release.read_csv(self.out / "secondary" / "source.csv")}
        staging = {entry["source_name"]: entry["source_description"] for entry in staged["sources"]}
        self.assertEqual(registry, staging)
        return staged, linked, registry

    def assertDescription(self, name, text, expected):
        self.assertEqual(self.build(descriptions={name: text}), 0, self.output)
        self.assertEqual(self.released()[2][name], expected)
        listed = [row["file"] for row in build_release.read_csv(self.out / "WITHHELD.csv")
                  if row["item"] == "source_description"]
        self.assertEqual(listed, [] if expected == text else
                         ["secondary/source.csv", "unmapped_entity/pumps.yaml"])

    def test_values_are_released_as_before(self):
        self.assertEqual(self.build(), 0, self.output)
        staged, linked, _ = self.released()
        self.assertEqual([a["value"] for a in staged["attributes"]], [30])
        self.assertEqual([v["value"] for v in linked["values"]], [30])

    def test_description_with_a_withheld_value(self):
        self.assertDescription(CLOSED, "about 60-77 per pump", build_release.DESCRIPTION_WITHHELD)

    def test_description_with_an_amount_of_money(self):
        self.assertDescription(CLOSED, "between 50 and 90 CHF/kW", build_release.DESCRIPTION_WITHHELD)
        self.assertDescription(CLOSED, "costs € 5 today", build_release.DESCRIPTION_WITHHELD)

    def test_description_with_other_numbers_stays(self):
        self.assertDescription(CLOSED, "Pumps 2050+, volume 3 (24 Feb 2017)", "Pumps 2050+, volume 3 (24 Feb 2017)")

    def test_description_of_a_cleared_source_stays(self):
        self.assertDescription(OPEN, "Pumps cost 50 CHF/kW", "Pumps cost 50 CHF/kW")

    def test_place_in_the_workbook_is_cut_from_a_note(self):
        for place in (PLACE, PLACE.replace("Pumps row 7 ", ""),
                      'lost citation; cleaned workbook cites open_report under the label "cost " '
                      "(stray space), so ingestion did not link it"):
            self.assertEqual(self.build(note=f"Unit: years | Provenance: {place}"), 0, self.output)
            staged, linked, _ = self.released()
            expected = "Unit: years | Provenance: lost citation; the source workbook cites open_report"
            self.assertEqual(staged["attributes"][0]["attribute_notes"], expected)
            self.assertEqual(linked["values"][0]["note"], expected)

    def test_other_workbook_text_stops_the_build(self):
        for note in ("cell comment: ask the pump team", "from Pumps!C12", "see pumps_v2.xlsx",
                     "raw formula [a=1]*2", "workbook Pumps, row 7", "raw workbook says so"):
            self.assertEqual(self.build(note=note), 1, note)
            self.assertIn("LEAK", self.output)

    def test_place_in_a_published_document_stays(self):
        self.assertEqual(self.build(locator="Table 5, row 3; see the review of comments"), 0, self.output)

    def test_check_accepts_a_release_and_refuses_what_a_build_would_change(self):
        self.assertEqual(self.build(note=PLACE, descriptions={CLOSED: "77"}), 0, self.output)
        self.assertEqual(self.run_quietly(build_release.check, self.out), 0, self.output)
        path = self.out / "linked_entity" / "linked_entity.yaml"
        clean = path.read_text(encoding="utf-8")
        records = build_release.read_records(path)
        records[0]["values"][0]["note"] = PLACE
        write_yaml(path, records)
        self.assertEqual(self.run_quietly(build_release.check, self.out), 1)
        path.write_text(clean, encoding="utf-8")
        self.assertEqual(self.run_quietly(build_release.check, self.out), 0, self.output)
        registry = build_release.read_csv(self.out / "secondary" / "source.csv")
        registry[1]["source_description"] = "77 CHF"
        write_csv(self.out / "secondary" / "source.csv", registry)
        self.assertEqual(self.run_quietly(build_release.check, self.out), 1)

    def test_check_staging_refuses_the_same_texts(self):
        self.assertEqual(self.build(), 0, self.output)
        path = self.out / "unmapped_entity" / "pumps.yaml"
        check = lambda: self.run_quietly(build_release.check_staging, [path], self.out)
        self.assertEqual(check(), 0, self.output)
        for field, text in (("attribute_notes", PLACE), ("source_description", "77 CHF")):
            records = build_release.read_records(path)
            original = json.dumps(records)
            target = records[0]["attributes"][0] if field == "attribute_notes" else records[0]["sources"][1]
            target[field] = text
            write_yaml(path, records)
            self.assertEqual(check(), 1, field)
            path.write_text(original, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
