"""Reward comparison test: correct performance must earn the highest return.

Builds a mock env (CPU torch, no GPU/mjlab) with parameters taken from the real
stage.xml, synthesizes key/fingertip trajectories for canonical behaviors, and
sums the actual reward terms (KP + FG + FA) over one episode. Verifies signs,
magnitudes and ranking: correct press > {never, hold, early, late, false,
over-travel, collision}. Run with the mjlab conda python (needs torch + mujoco).

This isolates reward LOGIC; a separate GPU smoke confirms env integration.
"""
from __future__ import annotations

import importlib.util
import math
from pathlib import Path

import mujoco
import torch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
XML = "/home/dianjinglab/mjlab_piano_assets/stage.xml"

# Load rewards.py directly (torch only; avoids the package __init__ mjlab import).
_spec = importlib.util.spec_from_file_location("piano_rewards", ROOT / "piano_env" / "rewards.py")
rew = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rew)

ONSET, END, ACT_DEG, FG_SCALE = 0.5, 0.755, 0.5, 0.05
STEP_DT, N_STEPS = 0.05, 20  # 1.0 s episode at 20 Hz
WEIGHTS = {"key_press": 2.0, "fingering": 0.5, "collision": -1.0, "joint_limit": -1.0}


def build_params():
  m = mujoco.MjModel.from_xml_path(XML)

  def jid(name):
    return mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, name)

  info = {}
  for note in range(21, 109):
    for kind in ("white", "black"):
      j = jid(f"piano/{kind}_joint_{note}")
      if j >= 0:
        info[note] = (int(m.jnt_qposadr[j]), float(m.jnt_range[j][1]), kind)
        break
  notes = sorted(info)
  key_qadrs = tuple(info[n][0] for n in notes)
  key_limits = tuple(info[n][1] for n in notes)
  key_thresholds = tuple(lim - math.radians(ACT_DEG) for lim in key_limits)
  tidx = notes.index(60)
  kg = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_GEOM, f"piano/{info[60][2]}_key_geom_60")
  sx, _sy, sz = m.geom_size[kg]
  site = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_SITE, "right_rm75_l20/right_index_tip")
  arm_qadrs, arm_lo, arm_hi = [], [], []
  for i in range(1, 8):
    j = jid(f"right_joint{i}")
    if j < 0:
      j = jid(f"right_rm75_l20/right_joint{i}")
    arm_qadrs.append(int(m.jnt_qposadr[j]))
    lo, hi = m.jnt_range[j]
    arm_lo.append(float(lo))
    arm_hi.append(float(hi))
  return {
    "nq": int(m.nq), "nsite": int(m.nsite), "ngeom": int(m.ngeom),
    "key_qadr": key_qadrs[tidx], "key_limit": key_limits[tidx], "press_threshold": key_thresholds[tidx],
    "key_qadrs": key_qadrs, "key_thresholds": key_thresholds, "target_idx": tidx,
    "site_id": int(site), "key_geom_id": int(kg), "key_offset": (0.35 * float(sx), 0.0, 0.5 * float(sz)),
    "arm_qadrs": tuple(arm_qadrs), "arm_lower": tuple(arm_lo), "arm_upper": tuple(arm_hi),
    "neighbor_qadr": key_qadrs[tidx + 1], "neighbor_thr": key_thresholds[tidx + 1],
  }


class Data:
  def __init__(self, p):
    self.qpos = torch.zeros(1, p["nq"])
    self.site_xpos = torch.zeros(1, p["nsite"], 3)
    self.geom_xpos = torch.zeros(1, p["ngeom"], 3)


class SensorData:
  def __init__(self):
    self.found = torch.zeros(1, 1)


class Sensor:
  def __init__(self):
    self.data = SensorData()


class Scene:
  def __init__(self):
    self.sensors = {"arm_key_contact": Sensor()}


class Env:
  def __init__(self, p):
    self.step_dt = STEP_DT
    self.num_envs = 1
    self.device = torch.device("cpu")
    self.episode_length_buf = torch.zeros(1, dtype=torch.long)
    self.sim = type("Sim", (), {"data": Data(p)})()
    self.scene = Scene()


def kp_params(p, curriculum="timed"):
  return {"key_qadr": p["key_qadr"], "press_threshold": p["press_threshold"], "onset": ONSET, "end": END,
          "key_qadrs": p["key_qadrs"], "key_thresholds": p["key_thresholds"], "target_idx": p["target_idx"],
          "w_miss": 2.0, "w_out": 0.5, "curriculum": curriculum, "w_press": 1.0}


