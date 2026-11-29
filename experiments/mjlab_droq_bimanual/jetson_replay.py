"""Four real mjlab action slots with a locked, uncalibrated left hand."""

from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import sys
from unittest.mock import patch

import numpy as np
import torch
from mjlab.managers.action_manager import ActionTerm, ActionTermCfg

from rm_piano_player.midi_file import export_midi
from run import write_json
from schedule import SLOT_NAMES


CHECKPOINT_SHA256 = "d4cb42287f9578211c915bbf3ef5d5194ffa995699aeb41671032bbdb5a1d791"
SEEDS = (101, 202)


@dataclass(kw_only=True)
class LockedLeftCfg(ActionTermCfg):
    def build(self, env):
        return LockedLeft(self, env)


class LockedLeft(ActionTerm):
    def __init__(self, cfg, env):
        super().__init__(cfg, env)
        self._raw_action = torch.zeros((self.num_envs, self.action_dim), device=self.device)

    @property
    def action_dim(self):
        return 3

    @property
    def raw_action(self):
        return self._raw_action

    def process_actions(self, actions):
        if bool(torch.any(actions != 0)):
            raise ValueError("Left press slots are locked until physically calibrated")
        self._raw_action.copy_(actions)

    def reset(self, env_ids=None):
        self._raw_action[slice(None) if env_ids is None else env_ids] = 0

    def apply_actions(self):
        # Frozen right controller retains the left joints at the prepared pose.
        pass


def trace_type(strict, eval_droq):
    class FourSlotTrace(strict.ScoreTrace):
        def __init__(self, n, *, output):
            self.output = output
            self.recorded = {}
            original_cfg = eval_droq.make_piano_env_cfg

            def build(num_envs):
                cfg = original_cfg(num_envs)
                if tuple(cfg.actions) != ("press",):
                    raise ValueError("Expected frozen right-only action configuration")
                cfg.actions["left_locked"] = LockedLeftCfg(entity_name=cfg.actions["press"].entity_name)
                # The saved actor's 21 features include only its one right action.
                original_action_obs = cfg.observations["actor"].terms["last_action"].func

                def right_action_obs(env, **params):
                    return original_action_obs(env, **params)[:, :1]

                for name in ("actor", "critic"):
                    terms = cfg.observations[name].terms
                    terms["last_action"] = replace(terms["last_action"], func=right_action_obs)
                return cfg

            with patch.object(eval_droq, "make_piano_env_cfg", build):
                super().__init__(n)
            if self.env.action_manager.action_term_dim != [1, 3] or self.env.physics_dt != 0.001:
                self.close()
                raise RuntimeError("Incorrect four-slot action manager or physics period")

        def run(self, action_fn, seed, *, include_episodes=False):
            def four_slot_action(obs, step):
                right = action_fn(obs, step)
                if right.shape != (self.env.num_envs, 1) or obs.shape[1] != 21:
                    raise RuntimeError("Frozen right action or observation shape changed")
                return torch.cat((right, right.new_zeros((right.shape[0], 3))), dim=1)

            result = super().run(four_slot_action, seed, include_episodes=include_episodes)
            q = self.q.cpu().numpy()
            times = (np.arange(len(q), dtype=np.float64) + 1) * self.env.physics_dt
            self.recorded[seed] = [eval_droq.edges_for_env(q[:, i], times, self.keys)
                                   for i in range(self.env.num_envs)]
            for i, edges in enumerate(self.recorded[seed]):
                export_edges(self.output / f"seed_{seed}" / f"env_{i}", edges)
            return result

    return FourSlotTrace


