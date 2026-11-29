"""Warm-start a right-hand DroQ actor on verified transition tasks."""

import argparse
from dataclasses import replace
from hashlib import sha256
from inspect import signature
import json
import math
from pathlib import Path
import sys
from time import monotonic

import torch

from probe import (DT, FROZEN_SCORE, SUBSTEP, Trial, configure_runtime, full_phrase_trials,
                   make_env_cfg, run_trials, shortest_pairs)


BASELINE_SHA = "d4cb42287f9578211c915bbf3ef5d5194ffa995699aeb41671032bbdb5a1d791"
NUM_ENVS = 64
UTD = 1
BUDGET = 20_480
WARMUP = 512
REPLAY_CAPACITY = 20_000
DEVICE = "cuda:0"


def configure_observations(cfg):
    def term(env):
        return env.action_manager.get_term("press")

    def slot(p):
        return p._slots[p._worlds, p._note]

    def key_state(env):
        p = term(env)
        return env.sim.data.qpos[p._worlds, p._qs[slot(p)]].unsqueeze(1)

    def pad_force(env):
        return term(env)._normal_force.unsqueeze(1)

    def tip_to_key(env):
        p = term(env)
        return env.sim.data.site_xpos[:, p._site_global] - env.sim.data.geom_xpos[p._worlds, p._geoms[slot(p)]]

    def phase(env):
        p = term(env)
        on = p._starts[p._worlds, p._note]
        off = p._ends[p._worlds, p._note]
        return ((env.episode_length_buf * env.step_dt - on) / (off - on)).clamp(-1, 2).unsqueeze(1)

    def right_action(env):
        return env.action_manager.action[:, :1]

    dynamic = dict(key_state=key_state, contact=pad_force, tip_to_key=tip_to_key,
                   midi_phase=phase, last_action=right_action)
    for name in ("actor", "critic"):
        terms = cfg.observations[name].terms
        for key, func in dynamic.items():
            terms[key] = replace(terms[key], func=func, params={})
    return tip_to_key


def configure_rewards(cfg, tip_to_key):
    from mjlab.managers.metrics_manager import MetricsTermCfg
    from eval_play import PRESS_DEG, RELEASE_DEG, key_table

    accumulator = None
    key_ids = thresholds = upper = zero = note_threshold = None
    substeps = 0
    kp = cfg.rewards["key_press"]
    defaults = signature(kp.func).parameters
    press_weight, miss_weight, out_weight, false_weight = (
        kp.params.get(name, defaults[name].default)
        for name in ("w_press", "w_miss", "w_out", "w_false")
    )
    scale = cfg.rewards["fingering"].params["scale"]

    def measure(env):
        nonlocal accumulator, key_ids, thresholds, upper, zero, note_threshold, substeps
        p = env.action_manager.get_term("press")
        if accumulator is None:
            table = key_table(env)
            key_ids = table["qadrs"]
            thresholds = torch.as_tensor(table["press"], device=env.device, dtype=torch.float32)
            upper = torch.as_tensor(table["limit"], device=env.device, dtype=torch.float32)
            accumulator = torch.zeros(env.num_envs, device=env.device)
            zero = torch.zeros_like(accumulator)
            note_threshold = p._release + math.radians(RELEASE_DEG - PRESS_DEG)
        q = env.sim.data.qpos
        time = env.episode_length_buf * DT + p._substep * SUBSTEP
        window = (p._starts <= time[:, None]) & (time[:, None] < p._ends)
        on_key = q.gather(1, p._qs[p._slots]) > note_threshold[p._slots]
        target = (on_key & window).sum(1)
        misses = window.sum(1) - target
        total = (q[:, key_ids] > thresholds).sum(1)
        active_pitch = p._slots[p._worlds, p._note]
        current_pressed = (q[p._worlds, p._qs[active_pitch]] > note_threshold[active_pitch])
        outside = (window.sum(1) == 0) & current_pressed
        extra = (total - target - outside.long()).clamp_min(0)
        accumulator.add_(press_weight * target - miss_weight * misses - out_weight * outside - false_weight * extra)
        substeps += 1
        return zero

    def credit(env):
        nonlocal substeps
        if substeps != round(DT / SUBSTEP):
            raise RuntimeError(f"Expected one policy step of key observations, got {substeps}")
        result = accumulator / substeps
        accumulator.zero_()
        substeps = 0
        return result

    def fingering(env):
        return 1. / (1. + torch.linalg.vector_norm(tip_to_key(env), dim=1) / scale)

    previous_limits = cfg.rewards["joint_limit"]
    limits = dict(previous_limits.params)

    def joint_limits(env):
        previous = previous_limits.func(env, **limits)
        target_over = env.sim.data.qpos[:, limits["key_qadr"]] > limits["key_limit"] + limits["key_tol"]
        all_over = (env.sim.data.qpos[:, key_ids] > upper + limits["key_tol"]).float().sum(1)
        return previous - target_over.float() + all_over

    cfg.metrics["key_occupancy"] = MetricsTermCfg(func=measure, per_substep=True)
    cfg.rewards["key_press"] = replace(kp, func=credit, params={})
    cfg.rewards["fingering"] = replace(cfg.rewards["fingering"], func=fingering, params={})
    cfg.rewards["joint_limit"] = replace(previous_limits, func=joint_limits, params={})


def training_trials(notes):
    pose = full_phrase_trials(notes)[0].pose
    pairs = shortest_pairs(notes)
    travel = {(71, 71): .12, (71, 74): .10, (74, 67): .085, (67, 69): .095, (69, 71): .10}
    templates = [
        Trial(pair, .15, 0., travel[tuple(note[0] for note in pair)], .009, pose=pose)
        for pair in pairs
    ]
    return [templates[i % len(templates)] for i in range(NUM_ENVS)]


