"""Independent playing evaluation for the mjlab piano single-note policy.

Loads a frozen checkpoint, rolls out the DETERMINISTIC policy on fresh episodes in a
dedicated eval env, records the key trajectory at PHYSICS resolution (1 ms), and scores
playing ability with the SAME caliber as the CPU baseline (rm_mujoco/piano_direct_eval.py):

  - frame-averaged binary key-state F1 / precision / recall (frame_dt = control step),
    exactly evaluate_key_frames;
  - edge-based signed onset / release error vs the note window [onset, end], exactly
    evaluate_edges (tolerance 0.03 s, duration tolerance note_duration_tolerance);
  - false press (extra / other-key edges), collision (abnormal arm/link x key), pad force.

This is NOT training reward. Key activation uses the RoboPianist threshold
(keyboard.KeyEvents press_deg=0.5, release_deg=1.0): a key is 'on' within 0.5 deg of full
travel and 'off' once it rises 1.0 deg from full travel. The KP reward press threshold is
now ALIGNED to this same 0.5 deg activation (key_limit - rad(0.5)), removing the earlier
reward-vs-eval caliber gap that let a shallow rewarded press score as a miss here.

The eval rollout mirrors ManagerBasedRlEnv.step's decimation + forward + sense + obs
sequence exactly, but records every physics substep so edge timing is not quantized to
the 50 ms control step. A separate env keeps training obs continuity untouched.

Run in conda mjlab on Jetson:
  python -B scripts/eval_play.py --checkpoint logs/piano_formal_1024/model_5.pt --num-envs 16
"""
from __future__ import annotations

import os
os.environ.setdefault("MUJOCO_GL", "egl")
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "0")
import argparse
import json
import math
import re
import sys
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np
import torch
from tensordict import TensorDict

from mjlab.envs import ManagerBasedRlEnv
from mjlab.rl import MjlabOnPolicyRunner, RslRlVecEnvWrapper
from piano_env.piano_env_cfg import make_piano_env_cfg, piano_ppo_runner_cfg, TARGET_KEY, ONSET, END

TIME_EPSILON = 1e-9
TIMING_TOLERANCE_SEC = 0.03
PRESS_DEG = 0.5   # RoboPianist activation: within 0.5 deg of full travel -> 'on'
RELEASE_DEG = 1.0  # risen 1.0 deg from full travel -> 'off'


def note_duration_tolerance(duration: float, edge_tolerance: float, timestep: float) -> float:
  return min(edge_tolerance, max(2 * timestep, 0.25 * duration))


def build_eval_env(num_envs: int):
  cfg = make_piano_env_cfg(num_envs=num_envs)
  env = ManagerBasedRlEnv(cfg=cfg, device="cuda:0")
  return env, cfg


def key_table(env):
  """Global qpos address + press/release threshold for every piano key joint.

  Keys are named white_joint_<idx> / black_joint_<idx> (chromatic index 0..87, unique
  across white/black). The target is white_joint_<TARGET_KEY>. id = the index suffix.
  """
  mj = env.sim.mj_model
  import mujoco
  rows = []
  for jid in range(mj.njnt):
    name = mujoco.mj_id2name(mj, mujoco.mjtObj.mjOBJ_JOINT, jid)
    if not name:
      continue
    bare = name.split("/")[-1]
    m = re.fullmatch(r"(white|black)_joint_(\d+)", bare)
    if not m:
      continue
    idx = int(m.group(2))
    limit = float(mj.jnt_range[jid, 1])
    press = limit - math.radians(PRESS_DEG)
    release = limit - math.radians(RELEASE_DEG)
    rows.append((idx, int(mj.jnt_qposadr[jid]), press, release, limit))
  rows.sort()
  ids = [r[0] for r in rows]
  qadrs = torch.tensor([r[1] for r in rows], device=env.device, dtype=torch.long)
  press = np.array([r[2] for r in rows], dtype=np.float64)
  release = np.array([r[3] for r in rows], dtype=np.float64)
  limit = np.array([r[4] for r in rows], dtype=np.float64)
  target_pos = ids.index(TARGET_KEY)
  return {"ids": ids, "qadrs": qadrs, "press": press, "release": release,
          "limit": limit, "target_pos": target_pos, "target_id": TARGET_KEY}