def export_edges(output, edges):
    output.mkdir(parents=True, exist_ok=False)
    rows = [
        dict(time_s=float(time) if np.isfinite(time) else None,
             edge=edge, physical_key=int(key), midi=int(key) + 21)
        for time, edge, key in edges
    ]
    write_json(output / "key_edges.json", rows)
    with (output / "midi_events.jsonl").open("x", encoding="utf-8") as stream:
        for row in rows:
            if row["edge"] in ("on", "off"):
                event = dict(event="midi", type=row["edge"], note=row["midi"], channel=0,
                             velocity=85 if row["edge"] == "on" else 0,
                             monotonic_ns=round(row["time_s"] * 1_000_000_000))
                stream.write(json.dumps(event) + "\n")
    export_midi(output / "midi_events.jsonl", output / "played_keys.mid")


def test_locked_slots(trace):
    env = trace.env
    env.reset(seed=SEEDS[0])
    start = env._sim_step_counter
    for slot in range(1, len(SLOT_NAMES)):
        command = torch.zeros((env.num_envs, len(SLOT_NAMES)), device=env.device)
        command[:, slot] = 0.01
        try:
            env.step(command)
        except ValueError as error:
            if str(error) != "Left press slots are locked until physically calibrated":
                raise
        else:
            raise RuntimeError(f"Uncalibrated slot {slot} accepted a nonzero command")
        if env._sim_step_counter != start:
            raise RuntimeError("Rejected action advanced physics")
    print("BIMANUAL_LOCKED_LEFT 3/3 rejected before physics", flush=True)


def replay(snapshot, checkpoint, output):
    followup = snapshot / "followup_16env"
    sys.path[:0] = [str(path) for path in (followup, snapshot / "scripts", snapshot)]
    import eval_strict_checkpoint as strict
    import eval_droq

    if sha256(checkpoint.read_bytes()).hexdigest() != CHECKPOINT_SHA256:
        raise ValueError("Unexpected frozen T-0074 checkpoint hash")
    trace_class = trace_type(strict, eval_droq)
    score_report = output / "right_report.json"
    with patch.object(strict, "ScoreTrace", partial(trace_class, output=output / "right")), \
         patch.object(sys, "argv", ["eval_strict_checkpoint", str(checkpoint), str(score_report)]):
        strict.main()
    report = json.loads(score_report.read_text(encoding="utf-8"))
    rows = [episode for score in report["scores"] for episode in score["episodes"]]
    right_passes = sum(row["strict_score_gate"] for row in rows)
    right_ok = report["reload_equal"] and len(rows) == right_passes == 8

    zero_runs = []
    trace = trace_class(4, output=output / "zero")
    try:
        test_locked_slots(trace)
        for seed in SEEDS:
            scored = trace.run(lambda obs, _: obs.new_zeros((len(obs), 1)), seed, include_episodes=True)
            for i, row in enumerate(scored["episodes"]):
                collisions = int(np.count_nonzero(trace.post[:, i, 1].cpu().numpy()))
                edges = trace.recorded[seed][i]
                passed = not edges and not collisions and not row["collision_frames"] and not row["limit_frames"]
                zero_runs.append(dict(seed=seed, env=i, edge_count=len(edges),
                                      collision_frames=row["collision_frames"],
                                      strict_collision_frames=collisions,
                                      limit_frames=row["limit_frames"], passed=passed))
            print(f"BIMANUAL_ZERO {seed} {sum(r['passed'] for r in zero_runs if r['seed'] == seed)}/4",
                  flush=True)
    finally:
        trace.close()

    zero_ok = len(zero_runs) == 8 and all(row["passed"] for row in zero_runs)
    write_json(output / "zero_report.json", dict(passed=zero_ok, runs=zero_runs))
    write_json(output / "report.json",
               dict(passed=right_ok and zero_ok, press_slots=SLOT_NAMES, action_shape=[4, 4],
                    step_dt=0.05, physics_dt=0.001, right_passes=right_passes, right_runs=len(rows),
                    zero_passes=sum(row["passed"] for row in zero_runs), zero_runs=len(zero_runs),
                    left_rejected_slots=list(SLOT_NAMES[1:]), left_calibrated=False))
    return 0 if right_ok and zero_ok else 1