def right_command(value, limit):
    from droq_core import to_qdes
    qdes = to_qdes(value, limit)
    return torch.cat((qdes, qdes.new_zeros((len(qdes), 3))), dim=1)


def train(notes, melody_cfg, checkpoint, output):
    from droq_core import DroQ, Replay
    from mjlab.envs import ManagerBasedRlEnv
    from run import write_json

    if sha256(checkpoint.read_bytes()).hexdigest() != BASELINE_SHA:
        raise ValueError("Expected the frozen T-0074 single-note checkpoint")
    data = torch.load(checkpoint, map_location=DEVICE, weights_only=True)
    if tuple(data["shape"][:2]) != (21, 1):
        raise ValueError("T-0074 observation and action shapes changed")
    trials = training_trials(notes)
    duration = math.ceil((max(t.notes[-1][2] for t in trials) + .35) / DT) * DT
    cfg = make_env_cfg(trials, melody_cfg, duration)
    configure_rewards(cfg, configure_observations(cfg))
    limit = cfg.actions["press"].angle_max
    assert limit == data["qmax"]
    write_json(output / "config.json", dict(num_envs=NUM_ENVS, transitions=BUDGET, warmup=WARMUP, utd=UTD,
                                           right_actor_sha256=BASELINE_SHA, score_sha256=FROZEN_SCORE,
                                           episodes_s=duration, pairs=sorted({t.pair for t in trials})))
    env = ManagerBasedRlEnv(cfg=cfg, device=DEVICE)
    try:
        groups, _ = env.reset(seed=7)
        obs = groups["actor"]
        assert obs.shape == (NUM_ENVS, 21) and env.action_manager.action_term_dim == [1, 3]
        learner = DroQ(*data["shape"][:2], DEVICE, data["shape"][2])
        learner.actor.load_state_dict(data["learner"]["actor"])
        replay = Replay(REPLAY_CAPACITY, 21, 1, DEVICE)
        probe = obs.clone()
        started = monotonic()
        updates = completed = 0
        stats_path = output / "training.jsonl"
        with stats_path.open("x") as log:
            for transitions in range(NUM_ENVS, BUDGET + 1, NUM_ENVS):
                with torch.no_grad():
                    before = obs.clone()
                    action, _ = learner.actor(obs)
                    groups, reward, terminated, timeout, _ = env.step(right_command(action, limit))
                    nxt = groups["actor"]
                    if not bool(torch.isfinite(nxt).all() & torch.isfinite(reward).all()) or bool(terminated.any()):
                        raise RuntimeError(f"Invalid transition at {transitions}")
                    replay.add(before, action, reward, nxt, terminated, timeout)
                    if bool(timeout.any()):
                        if not bool(timeout.all()):
                            raise RuntimeError("Unexpected asynchronous reset")
                        completed += NUM_ENVS
                        obs = env.reset()[0]["actor"]
                    else:
                        obs = nxt
                if transitions > WARMUP:
                    for _ in range(NUM_ENVS * UTD):
                        loss = learner.update(replay.sample(256))
                    updates += NUM_ENVS * UTD
                if transitions % 1024 == 0 or transitions == BUDGET:
                    elapsed = monotonic() - started
                    row = dict(transitions=transitions, updates=updates, episodes=completed,
                               seconds=elapsed, transitions_per_s=transitions / elapsed,
                               losses=loss.tolist())
                    line = json.dumps(row, allow_nan=False)
                    log.write(line + "\n")
                    log.flush()
                    print("PHRASE_DROQ", line, flush=True)
        with torch.no_grad():
            probe_action = learner.actor(probe, deterministic=True)[0]
        temporary = output / "droq_phrase.partial"
        torch.save(dict(shape=data["shape"], qmax=limit, actor=learner.actor.state_dict(),
                        probe_obs=probe, probe_action=probe_action,
                        counts=dict(transitions=BUDGET, updates=updates, episodes=completed)),
                   temporary)
        temporary.replace(output / "droq_phrase.pt")
        print("PHRASE_DROQ_CHECKPOINT", output / "droq_phrase.pt", flush=True)
    finally:
        env.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("train", "evaluate"))
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--framework", type=Path, required=True)
    parser.add_argument("--score", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=101)
    args = parser.parse_args()
    configure_runtime(args.snapshot.resolve(), args.framework.resolve())
    from ab_early_press import gated_droq
    from controller import adapt_frozen_controller, make_controller
    from droq_core import Actor
    from schedule import Schedule

    gated_droq.gate()
    assert sha256(args.score.read_bytes()).hexdigest() == FROZEN_SCORE
    notes = tuple((n.midi, n.start, n.end) for n in Schedule(args.score).notes)
    args.output.mkdir(parents=True, exist_ok=False)
    melody_cfg = make_controller(*adapt_frozen_controller(args.snapshot, args.output))
    if args.mode == "train":
        train(notes, melody_cfg, args.checkpoint, args.output)
        return
    data = torch.load(args.checkpoint, map_location=DEVICE, weights_only=True)
    assert data["counts"]["transitions"] == BUDGET
    actor = Actor(*data["shape"]).to(DEVICE).eval()
    actor.load_state_dict(data["actor"])
    with torch.no_grad():
        torch.testing.assert_close(actor(data["probe_obs"], deterministic=True)[0],
                                   data["probe_action"], rtol=0, atol=0)

    def command(obs):
        return right_command(actor(obs["actor"], deterministic=True)[0], data["qmax"])

    trial = full_phrase_trials(notes)[0]
    run_trials([trial] * 4, args.seed, args.output, melody_cfg, action=command)


if __name__ == "__main__":
    sys.exit(main())
