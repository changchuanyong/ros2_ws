"""Evaluate captured passive-key edges with the existing offline multikey gate."""

import argparse
import json
from pathlib import Path
import sys
import numpy as np


def transition_delays(item, result, times, trace):
    delays = []
    for note_index, note in enumerate(result["notes"][1:], 1):
        prev = result["notes"][note_index - 1]
        switched = np.flatnonzero(trace[:, 0] >= note_index)
        begin = switched[0] if len(switched) else None
        finished = (np.flatnonzero((trace[:, 0] == note_index) & (trace[:, 1] == 0))
                    if begin is not None else ())
        reach = finished[0] if len(finished) else None
        contact = (np.flatnonzero((trace[:, 0] == note_index) & (trace[:, 4] > 0))
                   if reach is not None else ())
        contact = next((index for index in contact if index >= reach), None)
        delays.append(dict(
            pair=item["pair"][note_index - 1:note_index + 1],
            planned_release_s=item["notes"][note_index - 1][2],
            prior_release_s=prev["observed_off_s"], next_on_s=note["observed_on_s"],
            switch_s=float(times[begin]) if begin is not None else None,
            travel_end_s=float(times[reach]) if reach is not None else None,
            next_contact_s=float(times[contact]) if contact is not None else None,
        ))
    return delays


TIMING_ERRORS = ("onset_error_s", "release_error_s", "duration_error_s")


def max_timing_error(row):
    return max(abs(note[field]) for note in row["result"]["notes"] for field in TIMING_ERRORS)


def export_rollout_midi(row, path):
    result = row["result"]
    if len(row["notes"]) != 11 or not result["valid_edge_sequence"] or not result["safety_pass"]:
        raise ValueError("MIDI export needs 11 correctly played notes with clear safety checks")
    if len(row["edges"]) != 22:
        raise ValueError("Expected 22 actual MIDI edges")
    package = Path(__file__).resolve().parents[2] / "src/ros2_rm_robot/rm_piano_player"
    sys.path.insert(0, str(package))
    from rm_piano_player.midi_file import export_midi

    events = path.with_name(path.stem + "_edges.jsonl")
    if path.exists():
        raise FileExistsError(path)
    with events.open("x", encoding="utf-8") as out:
        for time, edge, key in row["edges"]:
            midi = dict(event="midi", type=edge, note=key + 21, channel=0,
                        velocity=85 if edge == "on" else 0,
                        monotonic_ns=round(time * 1_000_000_000))
            out.write(json.dumps(midi) + "\n")
    if export_midi(events, path) != 22:
        raise RuntimeError("Expected 22 actual MIDI edges")
    return row["trial"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--evaluator", type=Path, required=True)
    parser.add_argument("--trace", type=Path)
    parser.add_argument("--midi", type=Path, help="Export the best accepted 11-note rollout")
    parser.add_argument("--require-all", action="store_true", help="Require every captured rollout to pass")
    args = parser.parse_args()
    sys.path.insert(0, str(args.evaluator.resolve()))
    from melody_eval import evaluate_performance

    captured = json.loads(args.capture.read_text(encoding="utf-8"))
    times = motion = None
    if args.trace is not None:
        with np.load(args.trace) as trace:
            times, motion = trace["time_s"], trace["motion"]
        assert motion.shape[:2] == (len(times), len(captured["rows"]))
    rows = []
    for item in captured["rows"]:
        score = [(on, off, pitch - 21) for pitch, on, off in item["notes"]]
        edges = [(float("nan") if t is None else t, edge, key) for t, edge, key in item["edges"]]
        result = evaluate_performance(score, edges, safety=item["safety"])
        contact_ok = all(force["contact_fraction"] == 1. for force in item["safety"]["raw_force"])
        delays = None if motion is None else transition_delays(item, result, times, motion[:, item["trial"]])
        rows.append(dict(**item, result=result, score_contact_complete=contact_ok, transitions=delays))
    demanded = {tuple(row["pair"]) for row in rows}
    passed = {tuple(row["pair"]) for row in rows if row["result"]["passed"]}
    passed_count = sum(row["result"]["passed"] for row in rows)
    with args.report.open("x", encoding="utf-8") as out:
        json.dump(dict(seed=captured["seed"], expected_pairs=sorted(demanded),
                       passed_pairs=sorted(passed), passed_rollouts=passed_count,
                       total_rollouts=len(rows), rows=rows), out, indent=2, allow_nan=False)
    print(f"Passed pairs: {len(passed)}/{len(demanded)}")
    print(f"Passed rollouts: {passed_count}/{len(rows)}")
    accepted = bool(rows) and (passed_count == len(rows) if args.require_all else passed == demanded)
    if args.midi and accepted:
        candidates = [row for row in rows if row["result"]["passed"] and len(row["notes"]) == 11]
        trial = export_rollout_midi(min(candidates, key=max_timing_error), args.midi)
        print(f"MIDI exported from trial {trial}")
    return 0 if accepted else 1


if __name__ == "__main__":
    sys.exit(main())