def fg_params(p):
  return {"site_ids": (p["site_id"],), "key_geom_ids": (p["key_geom_id"],),
          "key_offsets": (p["key_offset"],), "scale": FG_SCALE}


def jl_params(p):
  return {"key_qadr": p["key_qadr"], "key_limit": p["key_limit"], "key_tol": 0.015, "arm_tol": 0.0035,
          "arm_qadrs": p["arm_qadrs"], "arm_lower": p["arm_lower"], "arm_upper": p["arm_upper"]}


def run_behavior(name, p, key_traj, *, finger_gap=0.0, false_key=False, abnormal_contact=False, curriculum="timed"):
  """key_traj: list of target-key qpos per step (length N_STEPS)."""
  env = Env(p)
  base = torch.tensor([0.5, 0.0, 0.8])
  offset = torch.tensor(p["key_offset"])
  target_pt = base + offset
  totals = {k: 0.0 for k in WEIGHTS}
  for k in range(1, N_STEPS + 1):
    env.episode_length_buf[0] = k
    env.sim.data.qpos.zero_()
    env.sim.data.qpos[0, p["key_qadr"]] = key_traj[k - 1]
    if false_key:
      env.sim.data.qpos[0, p["neighbor_qadr"]] = p["neighbor_thr"] + 0.01
    env.sim.data.geom_xpos[0, p["key_geom_id"]] = base
    env.sim.data.site_xpos[0, p["site_id"]] = target_pt + torch.tensor([0.0, 0.0, finger_gap])
    env.scene.sensors["arm_key_contact"].data.found[0, 0] = 1.0 if (abnormal_contact and key_traj[k - 1] > p["press_threshold"]) else 0.0
    totals["key_press"] += WEIGHTS["key_press"] * float(rew.key_press_reward(env, **kp_params(p, curriculum))[0])
    totals["fingering"] += WEIGHTS["fingering"] * float(rew.fingering_guidance_reward(env, **fg_params(p))[0])
    totals["collision"] += WEIGHTS["collision"] * float(rew.collision_penalty(env, sensor_name="arm_key_contact")[0])
    totals["joint_limit"] += WEIGHTS["joint_limit"] * float(rew.joint_limit_penalty(env, **jl_params(p))[0])
  total = sum(totals.values())
  return total, totals


def check_press_skill(p):
  """Curriculum stage 1 (press_skill): the clean press-HOLD skill must rank highest.

  Stage 1 rewards a sustained target-key press (DroQ-proven sustain credit) with no
  timing window penalty, so pressing is discoverable from idle. The optimum is therefore
  press-and-hold (release + timing are taught in stage 2 'timed'). Verifies: hold > correct
  > idle, idle KP is neutral (0) while press KP is positive (discoverable), a clean press
  incurs NO safety penalty, and gross over-travel / abnormal collision / false press are
  still penalized (the skill must be CLEAN, not aggressive).
  """
  lim = p["key_limit"]
  full = lim + 0.006
  over = lim + 0.020

  def traj(press_steps, depth=full):
    return [depth if k in press_steps else 0.0 for k in range(1, N_STEPS + 1)]

  correct_steps = set(range(11, 16))
  cs = "press_skill"
  behaviors = {
    "hold": run_behavior("hold", p, traj(set(range(1, N_STEPS + 1))), curriculum=cs),
    "correct": run_behavior("correct", p, traj(correct_steps), curriculum=cs),
    "never_hover": run_behavior("never_hover", p, traj(set()), finger_gap=0.0, curriculum=cs),
    "never_away": run_behavior("never_away", p, traj(set()), finger_gap=0.2, curriculum=cs),
    "false_press": run_behavior("false_press", p, traj(correct_steps), false_key=True, curriculum=cs),
    "overtravel": run_behavior("overtravel", p, traj(correct_steps, depth=over), curriculum=cs),
    "collision": run_behavior("collision", p, traj(correct_steps), abnormal_contact=True, curriculum=cs),
  }
  print(f"\n[stage 1 press_skill] {'behavior':14s} {'TOTAL':>8s} | {'KP':>8s} {'FG':>8s} {'COLL':>8s} {'JLIMIT':>8s}")
  for name, (total, parts) in behaviors.items():
    print(f"{name:14s} {total:8.3f} | {parts['key_press']:8.3f} {parts['fingering']:8.3f} "
          f"{parts['collision']:8.3f} {parts['joint_limit']:8.3f}")
  best = max(behaviors, key=lambda n: behaviors[n][0])
  assert best == "hold", f"stage 1 press-hold must rank highest, got {best}"
  assert behaviors["hold"][0] > behaviors["correct"][0] > behaviors["never_hover"][0] > behaviors["never_away"][0], \
    "stage 1 ranking must be hold > correct > idle-hover > idle-away"
  assert behaviors["hold"][1]["key_press"] > 0.0, "sustained press must earn positive KP (discoverable)"
  assert behaviors["never_hover"][1]["key_press"] == 0.0, "idle KP must be neutral (0) in stage 1"
  assert behaviors["hold"][1]["joint_limit"] == 0.0 and behaviors["correct"][1]["joint_limit"] == 0.0, \
    "clean press must not incur joint-limit penalty"
  assert behaviors["overtravel"][1]["joint_limit"] < 0.0, "gross over-travel must be penalized"
  assert behaviors["collision"][1]["collision"] < 0.0, "abnormal collision must be penalized"
  assert behaviors["false_press"][1]["key_press"] < behaviors["correct"][1]["key_press"], \
    "false press must reduce KP vs clean target press"
  print("PASS stage 1: press-hold highest; press KP>0 / idle KP=0 (discoverable); clean press no safety penalty;")
  print("      over-travel / collision / false-press penalized (skill must be clean). Release+timing deferred to stage 2.")


