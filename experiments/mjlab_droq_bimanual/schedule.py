"""Compile an explicitly fingered score to four press slots."""

from bisect import bisect_right
from dataclasses import dataclass
import math

from rm_mujoco.performance import load_events


SLOT_NAMES = ("right_0", "left_0", "left_1", "left_2")
SLOTS_BY_HAND = {"right": (0,), "left": (1, 2, 3)}


@dataclass(frozen=True)
class Note:
    event_id: int
    midi: int
    hand: str
    finger: str
    start: float
    end: float
    slot: int

    @property
    def key(self):
        return self.midi - 21


class Schedule:
    def __init__(self, path):
        events = load_events(path)["events"]
        lanes = [[] for _ in SLOT_NAMES]
        by_key, by_finger, notes = {}, {}, []
        for event in sorted(events, key=lambda row: (row["start"], row["note"], row["id"])):
            hand, finger = event.get("hand"), event.get("finger")
            event_id, midi = event["id"], event["note"]
            if hand is None or finger is None:
                raise ValueError(f"Event {event_id} requires explicit hand and finger")
            start, end = float(event["start"]), float(event["end"])
            previous_key = by_key.get(midi)
            if previous_key is not None and start < previous_key.end:
                raise ValueError(f"Events {previous_key.event_id} and {event_id} overlap on MIDI key {midi}")
            previous_finger = by_finger.get((hand, finger))
            if previous_finger is not None and start < previous_finger.end:
                raise ValueError(f"Events {previous_finger.event_id} and {event_id} overlap on {hand} {finger}")
            slot = next((index for index in SLOTS_BY_HAND[hand]
                         if not lanes[index] or lanes[index][-1].end <= start), None)
            if slot is None:
                raise ValueError(f"Event {event_id} exceeds {hand} press-slot capacity at {start}s")
            note = Note(event_id, midi, hand, finger, start, end, slot)
            lanes[slot].append(note)
            by_key[midi] = by_finger[(hand, finger)] = note
            notes.append(note)
        self.notes = tuple(notes)
        self.lanes = tuple(tuple(lane) for lane in lanes)
        self.starts = tuple(tuple(note.start for note in lane) for lane in self.lanes)

    def at(self, time):
        """Each slot returns its active note and next note at a local episode time."""
        if not math.isfinite(time) or time < 0:
            raise ValueError(f"Invalid episode time: {time}")
        targets = []
        for lane, starts in zip(self.lanes, self.starts):
            cursor = bisect_right(starts, time)
            active = lane[cursor - 1] if cursor and time < lane[cursor - 1].end else None
            targets.append((active, lane[cursor] if cursor < len(lane) else None))
        return tuple(targets)

    def batch(self, times):
        return tuple(self.at(time) for time in times)