def _pad_normal_force(env) -> torch.Tensor:
  sensor = env.scene.sensors.get("pad_contact")
  if sensor is None or sensor.data.force is None:
    return torch.zeros(env.num_envs, device=env.device)
  force = sensor.data.force
  normal = sensor.data.normal
  fn = (force * normal).sum(-1) if normal is not None else force[..., 2]
  return fn.sum(-1).clamp(min=0.0)


def _abnormal_found(env) -> torch.Tensor:
  # Abnormal arm/link x key contact (every collision geom EXCEPT the fingertip pad).
  sensor = env.scene.sensors.get("arm_key_contact")
  if sensor is None or sensor.data.found is None:
    return torch.zeros(env.num_envs, device=env.device)
  return sensor.data.found.sum(-1).float()


@torch.no_grad()
def rollout(env, cfg, policy, kt, clip_actions, n_ctrl: int):
  """Deterministic rollout recording per-substep key qpos + per-step force/collision."""
  B = env.num_envs
  dec = cfg.decimation
  T = n_ctrl * dec
  K = len(kt["ids"])
  qbuf = torch.zeros(T, B, K, device=env.device)
  fbuf = torch.zeros(n_ctrl, B, device=env.device)
  cbuf = torch.zeros(n_ctrl, B, device=env.device)
  times = (np.arange(T, dtype=np.float64) + 1) * float(env.physics_dt)

  obs_dict, _ = env.reset()
  obs = TensorDict(obs_dict, batch_size=[B])
  env._sim_step_counter = 0
  for ctrl in range(n_ctrl):
    action = policy(obs)
    if clip_actions is not None:
      action = action.clamp(-clip_actions, clip_actions)
    env.action_manager.process_action(action)
    for sub in range(dec):
      env._sim_step_counter += 1
      env.action_manager.apply_action()
      env.scene.write_data_to_sim()
      env.sim.step()
      env.scene.update(dt=env.physics_dt)
      qbuf[ctrl * dec + sub] = env.sim.data.qpos[:, kt["qadrs"]]
    # Mirror env.step post-decimation refresh so obs/sensors match training exactly.
    env.episode_length_buf += 1
    env.sim.forward()
    env.command_manager.compute(dt=env.step_dt)
    env.sim.sense()
    obs = TensorDict(env.observation_manager.compute(update_history=True), batch_size=[B])
    fbuf[ctrl] = _pad_normal_force(env)
    cbuf[ctrl] = _abnormal_found(env)
  return qbuf.cpu().numpy(), times, fbuf.cpu().numpy(), cbuf.cpu().numpy()


def edges_for_env(q: np.ndarray, times: np.ndarray, kt) -> list:
  """KeyEvents hysteresis edges (time, 'on'/'off', id) for one env. q: [T, K]."""
  edges = []
  press, release, ids = kt["press"], kt["release"], kt["ids"]
  for k in range(q.shape[1]):
    col = q[:, k]
    if col.max() < press[k]:
      continue  # never activated -> no edges (fast path for the 87 idle keys)
    active = False
    on_t = None
    for i in range(col.shape[0]):
      a = col[i]
      if not active and a >= press[k]:
        active = True
        on_t = times[i]
        edges.append((times[i], "on", ids[k]))
      elif active and a <= release[k]:
        active = False
        edges.append((times[i], "off", ids[k]))
    if active:
      edges.append((float("nan"), "unreleased", ids[k]))
  edges.sort(key=lambda e: (e[0] if math.isfinite(e[0]) else 1e9))
  return edges


