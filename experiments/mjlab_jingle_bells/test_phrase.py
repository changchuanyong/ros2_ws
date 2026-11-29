from hashlib import sha256
from pathlib import Path
import sys
import unittest

from probe import DT, FROZEN_SCORE, shortest_pairs


BASE = Path(__file__).resolve().parent
sys.path[:0] = [str(BASE.parent / "mjlab_droq_bimanual"),
               str(BASE.parent.parent / "src/ros2_rm_robot/rm_mujoco")]
from schedule import Schedule


class PhraseTests(unittest.TestCase):
    def setUp(self):
        score = BASE / "phrase.yaml"
        self.assertEqual(sha256(score.read_bytes()).hexdigest(), FROZEN_SCORE)
        self.notes = tuple((note.midi, note.start, note.end) for note in Schedule(score).notes)

    def test_frozen_pitches_and_72_bpm(self):
        self.assertEqual([note[0] for note in self.notes], [71] * 7 + [74, 67, 69, 71])
        beats = [0, 1, 2, 4, 5, 6, 8, 9, 10, 11, 12]
        lengths = [1, 1, 2, 1, 1, 2, 1, 1, 1, 1, 2]
        for i, ((_, on, off), beat, length) in enumerate(zip(self.notes, beats, lengths)):
            self.assertAlmostEqual(on, 0.5 + beat * 60 / 72, places=8)
            self.assertAlmostEqual(off - on, length * 60 / 72 * (1 if i == 10 else .6), places=8)

    def test_pair_probes_preserve_grid_phase_and_minimum_gap(self):
        pairs = shortest_pairs(self.notes)
        self.assertEqual({tuple(note[0] for note in pair) for pair in pairs},
                         {(71, 71), (71, 74), (74, 67), (67, 69), (69, 71)})
        for left, right in pairs:
            self.assertAlmostEqual(right[1] - left[2], 1 / 3, places=8)
            self.assertTrue(0.5 <= left[1] < 0.5 + DT + 1e-8)
            self.assertTrue(any(
                a[0] == left[0] and b[0] == right[0]
                and abs((a[1] - left[1]) / DT - round((a[1] - left[1]) / DT)) < 1e-8
                and abs((a[1] - left[1]) - (b[1] - right[1])) < 1e-8
                for a, b in zip(self.notes, self.notes[1:])
            ))
