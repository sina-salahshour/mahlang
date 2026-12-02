"""Verify that catalog drift and unsupported completeness claims fail the gate."""

import csv
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inventory


class InventoryTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.catalog = Path(work.name) / "inventory.tsv"
        with inventory.CATALOG.open(encoding="utf-8", newline="") as file:
            row_reader = csv.DictReader(file, delimiter="\t")
            self.rows = {row["id"]: row for row in row_reader}
        override = patch.object(inventory, "CATALOG", self.catalog)
        override.start()
        self.addCleanup(override.stop)

    def write_catalog(self):
        with self.catalog.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, inventory.FIELDS, delimiter="\t", lineterminator="\n")
            writer.writeheader()
            writer.writerows(self.rows.values())

    def test_removing_an_opcode_fails_the_drift_gate(self):
        del self.rows["opcode.callkw"]
        self.write_catalog()
        with self.assertRaisesRegex(ValueError, "unclassified entries.*opcode.callkw"):
            inventory.load_catalog()

    def test_changing_a_declared_shape_fails_the_drift_gate(self):
        self.rows["opcode.callkw"]["operands"] = "A A*"
        self.write_catalog()
        with self.assertRaisesRegex(ValueError, "opcode.callkw: declared shape"):
            inventory.load_catalog()

    def test_reference_fixture_alone_cannot_mark_a_row_complete(self):
        row = self.rows["opcode.callkw"]
        row.update(status="complete", llvm="", fixture="", dynamic_coverage="")
        self.write_catalog()
        with self.assertRaisesRegex(ValueError, "complete coverage requires"):
            inventory.load_catalog()

    def test_missing_llvm_fixture_fails_the_gate(self):
        self.rows["opcode.call"]["fixture"] = "test_removed_fixture"
        self.write_catalog()
        with self.assertRaisesRegex(ValueError, "unknown fixture.*test_removed_fixture"):
            inventory.load_catalog()


if __name__ == "__main__":
    unittest.main()