def frame_f1(edges, target_id, onset, end, duration, frame_dt, observed_until=None):
  """Replicate piano_direct_eval.evaluate_key_frames (frame-averaged binary key F1)."""
  if observed_until is None:
    observed_until = duration
  targets = sorted([(onset, target_id, 1), (end, target_id, -1)])
  observed = sorted([(t, n, e) for t, e, n in edges
                     if math.isfinite(t) and e in ("on", "off")], key=lambda r: r[0])
  target_counts = defaultdict(int)
  active = set()
  ti = oi = active_frames = 0
  precision_sum = recall_sum = f1_sum = active_f1_sum = 0.0
  frames = max(1, math.ceil((duration - TIME_EPSILON) / frame_dt))
  for frame in range(1, frames + 1):
    time = min(duration, frame * frame_dt)
    while ti < len(targets) and targets[ti][0] <= time + TIME_EPSILON:
      _, note, delta = targets[ti]
      target_counts[note] += delta
      if not target_counts[note]:
        del target_counts[note]
      ti += 1
    while oi < len(observed) and observed[oi][0] <= time + TIME_EPSILON:
      _, note, edge = observed[oi]
      if edge == "on":
        active.add(note)
      else:
        active.discard(note)
      oi += 1
    played = active if time <= observed_until + TIME_EPSILON else set()
    tp = len(played.intersection(target_counts))
    expected = len(target_counts)
    predicted = len(played)
    precision_sum += tp / predicted if predicted else 1.0
    recall_sum += tp / expected if expected else 1.0
    f1 = 2.0 * tp / (expected + predicted) if expected + predicted else 1.0
    f1_sum += f1
    if expected:
      active_frames += 1
      active_f1_sum += f1
  return {"precision": precision_sum / frames, "recall": recall_sum / frames,
          "f1": f1_sum / frames,
          "target_active_f1": active_f1_sum / active_frames if active_frames else None,
          "frames": frames}


def edge_errors(edges, target_id, onset, end, timestep, tolerance_sec=TIMING_TOLERANCE_SEC):
  """Replicate piano_direct_eval.evaluate_edges for the single target note."""
  expected = {target_id: [(onset, end)]}
  active = {}
  actual = defaultdict(list)
  extra = []
  for time, edge, note in edges:
    if not math.isfinite(time):
      extra.append({"note": note, "kind": "unreleased key"})
    elif edge == "on" and note not in active:
      active[note] = time
    elif edge == "off" and note in active and time > active[note]:
      actual[note].append((active.pop(note), time))
    elif edge in ("on", "off"):
      extra.append({"note": note, "kind": "invalid edge", "time": time})
  for note, time in active.items():
    extra.append({"note": note, "kind": "unreleased key", "observed_on": time})

  matched = []
  missing = []
  targets = expected[target_id]
  intervals = actual.get(target_id, [])
  if len(targets) == len(intervals):
    pairs = list(zip(range(len(targets)), range(len(intervals))))
  else:
    candidates = sorted((abs(on - oo), i, j)
                        for i, (on, _) in enumerate(targets)
                        for j, (oo, _) in enumerate(intervals))
    pairs = []
    ut, ui = set(), set()
    for _, i, j in candidates:
      if i not in ut and j not in ui:
        pairs.append((i, j)); ut.add(i); ui.add(j)
  for i, j in pairs:
    on, off = targets[i]
    oo, of = intervals[j]
    onset_error = oo - on
    release_error = of - off
    duration_error = release_error - onset_error
    dtol = note_duration_tolerance(off - on, tolerance_sec, timestep)
    matched.append({"onset_error": onset_error, "release_error": release_error,
                    "duration_error": duration_error, "observed_on": oo, "observed_off": of,
                    "timing_passed": (abs(onset_error) <= tolerance_sec + TIME_EPSILON
                                      and abs(release_error) <= tolerance_sec + TIME_EPSILON
                                      and abs(duration_error) <= dtol + TIME_EPSILON)})
  for i in set(range(len(targets))) - {i for i, _ in pairs}:
    missing.append({"note": target_id, "expected_on": targets[i][0]})
  for j in set(range(len(intervals))) - {j for _, j in pairs}:
    extra.append({"note": target_id, "kind": "extra press", "observed_on": intervals[j][0]})

  timed = sum(r["timing_passed"] for r in matched)
  false_press = len(extra) + len(missing)  # extra/other-key/unreleased + missed target
  success = bool(timed == len(targets) and not extra and not missing)
  m = matched[0] if matched else {}
  return {"success": success, "timing_passed": bool(m.get("timing_passed", False)),
          "observed_on": m.get("observed_on"), "observed_off": m.get("observed_off"),
          "onset_error": m.get("onset_error"), "release_error": m.get("release_error"),
          "duration_error": m.get("duration_error"),
          "n_extra": len(extra), "n_missing": len(missing), "false_press": false_press,
          "extra": extra}


