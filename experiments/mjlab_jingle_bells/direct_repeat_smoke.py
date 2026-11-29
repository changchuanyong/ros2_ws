"""Train or independently evaluate a policy-controlled two-note B4 repeat."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys
from unittest.mock import patch


BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE.parent / "mjlab_droq_bimanual"))
sys.path.insert(0, str(BASE.parents[1] / "src/ros2_rm_robot/rm_mujoco"))

NUM_ENVS = 8
TRANSITIONS = 4096
REPLAY_CAPACITY = 4096


def repeat_notes(score_path):
    from schedule import Schedule

    notes = tuple((item.midi, item.start, item.end) for item in Schedule(score_path).notes[:2])
    if len(notes) != 2 or notes[0][0] != 71 or notes[1][0] != 71:
        raise ValueError("The smoke task requires the frozen score's first two B4 notes")
    return notes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("train", "evaluate"))
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--framework", type=Path, required=True)
    parser.add_argument("--score", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=303)
    args = parser.parse_args()

    from probe import configure_runtime, run_trials
    import train_phrase

    configure_runtime(args.snapshot.resolve(), args.framework.resolve())
    from ab_early_press import gated_droq
    from controller import adapt_frozen_controller, make_controller

    gated_droq.gate()
    score_hash = sha256(args.score.read_bytes()).hexdigest()
    if score_hash != train_phrase.FROZEN_SCORE:
        raise ValueError("The smoke task must use the frozen score")
    notes = repeat_notes(args.score)
    args.output.mkdir(parents=True, exist_ok=False)
    melody_cfg = make_controller(*adapt_frozen_controller(args.snapshot, args.output))

    if args.mode == "train":
        with patch.multiple(train_phrase, NUM_ENVS=NUM_ENVS, BUDGET=TRANSITIONS,
                            REPLAY_CAPACITY=REPLAY_CAPACITY):
            train_phrase.train(notes, melody_cfg, args.checkpoint, args.output)
        return

    import torch
    from droq_core import Actor

    data = torch.load(args.checkpoint, map_location=train_phrase.DEVICE, weights_only=True)
    if data["counts"]["transitions"] != TRANSITIONS or tuple(data["shape"][:2]) != (21, 1):
        raise ValueError("Checkpoint is not the expected direct-repeat smoke policy")
    actor = Actor(*data["shape"]).to(train_phrase.DEVICE).eval()
    actor.load_state_dict(data["actor"])
    with torch.no_grad():
        torch.testing.assert_close(actor(data["probe_obs"], deterministic=True)[0],
                                   data["probe_action"], rtol=0, atol=0)

    trial = train_phrase.training_trials(notes)[0]

    def command(observations):
        action = actor(observations["actor"], deterministic=True)[0]
        return train_phrase.right_command(action, data["qmax"])

    rows = run_trials([trial] * 4, args.seed, args.output, melody_cfg, action=command)
    metadata = dict(
        mode="deterministic_policy_only",
        score_sha256=score_hash,
        checkpoint_sha256=sha256(args.checkpoint.read_bytes()).hexdigest(),
        transitions=TRANSITIONS,
        seed=args.seed,
        rollouts=len(rows),
        notes=notes,
        rule_press_commands=False,
        action_interface="fixed B4 qdes; left locked",
        observation_phase="legacy release-conditioned score cursor",
        per_note_reset=False,
    )
    with (args.output / "evaluation.json").open("x", encoding="utf-8") as stream:
        json.dump(metadata, stream, indent=2)


if __name__ == "__main__":
    sys.exit(main())