"""Check a four-slot score or run the isolated Jetson physical regression."""

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import sys


HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent.parent / "src" / "ros2_rm_robot"
if SOURCE.is_dir():
    sys.path[:0] = [str(SOURCE / name) for name in ("rm_mujoco", "rm_piano_player")]


def write_json(path, payload):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2, allow_nan=False)
        stream.write("\n")


def schedule_report(score, schedule, slots):
    boundaries = sorted({0.0, *(time for note in schedule.notes for time in (note.start, note.end))})

    def event_ids(targets):
        return [note.event_id if note is not None else None for note in targets]

    timeline = []
    for time, targets in zip(boundaries, schedule.batch(boundaries)):
        current, upcoming = zip(*targets)
        timeline.append(dict(time_s=time, active=event_ids(current), upcoming=event_ids(upcoming)))
    return dict(score=score.name, score_sha256=sha256(score.read_bytes()).hexdigest(),
                slots=slots, notes=[dict(asdict(note), physical_key=note.key) for note in schedule.notes],
                timeline=timeline)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check-score", "replay"))
    parser.add_argument("--score", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, help="Frozen T-0070 Jetson runtime")
    parser.add_argument("--checkpoint", type=Path, help="Frozen T-0074 actor checkpoint")
    args = parser.parse_args()

    from schedule import SLOT_NAMES, Schedule

    schedule = Schedule(args.score)
    if args.mode == "replay":
        if args.snapshot is None or args.checkpoint is None:
            parser.error("replay requires --snapshot and --checkpoint")
        frozen_note = [(note.hand, note.finger, note.midi, note.start, note.end) for note in schedule.notes]
        if frozen_note != [("right", "index", 72, 0.5, 0.755)]:
            parser.error("The physical backend currently supports the frozen right C5 score only")

    args.output.mkdir(parents=True, exist_ok=False)
    write_json(args.output / "schedule.json", schedule_report(args.score, schedule, SLOT_NAMES))
    if args.mode == "check-score":
        print(f"Scheduled {len(schedule.notes)} notes into {len(SLOT_NAMES)} press slots.")
        return 0

    from jetson_replay import replay

    return replay(args.snapshot.resolve(), args.checkpoint.resolve(), args.output.resolve())


if __name__ == "__main__":
    sys.exit(main())
