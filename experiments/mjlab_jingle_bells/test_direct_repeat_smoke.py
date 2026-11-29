import sys
import unittest
from pathlib import Path


BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE.parent / "mjlab_droq_bimanual"))
sys.path.insert(0, str(BASE.parents[1] / "src/ros2_rm_robot/rm_mujoco"))

from direct_repeat_smoke import repeat_notes


class DirectRepeatSmokeTests(unittest.TestCase):
    def test_smoke_task_uses_first_two_frozen_b4_events(self):
        notes = repeat_notes(BASE / "phrase.yaml")
        self.assertEqual([note[0] for note in notes], [71, 71])
        self.assertAlmostEqual(notes[0][1], 0.5)
        self.assertAlmostEqual(notes[1][1] - notes[0][1], 5 / 6)

    def test_rejects_non_frozen_score_shape(self):
        with self.assertRaises(ValueError):
            repeat_notes(BASE.parent / "mjlab_droq_bimanual" / "right_c5.yaml")


if __name__ == "__main__":
    unittest.main()