"""mjlab piano env config: curriculum stage 1 (single finger / single note, key 60).

Loads the exported validated piano+RM75+L20 arena (stage.xml) as one entity, sets
the reachable home posture, wires the hierarchical GPU action term, native
ContactSensor for press/collision force, continuous-time rewards, and rsl_rl PPO.

The FINGERING map is the explicit task input (fingertip site -> target key). Stage
1 has one entry; growing it (more fingers / keys, later dual-arm) extends the
fingering-guidance reward and observations without redesigning the environment.
Rewards: KP press+timing, FG fingering approach guidance, FA safety (abnormal
contact + joint limits). SU/EN are intentionally disabled at this stage.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import mujoco

from mjlab.actuator.xml_actuator import XmlActuatorCfg
from mjlab.entity import Entity, EntityArticulationInfoCfg, EntityCfg
from mjlab.envs import ManagerBasedRlEnvCfg
from mjlab.envs.mdp import joint_pos_rel, joint_vel_rel, last_action, reset_joints_by_offset, time_out
from mjlab.managers.action_manager import ActionTermCfg
from mjlab.managers.event_manager import EventTermCfg
from mjlab.managers.observation_manager import ObservationGroupCfg, ObservationTermCfg
from mjlab.managers.reward_manager import RewardTermCfg
from mjlab.managers.scene_entity_config import SceneEntityCfg
from mjlab.managers.termination_manager import TerminationTermCfg
from mjlab.rl import RslRlModelCfg, RslRlOnPolicyRunnerCfg, RslRlPpoAlgorithmCfg
from mjlab.scene import SceneCfg
from mjlab.sensor import ContactMatch, ContactSensorCfg
from mjlab.sim import MujocoCfg, SimulationCfg

from .piano_action import HierarchicalPianoActionCfg
from . import observations as obs
from . import rewards as rew

ASSETS = Path("/home/dianjinglab/mjlab_piano_assets")
STAGE_XML = ASSETS / "stage.xml"
HOME_JSON = ASSETS / "home_posture_key60.json"

ARM_ACTUATORS = tuple(f"right_joint{i}" for i in range(1, 8))
# Task input: each assigned fingertip site -> its target key (MIDI note). Stage 1
# is single finger / single note; extend this tuple for multi-finger / dual-arm.
FINGERING: tuple[tuple[str, int], ...] = (("right_rm75_l20/right_index_tip", 60),)
TARGET_KEY = FINGERING[0][1]
ONSET = 0.5
END = 0.755
# RoboPianist activation: a key counts as pressed within 0.5 deg of full travel.
# Aligning the KP press threshold with this removes the reward-vs-eval caliber gap.
ACTIVATION_DEG = 0.5
FG_SCALE = 0.05  # fingering approach shaping scale (m), mirrors RM75 distance shaping


def _model():
  return mujoco.MjModel.from_xml_path(str(STAGE_XML))


def _id(m, obj, name):
  return mujoco.mj_name2id(m, obj, name)


def _spec() -> mujoco.MjSpec:
  # mjlab attaches each entity under prefix "<entity>/"; ContactSensor rebuilds
  # objname as "<entity>/<bare>". The exported stage.xml carries an inner namespace
  # (right_rm75_l20/, piano/), which would double-prefix geom names. Strip geom names
  # to their bare form so compiled geoms follow the single-prefix mjlab convention.
  # Joints/sites/actuators keep their names; they are resolved via entity indexing.
  spec = mujoco.MjSpec.from_file(str(STAGE_XML))
  for g in spec.geoms:
    if g.name and "/" in g.name:
      g.name = g.name.split("/")[-1]
    # Key top geoms are visual-only (contype=0, conaffinity=1) in the export, matching
    # the CPU reference. mjwarp uses the SAME symmetric MuJoCo filter as CPU
    # (io.py: (ct1&ca2)|(ct2&ca1)), so contype=0 keys still contact the pad/link3
    # (contype=1) while key-key pairs stay disabled. Setting contype=1 here would
    # wrongly enable ~3828 key-key pairs (adjacent black/white key boxes overlap at
    # rest -> persistent spurious interpenetration). Keep contype=0 to match CPU.
    if g.name.startswith("white_key_geom_") or g.name.startswith("black_key_geom_"):
      g.contype = 0
      g.conaffinity = 1
  return spec


def _entity_cfg() -> EntityCfg:
  home = json.loads(HOME_JSON.read_text())
  joint_pos = {name.split("/", 1)[-1]: float(v[0]) for name, v in home.items() if len(v) == 1}
  return EntityCfg(
    spec_fn=_spec,
    articulation=EntityArticulationInfoCfg(actuators=(XmlActuatorCfg(target_names_expr=(".*",)),)),
    init_state=EntityCfg.InitialStateCfg(pos=(0.0, 0.0, 0.0), joint_pos=joint_pos, joint_vel={".*": 0.0}),
  )


def _key_table(m):
  """Every key joint present: note -> (qadr, upper limit, white/black)."""
  info = {}
  for note in range(21, 109):
    for kind in ("white", "black"):
      j = _id(m, mujoco.mjtObj.mjOBJ_JOINT, f"piano/{kind}_joint_{note}")
      if j >= 0:
        info[note] = (int(m.jnt_qposadr[j]), float(m.jnt_range[j][1]), kind)
        break
  return info


def _arm_joint(m, i):
  j = _id(m, mujoco.mjtObj.mjOBJ_JOINT, f"right_joint{i}")
  if j < 0:
    j = _id(m, mujoco.mjtObj.mjOBJ_JOINT, f"right_rm75_l20/right_joint{i}")
  return j


def make_piano_env_cfg(num_envs: int = 64, curriculum: str = "timed") -> ManagerBasedRlEnvCfg:
  """Build the piano env cfg. ``curriculum`` selects the KP reward stage:
  "press_skill" (stage 1: sustained clean press credit, no timing penalty — builds
  the press-hold skill) or "timed" (stage 2 / default: Directive B continuous-time
  press + timing). FG/FA, action space, 1 kHz inner loop and eval caliber are
  stage-invariant; only the KP term changes, so this is a reward curriculum rather
  than an env redesign (grows to multi-finger via the FINGERING map unchanged).
  """
  m = _model()
  key_info = _key_table(m)
  key_notes = sorted(key_info)
  key_qadrs = tuple(key_info[n][0] for n in key_notes)
  key_limits = tuple(key_info[n][1] for n in key_notes)
  key_thresholds = tuple(lim - math.radians(ACTIVATION_DEG) for lim in key_limits)
  target_idx = key_notes.index(TARGET_KEY)
  key_qadr = key_qadrs[target_idx]
  key_limit = key_limits[target_idx]
  press_threshold = key_thresholds[target_idx]

  # Fingering map -> fingertip site ids, target key geom ids and press-point offsets
  # (top face + front edge), mirroring the RoboPianist RM75 fingering target.
  site_ids, key_geom_ids, key_offsets = [], [], []
  for finger_site, note in FINGERING:
    site_ids.append(int(_id(m, mujoco.mjtObj.mjOBJ_SITE, finger_site)))
    kind = key_info[note][2]
    kg = int(_id(m, mujoco.mjtObj.mjOBJ_GEOM, f"piano/{kind}_key_geom_{note}"))
    key_geom_ids.append(kg)
    sx, _sy, sz = m.geom_size[kg]
    key_offsets.append((0.35 * float(sx), 0.0, 0.5 * float(sz)))
  site_ids, key_geom_ids, key_offsets = tuple(site_ids), tuple(key_geom_ids), tuple(key_offsets)

  arm_qadrs, arm_lower, arm_upper = [], [], []
  for i in range(1, 8):
    j = _arm_joint(m, i)
    arm_qadrs.append(int(m.jnt_qposadr[j]))
    lo, hi = m.jnt_range[j]
    arm_lower.append(float(lo))
    arm_upper.append(float(hi))
  arm_qadrs, arm_lower, arm_upper = tuple(arm_qadrs), tuple(arm_lower), tuple(arm_upper)

  arm_cfg = SceneEntityCfg("piano_scene", joint_names=ARM_ACTUATORS)
  # Stage 1 observations track the single assigned finger/key; sourced from the
  # FINGERING map so extending to multi-finger grows these per-finger later.
  actor_terms = {
    "arm_pos": ObservationTermCfg(func=joint_pos_rel, params={"asset_cfg": arm_cfg}),
    "arm_vel": ObservationTermCfg(func=joint_vel_rel, params={"asset_cfg": arm_cfg}),
    "key_state": ObservationTermCfg(func=obs.key_state, params={"key_qadr": key_qadr}),
    "contact": ObservationTermCfg(func=obs.contact_force_obs, params={"sensor_name": "pad_contact"}),
    "tip_to_key": ObservationTermCfg(func=obs.fingertip_to_key, params={"site_id": site_ids[0], "key_geom_id": key_geom_ids[0]}),
    "midi_phase": ObservationTermCfg(func=obs.midi_phase, params={"onset": ONSET, "end": END}),
    "last_action": ObservationTermCfg(func=last_action),
  }
  observations = {
    "actor": ObservationGroupCfg(actor_terms, enable_corruption=False),
    "critic": ObservationGroupCfg({**actor_terms}, enable_corruption=False),
  }

  actions: dict[str, ActionTermCfg] = {
    "press": HierarchicalPianoActionCfg(
      entity_name="piano_scene",
      actuator_names=ARM_ACTUATORS,
      target_key=TARGET_KEY,
      home_posture_path=str(HOME_JSON),
    ),
  }

  # Normal fingertip press contact (pad x target key): feeds observations only,
  # NEVER penalized. right_collision_22 is the index fingertip pad.
  pad_contact = ContactSensorCfg(
    name="pad_contact",
    primary=ContactMatch(mode="geom", pattern="right_collision_22", entity="piano_scene"),
    secondary=ContactMatch(mode="geom", pattern=f"white_key_geom_{TARGET_KEY}", entity="piano_scene"),
    fields=("found", "force", "normal"),
    reduce="netforce", num_slots=1, history_length=50,
  )
  # Abnormal arm/link x key contact: every arm collision geom EXCEPT the fingertip
  # pad (22), against any key. found is [B, P]; collision_penalty sums over primaries
  # so any abnormal contact penalizes, while a normal pad press does not.
  arm_key_contact = ContactSensorCfg(
    name="arm_key_contact",
    primary=ContactMatch(mode="geom", pattern=("right_collision_1[1-9]", "right_collision_2[013-9]", "right_collision_3[0-7]"), entity="piano_scene"),
    secondary=ContactMatch(mode="geom", pattern=("white_key_geom_.*", "black_key_geom_.*"), entity="piano_scene"),
    secondary_policy="any",
    fields=("found", "force"),
    reduce="netforce", num_slots=1, history_length=50,
  )

  rewards = {
    # KP: press + timing correctness (continuous-time, eval-aligned threshold).
    # w_miss=2.0 makes a missed in-window press cost -2/step so idle is clearly
    # negative even with the FG approach credit (+0.5/step hovering near the key);
    # this removes the idle-collapse local optimum (FG hover used to offset w_miss=1).
    # w_out=0.5 (was 1.0): with w_out=1.0 the state-INDEPENDENT press gradient is
    # exactly balanced (window ~5 steps x +6 press-advantage ~= non-window 15 x -2),
    # so PPO from an idle init first learns "pressing is bad on average" and collapses
    # to idle (std 0.50->0.42) before it can discover the timed press. w_out=0.5 tips
    # that balance positive (+0.75) so PPO first learns to press, then the phase obs
    # refines timing (in-window +6 still >> out-of-window -1). Early/late stay NEGATIVE
    # (w_out>0), miss stays negative, idle stays worst -> Directive B semantics intact.
    "key_press": RewardTermCfg(func=rew.key_press_reward, weight=2.0, params={
      "key_qadr": key_qadr, "press_threshold": press_threshold, "onset": ONSET, "end": END,
      "key_qadrs": key_qadrs, "key_thresholds": key_thresholds, "target_idx": target_idx,
      "w_miss": 2.0, "w_out": 0.5, "curriculum": curriculum, "w_press": 1.0}),
    # FG: fingering approach guidance (enabled, vectorized over the FINGERING map).
    "fingering": RewardTermCfg(func=rew.fingering_guidance_reward, weight=0.5, params={
      "site_ids": site_ids, "key_geom_ids": key_geom_ids, "key_offsets": key_offsets, "scale": FG_SCALE}),
    # FA: abnormal contact + joint-limit / key over-travel (normal press -> 0).
    "collision": RewardTermCfg(func=rew.collision_penalty, weight=-1.0, params={"sensor_name": "arm_key_contact"}),
    # key_tol=0.015 (~0.86 deg): a normal full press bottoms the key out slightly past
    # the nominal limit (mjwarp soft solimp, q ~ limit+0.004..0.009) and is NOT penalized;
    # only gross hammering beyond that, or arm joints outside their range (arm_tol), is.
    "joint_limit": RewardTermCfg(func=rew.joint_limit_penalty, weight=-1.0, params={
      "key_qadr": key_qadr, "key_limit": key_limit, "key_tol": 0.015, "arm_tol": 0.0035,
      "arm_qadrs": arm_qadrs, "arm_lower": arm_lower, "arm_upper": arm_upper}),
  }

  terminations = {"time_out": TerminationTermCfg(func=time_out, time_out=True)}
  events = {
    "reset_joints": EventTermCfg(
      func=reset_joints_by_offset, mode="reset",
      params={"position_range": (0.0, 0.0), "velocity_range": (0.0, 0.0),
              "asset_cfg": SceneEntityCfg("piano_scene", joint_names=(".*",))},
    ),
  }

  return ManagerBasedRlEnvCfg(
    scene=SceneCfg(
      entities={"piano_scene": _entity_cfg()},
      num_envs=num_envs, env_spacing=2.0,
      sensors=(pad_contact, arm_key_contact),
    ),
    observations=observations, actions=actions, events=events,
    rewards=rewards, terminations=terminations,
    sim=SimulationCfg(nconmax=512, njmax=512, mujoco=MujocoCfg(timestep=0.001, integrator="implicitfast")),
    decimation=50, episode_length_s=1.0,
  )


def piano_ppo_runner_cfg() -> RslRlOnPolicyRunnerCfg:
  return RslRlOnPolicyRunnerCfg(
    actor=RslRlModelCfg(hidden_dims=(256, 256, 256), activation="elu", obs_normalization=False,
                        distribution_cfg={"class_name": "GaussianDistribution", "init_std": 0.5, "std_type": "scalar"}),
    critic=RslRlModelCfg(hidden_dims=(256, 256, 256), activation="elu", obs_normalization=False),
    algorithm=RslRlPpoAlgorithmCfg(
      value_loss_coef=1.0, use_clipped_value_loss=True, clip_param=0.2, entropy_coef=0.01,
      num_learning_epochs=5, num_mini_batches=4, learning_rate=3.0e-4, schedule="adaptive",
      # gamma=0.8 is the validated official RoboPianist recipe discount. A/B against
      # 0.99 (v4) showed identical idle-collapse dynamics (action std 0.50->0.42,
      # key_press at the idle floor), confirming discount is NOT the learning lever.
      gamma=0.8, lam=0.95, desired_kl=0.01, max_grad_norm=1.0),
    experiment_name="piano_single_note", save_interval=2, logger="tensorboard",
    num_steps_per_env=32, max_iterations=10,
  )