"""
Tests for the label check and for the process lookup of Step 2.

All names, carriers, and IDs are made up. No LLM is called: where Step 2 would
ask one, the test answers.

    python -m unittest discover -s tests
"""

import csv
import importlib
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "2_harmonise")]

import check_labels  # noqa: E402

CARRIERS = {
    "H2": "Hydrogen", "CH4": "Methane", "NH3": "Ammonia", "CO": "Carbon Monoxide",
    "CO2": "Carbon Dioxide", "Grid": "Electricity from Grid", "Home": "Electricity in Buildings",
    "Warm": "Thermal Energy in Buildings", "Hot": "Process Heat Industrial",
}
CARRIER_IDS = {code: f"CARR_{i:05d}" for i, code in enumerate(CARRIERS, start=1)}


def write_csv(path, rows, columns=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns or list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def write_db(folder, plants, exceptions=(), old_lookup=False):
    """
    Write a small motel-db.

    ``plants`` is a list of (source name, tech_id, technology name, process_id,
    process name, inputs, outputs); a repeated ID keeps its first label.
    """
    db = Path(folder) / "motel-db"
    technologies, processes, process_map, linked, records = {}, {}, [], [], []
    for number, (name, tech_id, tech_name, process_id, process_name, inputs, outputs) in enumerate(plants, 1):
        technologies.setdefault(tech_id, {
            "tech_id": tech_id, "technology_name": tech_name, "technology_variant": "",
            "main_process": process_id})
        processes.setdefault(process_id, {
            "process_id": process_id, "process_name": process_name,
            "feedstocks": str(inputs) if inputs else "", "products": str(outputs) if outputs else ""})
        process_map.append({
            "original_name": "plant", "input_carriers": "; ".join(sorted(inputs)),
            "output_carriers": "; ".join(sorted(outputs)), "process_name": process_name,
            "process_id": process_id, "status": "created"})
        linked.append({"linked_entity_id": f"LE_{number:05d}", "technology_name": name})
        records.append({
            "linked_entity_id": f"LE_{number:05d}", "tech_id": tech_id, "process_id": process_id,
            "balancing": {"inputs": [{"carrier_id": CARRIER_IDS[code]} for code in inputs],
                          "outputs": [{"carrier_id": CARRIER_IDS[code]} for code in outputs]}})
    if old_lookup:
        process_map = [{key: row[key] for key in ("original_name", "process_name", "process_id", "status")}
                       for row in process_map]
    write_csv(db / "secondary" / "technology.csv", list(technologies.values()))
    write_csv(db / "secondary" / "process.csv", list(processes.values()))
    write_csv(db / "controlled_vocabulary" / "carrier.csv",
              [{"carrier_id": CARRIER_IDS[code], "carrier_name": name} for code, name in CARRIERS.items()])
    write_csv(db / "mapping" / "carrier_map.csv",
              [{"original_name": code, "carrier_name": name, "carrier_id": CARRIER_IDS[code], "status": "created"}
               for code, name in CARRIERS.items()])
    write_csv(db / "mapping" / "process_map.csv", process_map)
    write_csv(db / "mapping" / "unmapped_to_linked.csv", linked)
    write_csv(db / "mapping" / "label_exceptions.csv",
              [dict(zip(("check", "entry_id", "original_names", "reason"), row)) for row in exceptions],
              ["check", "entry_id", "original_names", "reason"])
    (db / "linked_entity").mkdir(exist_ok=True)
    # JSON is valid YAML.
    (db / "linked_entity" / "linked_entity.yaml").write_text(json.dumps(records), encoding="utf-8")
    return db


HYDROGEN = ("H2_Plant", "TECH_00001", "H2 Turbine", "PROC_00001",
            "Hydrogen-Fueled Turbine Electricity Generation", ["H2"], ["Grid"])
METHANE = ("CH4_Plant", "TECH_00002", "CH4 Turbine", "PROC_00002",
           "Methane-Fueled Turbine Electricity Generation", ["CH4"], ["Grid"])


def changed(plant, **fields):
    """A copy of a plant with some of its fields replaced."""
    names = ("name", "tech_id", "tech_name", "process_id", "process_name", "inputs", "outputs")
    return tuple(fields.get(key, value) for key, value in zip(names, plant))


class LabelCheck(unittest.TestCase):
    def check(self, *plants, **options):
        with tempfile.TemporaryDirectory() as folder:
            return check_labels.check_labels(write_db(folder, plants, **options))

    def assertFinds(self, problems, *expected):
        """``expected`` are the (check, entry_id) pairs that must be reported, and no others."""
        self.assertEqual({(problem.check, problem.entry_id) for problem in problems}, set(expected),
                         [str(problem) for problem in problems])

    def test_labels_that_fit(self):
        self.assertFinds(self.check(HYDROGEN, METHANE))

    def test_process_names_another_fuel(self):
        self.assertFinds(self.check(changed(HYDROGEN, process_name="Ammonia-Fueled Turbine Electricity Generation")),
                         ("input", "PROC_00001"))

    def test_technology_names_another_fuel(self):
        self.assertFinds(self.check(changed(HYDROGEN, tech_name="CH4 Turbine")), ("input", "TECH_00001"))

    def test_fuel_that_is_only_an_output(self):
        self.assertFinds(self.check(changed(HYDROGEN, process_name="Methane-Fired Reactor", outputs=["CH4"])),
                         ("input", "PROC_00001"))

    def test_label_names_another_product(self):
        problems = self.check(changed(HYDROGEN, process_name="Hydrogen to Methane", outputs=["NH3"]))
        self.assertFinds(problems, ("output", "PROC_00001"))

    def test_label_promises_electricity_heat_cooling_or_capture(self):
        for label, outputs in (("Hydrogen-Fueled Electricity Generation", ["Warm"]),
                               ("Hydrogen-Fueled Boiler", ["Grid"]),
                               ("Hydrogen-Fueled Air Conditioning", ["Warm"]),
                               ("Hydrogen-Fueled Turbine with CCS", ["Grid"])):
            with self.subTest(label):
                self.assertFinds(self.check(changed(HYDROGEN, process_name=label, outputs=outputs)),
                                 ("output", "PROC_00001"))

    def test_place_of_use(self):
        for label, outputs in (("Hydrogen-Fueled Boiler for Buildings", ["Hot"]),
                               ("Hydrogen-Fueled Boiler for Industrial Use", ["Warm"])):
            with self.subTest(label):
                self.assertFinds(self.check(changed(HYDROGEN, process_name=label, outputs=outputs)),
                                 ("use", "PROC_00001"))

    def test_two_names_share_a_technology_and_a_process(self):
        home = ("Home_Store", "TECH_00001", "Battery", "PROC_00001", "Battery Storage", [], [])
        self.assertFinds(self.check(home, changed(home, name="Grid_Store")),
                         ("shared", "TECH_00001"), ("shared", "PROC_00001"))

    def test_shared_process_covers_the_feedstocks_of_both(self):
        """The feedstocks can only be right for one of the two names that share a process."""
        problems = self.check(HYDROGEN, changed(METHANE, process_id="PROC_00001"))
        self.assertFinds(problems, ("shared", "PROC_00001"), ("input", "PROC_00001"), ("carriers", "PROC_00001"))

    def test_main_process_differs_from_the_records(self):
        first = ("Store", "TECH_00001", "Battery", "PROC_00001", "Battery Storage", [], [])
        self.assertFinds(self.check(first, changed(first, process_id="PROC_00002", process_name="Grid Battery")),
                         ("process", "TECH_00001"))

    def test_two_entries_with_one_name(self):
        self.assertFinds(self.check(HYDROGEN, changed(METHANE, inputs=["H2"], tech_name="H2-Turbine",
                                                      process_name=HYDROGEN[4])),
                         ("name", "TECH_00001"), ("name", "PROC_00001"))

    def test_lookup_by_name_alone(self):
        self.assertFinds(self.check(HYDROGEN, old_lookup=True), ("lookup", ""))

    def test_exceptions(self):
        first = ("Home_Store", "TECH_00001", "Battery", "PROC_00001", "Battery Storage", [], [])
        second = changed(first, name="Grid_Store", tech_id="TECH_00002", tech_name="Large Battery")
        shared = ("shared", "PROC_00001", "Grid_Store; Home_Store")
        self.assertFinds(self.check(first, second), ("shared", "PROC_00001"))
        self.assertFinds(self.check(first, second, exceptions=[(*shared, "the same process")]))
        problems = self.check(first, second, exceptions=[(*shared, "")])
        self.assertFinds(problems, ("shared", "PROC_00001"), ("exception", "PROC_00001"))
        self.assertIn("without a reason", " ".join(map(str, problems)))
        # A third name is not covered by the exception for the first two.
        third = changed(second, name="New_Store", tech_id="TECH_00003", tech_name="New Battery")
        self.assertFinds(self.check(first, second, third, exceptions=[(*shared, "the same process")]),
                         ("shared", "PROC_00001"), ("exception", "PROC_00001"))
        self.assertFinds(self.check(HYDROGEN, exceptions=[(*shared, "no longer true")]), ("exception", "PROC_00001"))

    def test_only_the_records_of_a_run(self):
        wrong = changed(HYDROGEN, process_name="Ammonia-Fueled Turbine Electricity Generation")
        with tempfile.TemporaryDirectory() as folder:
            db = write_db(folder, [wrong, METHANE])
            self.assertEqual(check_labels.check_labels(db, ["LE_00002"]), [])
            self.assertEqual(len(check_labels.check_labels(db, ["LE_00001"])), 1)
            with redirect_stdout(StringIO()):
                self.assertEqual(check_labels.main([str(db)]), 1)


def staged(name, inputs, outputs, process_name="plant"):
    return {"technology_name": name, "technology": {"process_name": process_name},
            "balancing": {"inputs": [{"carrier_name": code} for code in inputs],
                          "outputs": [{"carrier_name": code} for code in outputs]}}


class ProcessLookup(unittest.TestCase):
    """Step 2 on a made-up database in a temporary folder."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def load(self, *plants, **options):
        self.db = write_db(self.folder, plants, **options)
        with mock.patch.dict(os.environ, {"MOTEL_DATA": str(self.folder)}):
            sys.modules.pop("harmonise_helpers", None)
            self.hh = importlib.import_module("harmonise_helpers")
        self.addCleanup(sys.modules.pop, "harmonise_helpers", None)
        self.assertEqual(self.hh.DB_DIR, self.db.resolve())

    def resolve(self, *records, match=None):
        """Resolve staged records. ``match`` is the LLM's answer for every process and technology."""
        candidates = {kind: found for kind, found in self.hh.collect_candidates(records).items()
                      if kind in ("technology", "process")}
        self.output = StringIO()
        with redirect_stdout(self.output), \
                mock.patch.object(self.hh.llm_client, "ask_json", side_effect=AssertionError("LLM called")), \
                mock.patch.object(self.hh, "llm_name_from_schema",
                                  side_effect=lambda kind, candidate, *_: candidate[f"{kind}_name"]), \
                mock.patch.object(self.hh, "llm_fill_fields", side_effect=lambda row, *_, **__: row), \
                mock.patch.object(self.hh, "validate_row"), \
                mock.patch.object(self.hh, "llm_match_entity",
                                  side_effect=lambda kind, *_: (match or {}).get(kind)):
            resolution = self.hh.resolve_entities_step(candidates, {}, use_llm=match is not None)
        self.resolved = resolution["resolved_ids"] if isinstance(resolution, dict) else resolution[0]
        return [self.resolved["process"][self.hh.process_key(record)] for record in records]

    def test_known_name_with_another_fuel_or_product(self):
        self.load(HYDROGEN)
        ids = self.resolve(staged("a", ["H2"], ["Grid"]), staged("b", ["CH4"], ["Grid"]), staged("c", ["H2"], ["Hot"]))
        self.assertEqual(ids, ["PROC_00001", "PROC_00002", "PROC_00003"])
        rows = {row["process_id"]: row for row in check_labels.read_csv(self.db / "secondary" / "process.csv")}
        self.assertEqual((rows["PROC_00002"]["feedstocks"], rows["PROC_00002"]["products"]), ("['CH4']", "['Grid']"))
        self.assertEqual(rows["PROC_00001"]["feedstocks"], "['H2']")
        # write_db leaves out some columns; the new rows still belong to the right headers.
        self.assertEqual(list(rows["PROC_00001"]), self.hh.ENTITY_CONFIG["process"]["cols"])
        # The next run finds all three again.
        self.assertEqual(self.resolve(staged("b", ["CH4"], ["Grid"]), staged("c", ["H2"], ["Hot"])), ids[1:])

    def test_order_of_carriers_does_not_matter(self):
        self.load(changed(HYDROGEN, inputs=["CO", "H2"]))
        self.assertEqual(self.resolve(staged("a", ["H2", "CO"], ["Grid"])), ["PROC_00001"])
        self.assertEqual(self.hh.carrier_list(["d", "a", "c", "b", "a", None]), "a; b; c; d")

    def test_old_lookup_is_ignored(self):
        self.load(HYDROGEN, old_lookup=True)
        self.assertEqual(self.resolve(staged("a", ["CH4"], ["Grid"])), ["PROC_00002"])

    def test_llm_proposes_an_entry_with_other_carriers(self):
        self.load(HYDROGEN)
        proposal = {"technology": "TECH_00001", "process": "PROC_00001"}
        self.assertEqual(self.resolve(staged("b", ["CH4"], ["Grid"]), match=proposal), ["PROC_00002"])
        self.assertEqual(self.resolved["technology"]["b"], "TECH_00002")
        self.assertIn("[CHECK] not merged", self.output.getvalue())

    def test_llm_proposes_an_entry_without_carriers(self):
        self.load(("Home_Store", "TECH_00001", "Battery", "PROC_00001", "Home Battery", [], []))
        proposal = {"technology": "TECH_00001", "process": "PROC_00001"}
        self.assertEqual(self.resolve(staged("Grid_Store", [], [], "large battery"), match=proposal), ["PROC_00002"])
        self.assertEqual(self.resolved["technology"]["Grid_Store"], "TECH_00002")

    def test_llm_proposes_an_entry_with_the_same_carriers(self):
        self.load(HYDROGEN)
        proposal = {"technology": "TECH_00001", "process": "PROC_00001"}
        self.assertEqual(self.resolve(staged("b", ["H2"], ["Grid"], "engine"), match=proposal), ["PROC_00001"])
        self.assertEqual(self.resolved["technology"]["b"], "TECH_00001")


if __name__ == "__main__":
    unittest.main()