def main():
  p = build_params()
  lim = p["key_limit"]
  # Real physics: a normal full press bottoms the key out slightly PAST the nominal
  # limit (mjwarp soft joint-limit solimp, q ~ limit+0.004..0.009). This must NOT be
  # penalized (key_tol=0.015). Gross hammering beyond key_tol IS penalized.
  full = lim + 0.006  # normal press bottom-out, within key_tol -> joint_limit 0
  over = lim + 0.020  # gross over-travel (> limit + key_tol 0.015) -> penalized

  def traj(press_steps, depth=full):
    return [depth if k in press_steps else 0.0 for k in range(1, N_STEPS + 1)]

  # window [0.5,0.755] -> target>0 on steps 11..16 (step16 partial). Correct press
  # holds full depth on steps 11..15 and releases before step 16 ends.
  correct_steps = set(range(11, 16))
  behaviors = {
    "correct": run_behavior("correct", p, traj(correct_steps)),
    "never_hover": run_behavior("never_hover", p, traj(set()), finger_gap=0.0),
    "never_away": run_behavior("never_away", p, traj(set()), finger_gap=0.2),
    "hold": run_behavior("hold", p, traj(set(range(1, N_STEPS + 1)))),
    "early": run_behavior("early", p, traj(set(range(8, 16)))),
    "late": run_behavior("late", p, traj(set(range(11, 19)))),
    "false_press": run_behavior("false_press", p, traj(correct_steps), false_key=True),
    "overtravel": run_behavior("overtravel", p, traj(correct_steps, depth=over)),
    "collision": run_behavior("collision", p, traj(correct_steps), abnormal_contact=True),
  }
  print(f"key60 limit={lim:.6f} press_thr={p['press_threshold']:.6f} neighbor_thr={p['neighbor_thr']:.6f}")
  print(f"{'behavior':14s} {'TOTAL':>8s} | {'KP':>8s} {'FG':>8s} {'COLL':>8s} {'JLIMIT':>8s}")
  for name, (total, parts) in behaviors.items():
    print(f"{name:14s} {total:8.3f} | {parts['key_press']:8.3f} {parts['fingering']:8.3f} "
          f"{parts['collision']:8.3f} {parts['joint_limit']:8.3f}")
  best = max(behaviors, key=lambda n: behaviors[n][0])
  correct_total = behaviors["correct"][0]
  print(f"\nbest={best} correct={correct_total:.3f}")
  assert best == "correct", f"correct press must rank highest, got {best}"
  for name, (total, _) in behaviors.items():
    if name != "correct":
      assert correct_total > total, f"correct ({correct_total:.3f}) must beat {name} ({total:.3f})"
  # idle-collapse guard: never pressing must be negative (worse than doing nothing useful)
  assert behaviors["never_hover"][0] < 0, "never-press must not earn positive return"
  assert behaviors["never_away"][0] < 0, "idle-away must not earn positive return"
  # normal-press guard: a correct press bottoming out past the nominal limit is NOT penalized
  assert behaviors["correct"][1]["joint_limit"] == 0.0, "normal full press must not incur joint-limit penalty"
  assert behaviors["overtravel"][1]["joint_limit"] < 0.0, "gross over-travel must be penalized"
  print("PASS: correct press earns the highest return; idle/hold/early/late/false/over-travel/collision all lower.")
  print("      normal press bottom-out (limit+0.006) joint_limit=0; gross over-travel penalized; idle clearly negative.")
  check_press_skill(p)


if __name__ == "__main__":
  main()