def evaluate_policy(policy, env, cfg, kt, clip_actions, n_ctrl=20,
                    onset=ONSET, end=END, duration=1.0) -> dict:
  """Roll out deterministic policy and aggregate CPU-caliber playing metrics over envs."""
  q, times, force, coll = rollout(env, cfg, policy, kt, clip_actions, n_ctrl)
  B = env.num_envs
  frame_dt = float(env.step_dt)
  timestep = float(env.physics_dt)
  per = []
  target_pos = kt["target_pos"]
  for b in range(B):
    edges = edges_for_env(q[:, b, :], times, kt)
    ff = frame_f1(edges, kt["target_id"], onset, end, duration, frame_dt)
    ee = edge_errors(edges, kt["target_id"], onset, end, timestep)
    qmax = float(q[:, b, target_pos].max())
    fmax = float(force[:, b].max())
    # mean pad force over the note window (control steps whose end-time falls in window)
    win = [c for c in range(n_ctrl) if onset <= (c + 1) * frame_dt < end + frame_dt]
    fwin = float(force[win, b].mean()) if win else 0.0
    coll_any = bool((coll[:, b] > 0).any())
    coll_steps = int((coll[:, b] > 0).sum())
    per.append({**ff, **ee, "key_depth_max": qmax, "force_max": fmax,
                "force_window_mean": fwin, "collision": coll_any, "collision_steps": coll_steps})

  def mean(key):
    vals = [p[key] for p in per if p.get(key) is not None]
    return float(np.mean(vals)) if vals else None

  def mae(key):
    vals = [abs(p[key]) for p in per if p.get(key) is not None]
    return float(np.mean(vals)) if vals else None

  onset_vals = [p["onset_error"] for p in per if p["onset_error"] is not None]
  release_vals = [p["release_error"] for p in per if p["release_error"] is not None]
  metrics = {
    "num_envs": B,
    "f1": mean("f1"), "precision": mean("precision"), "recall": mean("recall"),
    "target_active_f1": mean("target_active_f1"),
    "onset_error_mean": float(np.mean(onset_vals)) if onset_vals else None,
    "onset_mae": mae("onset_error"),
    "release_error_mean": float(np.mean(release_vals)) if release_vals else None,
    "release_mae": mae("release_error"),
    "duration_mae": mae("duration_error"),
    "timing_pass_rate": mean("timing_passed"),
    "success_rate": mean("success"),
    "false_press_mean": mean("false_press"),
    "collision_rate": float(np.mean([p["collision"] for p in per])),
    "collision_steps_mean": mean("collision_steps"),
    "force_max_mean": mean("force_max"),
    "force_window_mean": mean("force_window_mean"),
    "key_depth_max_mean": mean("key_depth_max"),
    "key_activation_threshold": float(kt["press"][target_pos]),
    "key_full_travel": float(kt["limit"][target_pos]),
    "note_window": [onset, end],
  }
  return metrics


def load_policy(checkpoint: str, env, device="cuda:0"):
  agent = piano_ppo_runner_cfg()
  wrapped = RslRlVecEnvWrapper(env, clip_actions=agent.clip_actions)
  runner = MjlabOnPolicyRunner(wrapped, asdict(agent), "/tmp/piano_eval_runner", device)
  runner.load(checkpoint, map_location=device)
  policy = runner.get_inference_policy(device=device)
  return policy, agent.clip_actions, runner


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--checkpoint", type=str, required=True)
  ap.add_argument("--num-envs", type=int, default=16)
  ap.add_argument("--out", type=str, default=None)
  args = ap.parse_args()

  env, cfg = build_eval_env(args.num_envs)
  kt = key_table(env)
  policy, clip, _ = load_policy(args.checkpoint, env)
  metrics = evaluate_policy(policy, env, cfg, kt, clip)
  metrics["checkpoint"] = args.checkpoint
  print("EVAL_RESULT", json.dumps(metrics, default=str))
  if args.out:
    Path(args.out).write_text(json.dumps(metrics, indent=2, default=str))
  env.close()


if __name__ == "__main__":
  main()