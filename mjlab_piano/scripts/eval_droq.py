"""Score raw key edges and safety through the actual mjlab env.step path."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from eval_play import END, ONSET, _pad_normal_force, edges_for_env
from eval_play import edge_errors, frame_f1, key_table, make_piano_env_cfg
from mjlab.envs import ManagerBasedRlEnv
from mjlab.managers.metrics_manager import MetricsTermCfg
import numpy as np
import torch


def note_metrics(edges, target_id, dt):
  result = edge_errors(edges, target_id, ONSET, END, dt)
  # The inherited matcher only matches complete intervals for target_id. Count
  # completed wrong-key notes explicitly (unreleased keys are already counted).
  wrong = [{"note": note, "kind": "wrong key", "observed_off": t}
           for t, edge, note in edges if note != target_id and edge == "off"]
  result["extra"].extend(wrong)
  result["n_extra"] += len(wrong)
  result["false_press"] += len(wrong)
  result["success"] = result["success"] and not wrong
  return result


class Evaluation:
  def __init__(self, num_envs):
    cfg = make_piano_env_cfg(num_envs)
    cfg.auto_reset = False
    self.limit = cfg.rewards["joint_limit"]
    # A function is not deep-copied along with the manager configuration.
    def capture(env):
      return self._capture(env)
    cfg.metrics["droq_trace"] = MetricsTermCfg(func=capture, per_substep=True)
    self.env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
    self.keys = key_table(self.env)
    self.duration = cfg.episode_length_s
    self.zero = torch.zeros(num_envs, device=self.env.device)
    self.n_ctrl = round(self.duration / self.env.step_dt)
    self.q = torch.empty(self.n_ctrl * cfg.decimation, num_envs, len(self.keys["ids"]),
                         device=self.env.device)
    self.contact = self.env.scene.sensors["arm_key_contact"]
    self.primaries = self.contact.primary_names
    # Pad force, monitored limits, and per-primary contact flags.
    self.safety = self.q.new_empty((len(self.q), num_envs, 2 + len(self.primaries)))
    self.i = 0

  def _capture(self, env):
    self.q[self.i] = env.sim.data.qpos[:, self.keys["qadrs"]]
    self.safety[self.i, :, 0] = _pad_normal_force(env)
    self.safety[self.i, :, 1] = self.limit.func(env, **self.limit.params)
    self.safety[self.i, :, 2:] = self.contact.data.found
    self.i += 1
    return self.zero

  @torch.no_grad()
  def run(self, action_fn, seed, *, include_episodes=False):
    self.i = 0
    obs, _ = self.env.reset(seed=seed)
    for i in range(self.n_ctrl):
      obs, _, term, timeout, _ = self.env.step(action_fn(obs["actor"], i))
      unexpected = ~timeout if i == self.n_ctrl - 1 else timeout
      if bool((term | unexpected).any()):
        raise RuntimeError(f"Unexpected episode boundary at policy step {i}")
    if self.i != len(self.q) or not bool(torch.isfinite(self.q).all() & torch.isfinite(self.safety).all()):
      raise RuntimeError("Incomplete or non-finite physics trace")
    q, safety = self.q.cpu().numpy(), self.safety.cpu().numpy()
    dt = self.env.physics_dt
    times = (np.arange(len(q), dtype=np.float64) + 1) * dt
    force_window = (times >= ONSET) & (times < END)
    rows = []
    for b in range(self.env.num_envs):
      edges = edges_for_env(q[:, b], times, self.keys)
      frames = frame_f1(edges, self.keys["target_id"], ONSET, END, self.duration, self.env.step_dt)
      notes = note_metrics(edges, self.keys["target_id"], dt)
      force = safety[force_window, b, 0]
      contact = safety[:, b, 2:] > 0
      coll = int(np.count_nonzero(contact.any(axis=-1)))
      limits = int(np.count_nonzero(safety[:, b, 1]))
      rows.append({**frames, **notes, "collision_frames": coll, "limit_frames": limits,
                   "contact_by_geom": {name: int(count) for name, count in
                                       zip(self.primaries, contact.sum(axis=0)) if count},
                   "force_window_mean": float(force.mean()), "force_window_std": float(force.std()),
                   "force_peak": float(safety[:, b, 0].max()),
                   "target_qmax": float(q[:, b, self.keys["target_pos"]].max()),
                   "physical_pass": bool(notes["success"] and not coll and not limits)})
    summary = {"seed": seed, "num_envs": len(rows)}
    for name in ("f1", "target_active_f1", "physical_pass", "n_extra", "n_missing", "target_qmax",
                 "collision_frames", "limit_frames", "force_peak", "force_window_mean", "force_window_std"):
      summary[name] = float(np.mean([row[name] for row in rows]))
    for name in ("onset_error", "release_error", "duration_error"):
      values = [abs(row[name]) for row in rows if row[name] is not None]
      summary[name + "_mae"] = float(np.mean(values)) if values else None
    if include_episodes:
      summary["episodes"] = rows
    return summary

  def close(self):
    self.env.close()


def probe(shaped=False, diagnostic=False):
  # Indices delimit blocks of held 20 Hz commands, not MIDI edges.
  if diagnostic:
    candidates = [(7, 13, 10, 0.04, 0.05), (9, 13, 13, 0.058, 0.058), (0, 0, 0, 0., 0.)]
  elif shaped:
    candidates = [(start, stop, change, press, hold) for start in (6, 7)
                  for stop in (12, 13, 14) for change in (start + 2, start + 3)
                  for press in (0.04, 0.06) for hold in (0.018, 0.021, 0.032, 0.05)]
  else:
    candidates = [(start, stop, stop, qdes, qdes) for start in (8, 9, 10)
                  for stop in (13, 14, 15) for qdes in (0.04, 0.046, 0.052, 0.058, 0.064)]
  evaluation = Evaluation(len(candidates))
  try:
    start, stop, change, press, hold = torch.tensor(candidates, device=evaluation.env.device).unsqueeze(-1).unbind(1)
    def actions(_obs, i):
      return torch.where((start <= i) & (i < stop), torch.where(i < change, press, hold), 0)
    report = evaluation.run(actions, 101, include_episodes=True)
    rows = [dict(row, schedule=list(schedule)) for row, schedule in zip(report.pop("episodes"), candidates)]
    report["candidates"] = rows
    report["passing"] = [row for row in rows if row["physical_pass"]]
    return report
  finally:
    evaluation.close()


def main():
  p = argparse.ArgumentParser(description=__doc__)
  group = p.add_mutually_exclusive_group(required=True)
  group.add_argument("--probe", action="store_true")
  group.add_argument("--probe-shaped", action="store_true")
  group.add_argument("--diagnose-probe", action="store_true")
  group.add_argument("--checkpoint", type=Path)
  p.add_argument("--num-envs", type=int, default=4)
  p.add_argument("--seed", type=int, default=202)
  p.add_argument("--json", type=Path, required=True)
  args = p.parse_args()
  if args.probe or args.probe_shaped or args.diagnose_probe:
    report = probe(args.probe_shaped, args.diagnose_probe)
  else:
    from droq_core import Actor, to_qdes
    data = torch.load(args.checkpoint, map_location="cuda:0", weights_only=True)
    actor = Actor(*data["shape"]).to("cuda:0").eval()
    actor.load_state_dict(data["learner"]["actor"])
    with torch.no_grad():
      prediction = actor(data["probe_obs"], deterministic=True)[0]
      torch.testing.assert_close(prediction, data["probe_action"], rtol=0, atol=0)
    evaluation = Evaluation(args.num_envs)
    try:
      qmax = data["qmax"]
      report = evaluation.run(lambda obs, _i: to_qdes(actor(obs, deterministic=True)[0], qmax),
                              args.seed, include_episodes=True)
      report.update(checkpoint=str(args.checkpoint), reload_equal=True, **data["counts"])
    finally:
      evaluation.close()
  with args.json.open("x", encoding="utf-8") as stream:
    json.dump(report, stream, indent=2, allow_nan=False)
  print("DROQ_EVAL", json.dumps({k: v for k, v in report.items() if k not in ("episodes", "candidates", "passing")}),
        "passing", len(report.get("passing", [])), flush=True)


if __name__ == "__main__":
  main()
