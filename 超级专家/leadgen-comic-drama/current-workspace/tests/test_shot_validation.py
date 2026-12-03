import copy
import importlib.util
import json
from pathlib import Path
import unittest


ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location(
    "shot_validation", ROOT / "agent" / "shot_validation.py"
)
shot_validation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shot_validation)


class ShotValidationMigrationTests(unittest.TestCase):
    def test_source_cases_validate_in_target(self):
        for name, count, duration in (
            ("quote-gap", 10, 53),
            ("reachability", 5, 28),
        ):
            with self.subTest(name=name):
                directory = ROOT / "tests" / "fixtures" / name
                data = json.loads((directory / "shots.json").read_text(encoding="utf-8"))
                self.assertEqual(shot_validation.validate(data, directory), [])
                self.assertEqual(len(data["shots"]), count)
                self.assertEqual(
                    sum(shot["duration_seconds"] for shot in data["shots"]), duration
                )

    def test_invalid_references_still_fail(self):
        directory = ROOT / "tests" / "fixtures" / "quote-gap"
        data = json.loads((directory / "shots.json").read_text(encoding="utf-8"))
        bad = copy.deepcopy(data)
        bad["shots"][0]["asset_refs"] = ["../outside.png"]
        self.assertTrue(
            any("escapes work directory" in error for error in shot_validation.validate(bad, directory))
        )


if __name__ == "__main__":
    unittest.main()
