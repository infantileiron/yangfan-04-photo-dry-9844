import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.business.shift_recipes import (  # noqa: E402
    RecipeBoard, StaleRecipeError, assign_to_shifts, eligible_for_shift,
    plan_booth_recipe,
)


def retest(sample, registered, value=22, booth="JG-T01", predicted=20):
    return {
        "sample_id": sample, "booth_id": booth, "measured_s": value,
        "predicted_s": predicted, "first_registered_at": registered,
    }


class ShiftRuleTests(unittest.TestCase):
    def test_late_registration_misses_shift_but_enters_next_one(self):
        records = [
            retest("A", "2026-11-26T07:50:00Z"),
            retest("B", "2026-11-26T09:10:00Z"),
            retest("C", "2026-11-27T07:40:00Z"),
        ]
        first = {"id": "D1", "booth_id": "JG-T01", "starts_at": "2026-11-26T09:00:00Z"}
        second = {"id": "D2", "booth_id": "JG-T01", "starts_at": "2026-11-27T09:00:00Z"}
        self.assertEqual([r["sample_id"] for r in eligible_for_shift(records, first)], ["A"])
        assignment = assign_to_shifts(records, [first, second])
        self.assertEqual([x["sample_id"] for x in assignment["buckets"]["D1"]], ["A"])
        self.assertEqual([x["sample_id"] for x in assignment["buckets"]["D2"]], ["B", "C"])

    def test_insufficient_booth_still_returns_trial_but_holds_signing(self):
        recipe = plan_booth_recipe(
            "JG-T01",
            candidates=[{"sample_id": "P1", "predicted_s": 21.2}],
            retests=[retest("A", "2026-11-26T07:50:00Z", value=24)],
        )
        self.assertEqual(recipe["status"], "hold")
        self.assertFalse(recipe["can_sign"])
        self.assertEqual(len(recipe["rows"]), 1)
        self.assertIsNotNone(recipe["rows"][0]["recommended_s"])

    def test_correction_expires_pending_recipe_and_other_booth_stays_active(self):
        board = RecipeBoard()
        for booth in ("A", "B"):
            for i in range(9):
                board.register_retest(retest(
                    f"S{i}", "2026-11-26T08:00:00Z", value=20 + i, booth=booth,
                ))
        stale_id = board.create_recipe(
            booth_id="A", candidates=[{"sample_id": "PA", "predicted_s": 20}],
        )["id"]
        other_id = board.create_recipe(
            booth_id="B", candidates=[{"sample_id": "PB", "predicted_s": 20}],
        )["id"]
        result = board.correct_measurement(sample_id="S1", booth_id="A", new_value=88)
        self.assertEqual([r["id"] for r in result["stale_recipes"]], [stale_id])
        replacement_id = result["recalculated_recipes"][0]["id"]
        with self.assertRaises(StaleRecipeError):
            board.sign_recipe(stale_id)
        self.assertEqual(board.get_recipe(other_id)["status"], "pending")
        signed = board.sign_recipe(replacement_id)
        self.assertEqual(signed["status"], "signed")

    def test_signed_snapshot_is_frozen_after_later_correction(self):
        board = RecipeBoard()
        for i in range(9):
            board.register_retest(retest(f"S{i}", "2026-11-26T08:00:00Z", value=20 + i))
        recipe_id = board.create_recipe(
            booth_id="JG-T01", candidates=[{"sample_id": "P1", "predicted_s": 20}],
        )["id"]
        signed = board.sign_recipe(recipe_id)
        snapshot = signed["signed_snapshot"]
        board.correct_measurement(sample_id="S2", new_value=100)
        after = board.get_recipe(recipe_id)
        self.assertEqual(after["status"], "signed")
        self.assertEqual(after["signed_snapshot"], snapshot)

    def test_atomic_batch_rejects_stale_sign_and_rolls_back(self):
        board = RecipeBoard()
        for i in range(9):
            board.register_retest(retest(f"S{i}", "2026-11-26T08:00:00Z", value=20 + i))
        recipe_id = board.create_recipe(
            booth_id="JG-T01", candidates=[{"sample_id": "P1", "predicted_s": 20}],
        )["id"]
        with self.assertRaises(StaleRecipeError):
            board.transaction([
                {"op": "correct", "sample_id": "S3", "new_value": 91},
                {"op": "sign", "recipe_id": recipe_id, "expected_version": 1},
            ])
        self.assertEqual(board.get_recipe(recipe_id)["status"], "pending")
        self.assertEqual(board.corrections, [])


if __name__ == "__main__":
    unittest.main()
