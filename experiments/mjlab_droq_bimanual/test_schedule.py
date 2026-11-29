import unittest
from unittest.mock import patch

from run import HERE, schedule_report
from rm_mujoco.performance import validate_events
from schedule import Schedule, SLOT_NAMES


def ids(targets, column=0):
    return [pair[column].event_id if pair[column] is not None else None for pair in targets]


def event(event_id, midi, hand, finger, start=0.5, end=0.9):
    return dict(id=event_id, hand=hand, finger=finger, note=midi,
                start=start, end=end, velocity=85)


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.score = Schedule(HERE / "framework_phrase.yaml")

    def compile(self, events):
        score = validate_events(dict(format="piano_fingering/1", events=events))
        with patch("schedule.load_events", return_value=score):
            return Schedule("<test events>")

    def test_repeated_right_key_and_held_left_chord(self):
        self.assertEqual(ids(self.score.at(0.5)), [4, 1, 2, 3])
        self.assertEqual(ids(self.score.at(0.755)), [None, 1, 2, 3])
        self.assertEqual(ids(self.score.at(0.755), 1), [5, None, None, None])
        self.assertEqual(ids(self.score.at(0.9)), [5, 1, 2, 3])
        self.assertEqual(ids(self.score.at(1.3)), [6, 1, 2, 3])
        self.assertEqual(ids(self.score.at(1.6)), [6, None, None, None])
        self.assertEqual(self.score.at(1.8), ((None, None),) * 4)

    def test_environments_use_independent_clocks(self):
        first, second, ended, reset = self.score.batch((0.5, 1.3, 1.8, 0))
        self.assertEqual(ids(first), [4, 1, 2, 3])
        self.assertEqual(ids(second), [6, 1, 2, 3])
        self.assertEqual(ids(ended, 1), [None] * 4)
        self.assertEqual(ids(reset, 1), [4, 1, 2, 3])

    def test_every_event_appears_in_report(self):
        report = schedule_report(HERE / "framework_phrase.yaml", self.score, SLOT_NAMES)
        scheduled = {event_id for frame in report["timeline"] for event_id in frame["active"]
                     if event_id is not None}
        self.assertEqual(scheduled, set(range(1, 7)))
        self.assertEqual([note["physical_key"] for note in report["notes"]], [27, 31, 34, 51, 51, 46])

    def test_slot_reuse_keeps_other_held_notes(self):
        score = self.compile([event(3, 50, "left", "little", 0.9, 1.0),
                              event(2, 55, "left", "thumb", 0.5, 1.1),
                              event(1, 48, "left", "little")])
        self.assertEqual(ids(score.at(0.5)), [None, 1, 2, None])
        self.assertEqual(ids(score.at(0.9)), [None, 3, 2, None])

    def test_overlapping_finger_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "overlap on left index"):
            self.compile([event(1, 52, "left", "index"), event(2, 54, "left", "index")])

    def test_overlapping_physical_key_across_hands_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "overlap on MIDI key 60"):
            self.compile([event(1, 60, "left", "thumb"), event(2, 60, "right", "index")])

    def test_four_left_notes_exceed_capacity(self):
        fingers = ("little", "ring", "middle", "thumb")
        with self.assertRaisesRegex(ValueError, "exceeds left press-slot capacity"):
            self.compile([event(i + 1, 48 + i, "left", finger) for i, finger in enumerate(fingers)])

    def test_missing_finger_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "requires explicit hand and finger"):
            self.compile([event(1, 72, "right", None)])


if __name__ == "__main__":
    unittest.main()
